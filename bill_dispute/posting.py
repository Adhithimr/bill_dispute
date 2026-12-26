"""Posts the approved corrections of a Bill Dispute as real ERPNext documents.

Rows of the same kind against the same original document become one document:

* Credit Note: a sales return against the invoice (ERPNext's own make_sales_return), one line per row.
  Price differences are lines with the returned quantity at the rate difference. If the invoice is
  still open for at least the credit, the credit reduces it; otherwise the credit note keeps the balance.
* Debit Note: a Sales Invoice with "Is Rate Adjustment Entry (Debit Note)" against the invoice.
* New Invoice: a Sales Invoice made from the delivery note (ERPNext's make_sales_invoice).
* Payment Reassignment: the payment is cancelled and amended to the right customer, allocated to that
  customer's open invoices, oldest first. Whatever is left stays as an advance.

Everything is posted in the caller's transaction: if one document fails, none is kept. Every document
is checked against the rows it came from, so a posted amount never differs from the approved one.

Permissions are ignored on the documents made here because BillDispute.approve_accounts() has already
checked the Accounts Manager role, the sales approval and that the two approvers are different people.
Call post_corrections() only from there.
"""

from collections import defaultdict

import frappe
from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice
from frappe import _
from frappe.utils import now_datetime, nowdate
from frappe.utils.data import flt

from bill_dispute.corrections import (
	CREDIT_NOTE,
	DEBIT_NOTE,
	NEW_INVOICE,
	PAYMENT_REASSIGNMENT,
	price_line_name,
)

TOLERANCE = 0.05


class PostingError(frappe.ValidationError):
	pass


def post_corrections(dispute):
	"""Create and submit a document for every Proposed correction. Returns the documents made."""
	groups = defaultdict(list)
	for row in dispute.corrections:
		if row.status == "Proposed":
			key = row.name if row.correction_kind == PAYMENT_REASSIGNMENT else row.original_document
			groups[(row.correction_kind, key)].append(row)
	if not groups:
		raise PostingError(_("There are no proposed corrections to post."))

	made = []
	# Payments last: an invoice credited above may change which invoices are still open.
	for (kind, _key), rows in sorted(groups.items(), key=lambda g: g[0][0] == PAYMENT_REASSIGNMENT):
		doc = POSTERS[kind](dispute, rows)
		for row in rows:
			row.created_doctype = doc.doctype
			row.created_document = doc.name
			row.status = "Posted"
		made.append(doc)
	return made


def _credit_note(dispute, rows):
	invoice = _original_invoice(dispute, rows)
	note = make_sales_return(invoice.name)
	templates = {item.item_code: item for item in note.items}
	items = []
	for row in rows:
		template = templates.get(row.item_code)
		if not template:
			raise PostingError(_("{0} has no line for item {1}.").format(invoice.name, row.item_code))
		items.append(_line(template, -flt(row.qty), row.rate, row.price_only))
	note.set("items", items)
	# Reduce what is still owed on the invoice when it covers the credit; otherwise (for example a
	# paid invoice) the credit note keeps its own balance, a credit the customer can use later.
	credit = sum(flt(r.total) for r in rows)
	note.update_outstanding_for_self = 0 if flt(invoice.outstanding_amount) >= credit - TOLERANCE else 1
	_prepare(note, dispute)
	return _submit(note, rows, sign=-1)


