"""Read-only lookups that the dispute agents call to check a customer's claims.

Every tool takes plain JSON arguments and returns plain JSON data (dicts, lists, strings and numbers),
so the agent loop can pass the result straight to an LLM and store it in a Dispute Agent Step.

The tools never write to the database. They only look at submitted documents (docstatus 1) of the
doctypes listed in ALLOWED_DOCTYPES.

Message text from customers is returned as it was written. It is a claim to be checked, not a fact:
each message carries "from" and "direction" so the agent can tell a customer's words apart from
internal evidence such as a driver's or warehouse's note.
"""

import json
from collections import defaultdict

import frappe
from frappe.query_builder import DocType
from frappe.utils.data import cint, cstr, flt, strip_html

ROW_LIMIT = 50
ALLOWED_DOCTYPES = ("Sales Order", "Delivery Note", "Sales Invoice", "Payment Entry")

_HEADER_FIELDS = {
	"Sales Order": [
		"name",
		"customer",
		"company",
		"transaction_date",
		"delivery_date",
		"po_no",
		"status",
		"net_total",
		"total_taxes_and_charges",
		"grand_total",
		"per_delivered",
		"per_billed",
	],
	"Delivery Note": [
		"name",
		"customer",
		"company",
		"posting_date",
		"po_no",
		"status",
		"is_return",
		"return_against",
		"net_total",
		"total_taxes_and_charges",
		"grand_total",
		"per_billed",
	],
	"Sales Invoice": [
		"name",
		"customer",
		"company",
		"posting_date",
		"due_date",
		"po_no",
		"status",
		"is_return",
		"return_against",
		"net_total",
		"discount_amount",
		"additional_discount_percentage",
		"total_taxes_and_charges",
		"grand_total",
		"rounded_total",
		"outstanding_amount",
	],
	"Payment Entry": [
		"name",
		"party",
		"company",
		"posting_date",
		"payment_type",
		"paid_amount",
		"unallocated_amount",
		"reference_no",
		"reference_date",
		"status",
	],
}

_ITEM_FIELDS = {
	"Sales Order": ["item_code", "qty", "rate", "net_rate", "amount", "delivered_qty", "billed_amt"],
	"Delivery Note": ["item_code", "qty", "rate", "net_rate", "amount", "against_sales_order", "so_detail"],
	"Sales Invoice": ["item_code", "qty", "rate", "net_rate", "amount", "sales_order", "delivery_note"],
}

_ITEM_DOCTYPE = {
	"Sales Order": "Sales Order Item",
	"Delivery Note": "Delivery Note Item",
	"Sales Invoice": "Sales Invoice Item",
}

# Field holding the customer on each doctype.
_PARTY_FIELD = {
	"Sales Order": "customer",
	"Delivery Note": "customer",
	"Sales Invoice": "customer",
	"Payment Entry": "party",
}


class ToolError(Exception):
	"""A bad tool call. Its message is shown to the agent so it can correct the call."""


# ---------------------------------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------------------------------


def search_customers(text):
	"""Customers whose name contains the text. Use it when a name is spelled loosely or two look alike."""
	text = _required(text, "text")
	return frappe.get_all(
		"Customer",
		filters={"customer_name": ["like", f"%{text}%"], "disabled": 0},
		fields=["name", "customer_name", "customer_group"],
		order_by="customer_name asc",
		limit=ROW_LIMIT,
	)


def list_customer_documents(customer, doctype=None):
	"""Submitted orders, deliveries, invoices and payments of one customer, newest last."""
	customer = _customer(customer)
	doctypes = [_doctype(doctype)] if doctype else list(ALLOWED_DOCTYPES)

	result = {}
	for dt in doctypes:
		fields = [f for f in _HEADER_FIELDS[dt] if f not in ("customer", "party", "company")]
		filters = {_PARTY_FIELD[dt]: customer, "docstatus": 1}
		if dt == "Payment Entry":
			filters["party_type"] = "Customer"
		result[dt] = _clean(
			frappe.get_all(dt, filters=filters, fields=fields, order_by="creation asc", limit=ROW_LIMIT)
		)
	return {"customer": customer, "documents": result}


def get_document(doctype, name):
	"""One submitted document with its lines and the documents linked to it.

	Sales Invoice: payments allocated to it and credit notes against it.
	Sales Order: deliveries made against it and invoices with the same PO number.
	Delivery Note: the order it was delivered against.
	Payment Entry: the invoices it was allocated to.
	"""
	doctype = _doctype(doctype)
	name = _required(name, "name")
	header = frappe.db.get_value(
		doctype, {"name": name, "docstatus": 1}, _HEADER_FIELDS[doctype], as_dict=True
	)
	if not header:
		raise ToolError(f"No submitted {doctype} named {name}.")

	doc = {"doctype": doctype, **header}

	if doctype in _ITEM_DOCTYPE:
		doc["items"] = frappe.get_all(
			_ITEM_DOCTYPE[doctype],
			filters={"parent": name, "parenttype": doctype},
			fields=_ITEM_FIELDS[doctype],
			order_by="idx asc",
		)
		doc["tax_rate_percent"] = tax_rate(doctype, name)

	if doctype == "Sales Invoice":
		doc["payments"] = _payments_for_invoice(name)
		doc["credit_notes"] = frappe.get_all(
			"Sales Invoice",
			filters={"return_against": name, "is_return": 1, "docstatus": 1},
			fields=["name", "posting_date", "grand_total"],
		)
	elif doctype == "Sales Order":
		doc["deliveries"] = _deliveries_for_order(name)
		doc["invoices_with_same_po"] = (
			frappe.get_all(
				"Sales Invoice",
				filters={"po_no": header.po_no, "customer": header.customer, "docstatus": 1},
				fields=["name", "posting_date", "grand_total", "outstanding_amount", "is_return"],
				order_by="name asc",
			)
			if header.po_no
			else []
		)
	elif doctype == "Payment Entry":
		doc["references"] = frappe.get_all(
			"Payment Entry Reference",
			filters={"parent": name, "parenttype": "Payment Entry"},
			fields=["reference_doctype", "reference_name", "allocated_amount"],
			order_by="idx asc",
		)

	return _clean(doc)


def find_documents_by_po(po_no, customer=None):
	"""Orders and invoices that share a customer PO number. Invoices are typed by hand and are linked
	to their order only through this number."""
	po_no = _required(po_no, "po_no")
	filters = {"po_no": po_no, "docstatus": 1}
	if customer:
		filters["customer"] = _customer(customer)
	return _clean(
		{
			dt: frappe.get_all(
				dt, filters=filters, fields=["name", "customer", "grand_total"], order_by="name asc"
			)
			for dt in ("Sales Order", "Delivery Note", "Sales Invoice")
		}
	)


def get_messages(doctype, name):
	"""Emails and notes linked to a customer or to one of the documents above, oldest first."""
	if doctype == "Customer":
		name = _customer(name)
	else:
		doctype = _doctype(doctype)
		name = _required(name, "name")
	return _messages([(doctype, name)])


def get_customer_messages(customer):
	"""Every message linked to the customer or to any of the customer's documents, oldest first."""
	customer = _customer(customer)
	links = [("Customer", customer)]
	for dt in ALLOWED_DOCTYPES:
		filters = {_PARTY_FIELD[dt]: customer, "docstatus": 1}
		links.extend((dt, n) for n in frappe.get_all(dt, filters=filters, pluck="name", limit=ROW_LIMIT))
	return _messages(links)


def search_payments(text):
	"""Payments received whose bank reference or customer contains the text, whoever they were
	recorded against. Use it to find a payment booked to the wrong customer or invoice."""
	text = _required(text, "text")
	PE = DocType("Payment Entry")
	rows = (
		frappe.qb.from_(PE)
		.select(PE.name, PE.party, PE.posting_date, PE.paid_amount, PE.unallocated_amount, PE.reference_no)
		.where((PE.docstatus == 1) & (PE.party_type == "Customer") & (PE.payment_type == "Receive"))
		.where(PE.reference_no.like(f"%{text}%") | PE.party.like(f"%{text}%"))
		.orderby(PE.posting_date)
		.limit(ROW_LIMIT)
		.run(as_dict=True)
	)
	if not rows:
		return []
	allocations = defaultdict(list)
	for ref in frappe.get_all(
		"Payment Entry Reference",
		filters={"parent": ["in", [row.name for row in rows]], "parenttype": "Payment Entry"},
		fields=["parent", "reference_doctype", "reference_name", "allocated_amount"],
		order_by="idx asc",
	):
		allocations[ref.pop("parent")].append(ref)
	for row in rows:
		row["allocated_to"] = allocations[row.name]
	return _clean(rows)


# ---------------------------------------------------------------------------------------------------
# Registry for the agent loop
# ---------------------------------------------------------------------------------------------------

_STRING = {"type": "string"}