def _debit_note(dispute, rows):
	invoice = _original_invoice(dispute, rows)
	lines = {item.item_code: item for item in invoice.items}
	note = frappe.new_doc("Sales Invoice")
	note.update(
		{
			"customer": invoice.customer,
			"company": invoice.company,
			"currency": invoice.currency,
			"conversion_rate": invoice.conversion_rate,
			"selling_price_list": invoice.selling_price_list,
			"price_list_currency": invoice.price_list_currency,
			"plc_conversion_rate": invoice.plc_conversion_rate,
			"debit_to": invoice.debit_to,
			"po_no": invoice.po_no,
			"is_debit_note": 1,
			"return_against": invoice.name,
			"taxes_and_charges": invoice.taxes_and_charges,
		}
	)
	for row in rows:
		line = lines.get(row.item_code)
		if not line:
			raise PostingError(_("{0} has no line for item {1}.").format(invoice.name, row.item_code))
		note.append("items", _line(line, flt(row.qty), row.rate, row.price_only))
	for tax in invoice.taxes:
		note.append(
			"taxes",
			{
				field: tax.get(field)
				for field in (
					"charge_type",
					"account_head",
					"description",
					"rate",
					"cost_center",
					"included_in_print_rate",
				)
			},
		)
	_prepare(note, dispute)
	return _submit(note, rows, sign=1)


def _new_invoice(dispute, rows):
	note_name = rows[0].original_document
	delivery = frappe.db.get_value("Delivery Note", note_name, ["customer", "docstatus"], as_dict=True)
	if not delivery or delivery.docstatus != 1 or delivery.customer != dispute.customer:
		raise PostingError(
			_("{0} is not a submitted delivery note of {1}.").format(note_name, dispute.customer)
		)

	invoice = make_sales_invoice(note_name)
	by_item = {item.item_code: item for item in invoice.items}
	items = []
	for row in rows:
		template = by_item.get(row.item_code)
		if not template:
			raise PostingError(
				_("{0} has nothing left to bill for item {1}.").format(note_name, row.item_code)
			)
		if flt(row.qty) > flt(template.qty) + 1e-6:
			raise PostingError(
				_("Only {0} of {1} on {2} are left to bill.").format(template.qty, row.item_code, note_name)
			)
		items.append(_line(template, flt(row.qty), row.rate))
	invoice.set("items", items)
	_prepare(invoice, dispute)
	return _submit(invoice, rows, sign=1)


def _reassign_payment(dispute, rows):
	(row,) = rows
	payment = frappe.get_doc("Payment Entry", row.original_document)
	# A moved payment that somebody cancelled is posted again from the cancelled one.
	repost = payment.docstatus == 2 and payment.amended_from
	if payment.docstatus != 1 and not repost:
		raise PostingError(_("{0} is not a submitted payment.").format(payment.name))
	if not row.new_customer:
		raise PostingError(
			_("The correction for {0} does not say which customer to move it to.").format(payment.name)
		)
	if payment.party == row.new_customer and not repost:
		raise PostingError(_("{0} is already recorded against {1}.").format(payment.name, row.new_customer))

	payment.flags.ignore_permissions = True
	payment.add_comment(
		"Comment",
		_("Cancelled by Bill Dispute {0}: the payment belongs to {1}.").format(
			dispute.name, row.new_customer
		),
	)
	if not repost:
		payment.cancel()

	amended = frappe.copy_doc(payment)
	amended.docstatus = 0
	amended.status = "Draft"
	amended.amended_from = payment.name
	amended.party = row.new_customer
	amended.party_name = frappe.db.get_value("Customer", row.new_customer, "customer_name")
	amended.set("references", [])
	remaining = flt(amended.paid_amount)
	for invoice in frappe.get_all(
		"Sales Invoice",
		filters={
			"customer": row.new_customer,
			"company": amended.company,
			"docstatus": 1,
			"is_return": 0,
			"outstanding_amount": [">", 0],
		},
		fields=["name", "outstanding_amount", "grand_total", "due_date"],
		order_by="posting_date asc, name asc",
	):
		if remaining <= 0:
			break
		allocated = min(remaining, flt(invoice.outstanding_amount))
		amended.append(
			"references",
			{
				"reference_doctype": "Sales Invoice",
				"reference_name": invoice.name,
				"total_amount": invoice.grand_total,
				"outstanding_amount": invoice.outstanding_amount,
				"due_date": invoice.due_date,
				"allocated_amount": allocated,
			},
		)
		remaining = flt(remaining - allocated, 2)
	amended.remarks = _("Moved from {0} by Bill Dispute {1}.").format(payment.party, dispute.name)
	amended.flags.ignore_permissions = True
	amended.insert()
	amended.submit()
	if abs(flt(amended.paid_amount) - flt(row.total)) > TOLERANCE:
		raise PostingError(
			_("{0} was for {1}, not {2}.").format(payment.name, amended.paid_amount, row.total)
		)
	return amended