TOOLS = {
	"search_customers": {
		"function": search_customers,
		"parameters": {"text": _STRING},
		"required": ["text"],
	},
	"list_customer_documents": {
		"function": list_customer_documents,
		"parameters": {"customer": _STRING, "doctype": {"type": "string", "enum": list(ALLOWED_DOCTYPES)}},
		"required": ["customer"],
	},
	"get_document": {
		"function": get_document,
		"parameters": {"doctype": {"type": "string", "enum": list(ALLOWED_DOCTYPES)}, "name": _STRING},
		"required": ["doctype", "name"],
	},
	"find_documents_by_po": {
		"function": find_documents_by_po,
		"parameters": {"po_no": _STRING, "customer": _STRING},
		"required": ["po_no"],
	},
	"get_messages": {
		"function": get_messages,
		"parameters": {
			"doctype": {"type": "string", "enum": ["Customer", *ALLOWED_DOCTYPES]},
			"name": _STRING,
		},
		"required": ["doctype", "name"],
	},
	"get_customer_messages": {
		"function": get_customer_messages,
		"parameters": {"customer": _STRING},
		"required": ["customer"],
	},
	"search_payments": {
		"function": search_payments,
		"parameters": {"text": _STRING},
		"required": ["text"],
	},
}


def tool_schemas(names=None):
	"""Tool definitions in the JSON-schema form that LLM tool-calling APIs expect."""
	schemas = []
	for name, spec in TOOLS.items():
		if names and name not in names:
			continue
		schemas.append(
			{
				"name": name,
				"description": " ".join(spec["function"].__doc__.split()),
				"parameters": {
					"type": "object",
					"properties": spec["parameters"],
					"required": spec["required"],
					"additionalProperties": False,
				},
			}
		)
	return schemas


def run_tool(name, arguments):
	"""Run a tool by name. Returns (result, is_error); the result is a JSON string either way, so a
	bad call goes back to the agent as a message instead of stopping the run."""
	try:
		if name not in TOOLS:
			raise ToolError(f"Unknown tool {name}. Tools: {', '.join(TOOLS)}.")
		if isinstance(arguments, str):
			try:
				arguments = frappe.parse_json(arguments or "{}")
			except ValueError as e:
				raise ToolError(f"Arguments are not valid JSON: {e}") from e
		if not isinstance(arguments, dict):
			raise ToolError("Arguments must be a JSON object.")
		spec = TOOLS[name]
		unknown = set(arguments) - set(spec["parameters"])
		if unknown:
			raise ToolError(f"Unknown arguments: {', '.join(sorted(unknown))}.")
		missing = [arg for arg in spec["required"] if not arguments.get(arg)]
		if missing:
			raise ToolError(f"Missing arguments: {', '.join(missing)}.")
		return frappe.as_json(spec["function"](**arguments), indent=None), False
	except ToolError as e:
		return json.dumps({"error": str(e)}), True


# ---------------------------------------------------------------------------------------------------
# Shared helpers (also used by corrections.py)
# ---------------------------------------------------------------------------------------------------


def tax_rate(doctype, name):
	"""Sum of the 'On Net Total' tax rates of a sales document, in percent."""
	rates = frappe.get_all(
		"Sales Taxes and Charges",
		filters={"parent": name, "parenttype": doctype, "charge_type": "On Net Total"},
		pluck="rate",
	)
	return flt(sum(flt(r) for r in rates), 4)