POSTERS = {
	CREDIT_NOTE: _credit_note,
	DEBIT_NOTE: _debit_note,
	NEW_INVOICE: _new_invoice,
	PAYMENT_REASSIGNMENT: _reassign_payment,
}


def on_cancel(doc, method=None):
	"""A posted correction was cancelled in the standard screen: ask accounts to approve it again."""
	for name in set(
		frappe.get_all(
			"Dispute Correction",
			filters={"created_doctype": doc.doctype, "created_document": doc.name, "status": "Posted"},
			pluck="parent",
		)
	):
		dispute = frappe.get_doc("Bill Dispute", name)
		for row in dispute.corrections:
			if row.created_document == doc.name and row.created_doctype == doc.doctype:
				row.status = "Proposed"
				row.created_doctype = row.created_document = None
				if row.correction_kind == PAYMENT_REASSIGNMENT:
					row.original_document = doc.name
		dispute.status = "Accounts Approval"
		dispute.accounts_approver = dispute.accounts_approved_on = None
		dispute.calculated_on = now_datetime()
		# The user was allowed to cancel the document; the dispute only follows it.
		dispute.flags.ignore_permissions = True
		dispute.save_as_system()
		dispute.add_comment("Comment", _("{0} {1} was cancelled.").format(_(doc.doctype), doc.name))


def _original_invoice(dispute, rows):
	invoice = frappe.get_doc("Sales Invoice", rows[0].original_document)
	if invoice.docstatus != 1 or invoice.is_return or invoice.customer != dispute.customer:
		raise PostingError(_("{0} is not a submitted invoice of {1}.").format(invoice.name, dispute.customer))
	return invoice


def _line(template, qty, rate, price_only=False):
	"""A copy of an item line with a new quantity and rate, and no discounts that could change the rate."""
	line = template.as_dict(no_default_fields=True)
	for field in ("name", "idx", "parent", "parentfield", "parenttype"):
		line.pop(field, None)
	line.update(
		{
			"qty": qty,
			"rate": flt(rate),
			"price_list_rate": flt(rate),
			"discount_percentage": 0,
			"discount_amount": 0,
			"margin_type": None,
			"margin_rate_or_amount": 0,
			"pricing_rules": None,
		}
	)
	if price_only:
		line["item_name"] = line["description"] = price_line_name(line["item_code"])
		for field in (
			"item_code",
			"sales_invoice_item",
			"sales_order",
			"so_detail",
			"delivery_note",
			"dn_detail",
		):
			line[field] = None
	return line


def _prepare(doc, dispute):
	doc.posting_date = nowdate()
	doc.set_posting_time = 1
	doc.due_date = nowdate()
	doc.ignore_pricing_rule = 1
	doc.additional_discount_percentage = 0
	doc.discount_amount = 0
	doc.remarks = _("Correction from Bill Dispute {0}.").format(dispute.name)
	doc.flags.ignore_permissions = True


def _submit(doc, rows, sign):
	doc.insert()
	expected_net = sum(flt(r.net_amount) for r in rows)
	expected_tax = sum(flt(r.gst_amount) for r in rows)
	if (
		abs(sign * flt(doc.net_total) - expected_net) > TOLERANCE
		or abs(sign * flt(doc.total_taxes_and_charges) - expected_tax) > TOLERANCE
	):
		raise PostingError(
			_("{0} came to {1} + {2} tax, but the approved correction is {3} + {4}.").format(
				doc.doctype, abs(doc.net_total), abs(doc.total_taxes_and_charges), expected_net, expected_tax
			)
		)
	doc.submit()
	return doc