def order_quantities(invoice):
	"""Stock quantities behind an invoice, per item: on the invoice itself, and ordered, delivered and
	billed in total on its orders.

	Orders are found by the customer's PO number, as invoices are often typed by hand, and by any order
	linked on the invoice lines. Returns, credit notes and rate adjustments are left out.
	Returns None if no order is found.
	"""
	header = frappe.db.get_value("Sales Invoice", invoice, ["customer", "po_no"], as_dict=True)
	own_lines = frappe.get_all(
		"Sales Invoice Item",
		filters={"parent": invoice, "parenttype": "Sales Invoice"},
		fields=["item_code", "stock_qty", "sales_order"],
	)
	orders = {line.sales_order for line in own_lines if line.sales_order}
	invoices = {invoice}
	same_po = {"customer": header.customer, "po_no": header.po_no, "docstatus": 1}
	if header.po_no:
		orders.update(frappe.get_all("Sales Order", filters=same_po, pluck="name"))
	if not orders:
		return None

	invoices.update(
		frappe.get_all(
			"Sales Invoice Item", filters={"sales_order": ["in", orders], "docstatus": 1}, pluck="parent"
		)
	)
	if header.po_no:
		invoices.update(frappe.get_all("Sales Invoice", filters=same_po, pluck="name"))
	invoices = frappe.get_all(
		"Sales Invoice",
		filters={"name": ["in", invoices], "docstatus": 1, "is_return": 0, "is_debit_note": 0},
		pluck="name",
	)

	quantities = {
		line.item_code: frappe._dict(invoice=0.0, ordered=0.0, delivered=0.0, billed=0.0)
		for line in own_lines
	}

	def add(field, lines):
		for line in lines:
			quantities[line.item_code][field] += flt(line.stock_qty)

	add("invoice", own_lines)
	for field, doctype, link, names in (
		("ordered", "Sales Order Item", "parent", orders),
		("delivered", "Delivery Note Item", "against_sales_order", orders),
		("billed", "Sales Invoice Item", "parent", invoices),
	):
		filters = {
			link: ["in", names],
			"docstatus": 1,
			"item_code": ["in", list(quantities)],
			"stock_qty": [">", 0],
		}
		add(field, frappe.get_all(doctype, filters=filters, fields=["item_code", "stock_qty"]))
	return quantities


def _payments_for_invoice(invoice):
	PE = DocType("Payment Entry")
	PER = DocType("Payment Entry Reference")
	return (
		frappe.qb.from_(PER)
		.join(PE)
		.on(PE.name == PER.parent)
		.select(PE.name, PE.party, PE.posting_date, PE.reference_no, PER.allocated_amount)
		.where(
			(PE.docstatus == 1)
			& (PER.parenttype == "Payment Entry")
			& (PER.reference_doctype == "Sales Invoice")
			& (PER.reference_name == invoice)
		)
		.orderby(PE.posting_date)
		.run(as_dict=True)
	)


def _deliveries_for_order(order):
	DN = DocType("Delivery Note")
	DNI = DocType("Delivery Note Item")
	return (
		frappe.qb.from_(DNI)
		.join(DN)
		.on(DN.name == DNI.parent)
		.select(DN.name, DN.posting_date, DN.is_return, DNI.item_code, DNI.qty, DNI.rate)
		.where((DN.docstatus == 1) & (DNI.against_sales_order == order))
		.orderby(DN.posting_date)
		.orderby(DN.name)
		.run(as_dict=True)
	)


def _messages(links):
	if not links:
		return []
	C = DocType("Communication")
	condition = None
	for dt, name in links:
		clause = (C.reference_doctype == dt) & (C.reference_name == name)
		condition = clause if condition is None else condition | clause
	rows = (
		frappe.qb.from_(C)
		.select(
			C.name,
			C.communication_date,
			C.sender_full_name,
			C.sent_or_received,
			C.subject,
			C.content,
			C.reference_doctype,
			C.reference_name,
		)
		.where((C.communication_type == "Communication") & condition)
		.orderby(C.communication_date)
		.orderby(C.creation)
		.limit(ROW_LIMIT * 4)
		.run(as_dict=True)
	)
	return _clean(
		[
			{
				"message": r.name,
				"date": r.communication_date,
				"from": r.sender_full_name,
				"direction": r.sent_or_received,
				"linked_to": [r.reference_doctype, r.reference_name],
				"subject": r.subject,
				"text": strip_html(cstr(r.content)).strip(),
			}
			for r in rows
		]
	)


def _required(value, label):
	value = cstr(value).strip()
	if not value:
		raise ToolError(f"{label} is required.")
	return value


def _doctype(doctype):
	if doctype not in ALLOWED_DOCTYPES:
		raise ToolError(f"doctype must be one of: {', '.join(ALLOWED_DOCTYPES)}.")
	return doctype


def _customer(customer):
	customer = _required(customer, "customer")
	if not frappe.db.exists("Customer", customer):
		raise ToolError(f"No customer named {customer}. Use search_customers to find the exact name.")
	return customer


def _clean(value):
	"""Make query results JSON friendly: dates to text, decimals to floats, flags to ints."""
	if isinstance(value, dict):
		return {k: _clean(v) for k, v in value.items()}
	if isinstance(value, list | tuple):
		return [_clean(v) for v in value]
	if hasattr(value, "isoformat"):
		return value.isoformat()
	if isinstance(value, bool):
		return cint(value)
	if isinstance(value, float) or type(value).__name__ == "Decimal":
		return flt(value, 4)
	return value
