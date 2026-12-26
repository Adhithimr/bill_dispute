"""Turns the proven findings of a Bill Dispute into Dispute Correction rows.

The agents decide facts; this module decides amounts. Nothing here calls an LLM, so the same findings
always give the same corrections.

A finding is used when its verdict is "True" or "Partly true" and the challenger has not disagreed.
Its fact fields hold the true state of things:

=================  ==========================  =================================================
Type               bill_or_delivery            Fact fields
=================  ==========================  =================================================
Price              Sales Invoice               fact_rate: the right rate per unit
Quantity           Sales Invoice               fact_qty: the quantity that should be billed
Goods Returned     Sales Invoice               fact_qty: the quantity returned and accepted
Discount           Sales Invoice               fact_discount_percent: discount owed on the rate
Billed Twice       Sales Invoice (duplicate)   none: the whole line is credited
Not Billed         Delivery Note               fact_qty, fact_rate: optional, default to the
                                               delivery note's line
Payment            Payment Entry (or proof)    correct_customer: who the payment belongs to
Other              -                           never corrected automatically
=================  ==========================  =================================================

All findings on one invoice line are combined before any amount is worked out, so a price error and
a short delivery on the same line are not credited twice. For each line the true quantity and rate
are compared with the billed ones:

* quantity billed too high: Credit Note for the extra quantity at the billed rate;
* quantity billed too low: Debit Note for the missing quantity at the true rate;
* rate wrong: Credit or Debit Note for the rate difference on the quantity that stays billed.

Quantities, rates and amounts on the rows are always positive; correction_kind gives the direction.
"""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import now_datetime
from frappe.utils.data import cstr, flt

from bill_dispute.tools import tax_rate

USABLE_VERDICTS = ("True", "Partly true")
LINE_TYPES = ("Price", "Quantity", "Goods Returned", "Discount", "Billed Twice")

CREDIT_NOTE = "Credit Note"
DEBIT_NOTE = "Debit Note"
NEW_INVOICE = "New Invoice"
PAYMENT_REASSIGNMENT = "Payment Reassignment"


class CorrectionError(frappe.ValidationError):
	pass


# ---------------------------------------------------------------------------------------------------
# Pure arithmetic
# ---------------------------------------------------------------------------------------------------


def line_corrections(billed_qty, billed_rate, true_qty, true_rate):
	"""Credit and debit lines that take one invoice line from what was billed to what is true.

	Returns a list of (correction_kind, qty, rate) with positive qty and rate.
	"""
	billed_qty, billed_rate = flt(billed_qty), flt(billed_rate)
	true_qty, true_rate = flt(true_qty), flt(true_rate)
	if true_qty < 0 or true_rate < 0:
		raise CorrectionError(_("The true quantity and rate cannot be negative."))

	lines = []
	qty_diff = flt(true_qty - billed_qty, 6)
	if qty_diff < 0:
		lines.append((CREDIT_NOTE, -qty_diff, billed_rate))
	elif qty_diff > 0:
		lines.append((DEBIT_NOTE, qty_diff, true_rate))

	kept_qty = min(true_qty, billed_qty)
	rate_diff = flt(true_rate - billed_rate, 6)
	if kept_qty and rate_diff < 0:
		lines.append((CREDIT_NOTE, kept_qty, -rate_diff))
	elif kept_qty and rate_diff > 0:
		lines.append((DEBIT_NOTE, kept_qty, rate_diff))
	return lines


def amounts(qty, rate, tax_percent):
	"""Net, tax and total of qty x rate, rounded to paise."""
	net = flt(flt(qty) * flt(rate), 2)
	tax = flt(net * flt(tax_percent) / 100, 2)
	return net, tax, flt(net + tax, 2)


def true_line(billed_qty, billed_rate, findings):
	"""The true quantity and rate of an invoice line after applying its findings.

	`findings` are dicts or documents with type, fact_qty, fact_rate and fact_discount_percent.
	"""
	by_type = defaultdict(list)
	for f in findings:
		by_type[f.get("type")].append(f)

	def single(kind, field):
		values = {flt(f.get(field), 6) for f in by_type[kind]}
		if len(values) > 1:
			raise CorrectionError(
				_("The {0} findings on this line give different values for {1}: {2}.").format(
					kind, field, ", ".join(cstr(v) for v in sorted(values))
				)
			)
		return values.pop()

	qty, rate = flt(billed_qty), flt(billed_rate)
	if by_type["Billed Twice"]:
		return 0.0, rate
	if by_type["Quantity"]:
		qty = single("Quantity", "fact_qty")
	if by_type["Goods Returned"]:
		returned = single("Goods Returned", "fact_qty")
		if returned <= 0:
			raise CorrectionError(_("A Goods Returned finding needs the returned quantity in Fact Qty."))
		qty -= returned
	if by_type["Price"]:
		rate = single("Price", "fact_rate")
		if rate <= 0:
			raise CorrectionError(_("A Price finding needs the right rate in Fact Rate."))
	if by_type["Discount"]:
		rate = rate * (1 - single("Discount", "fact_discount_percent") / 100)

	if qty < 0:
		raise CorrectionError(_("The findings leave a negative quantity ({0}) on this line.").format(qty))
	return flt(qty, 6), flt(rate, 6)


# ---------------------------------------------------------------------------------------------------
# Findings to correction rows
# ---------------------------------------------------------------------------------------------------


def calculate(findings):
	"""Correction rows for a list of findings (Dispute Finding rows or dicts).

	Returns (rows, notes): rows are dicts ready for the corrections table; notes explain every finding
	that was left out, so the approvers can see why.
	"""
	rows, notes, errors = [], [], []
	lines = defaultdict(list)  # (invoice, item) -> findings
	seen_payments = set()
	unbilled = {}  # (delivery note, item) -> correction row

	for f in findings:
		label = _("Finding {0} ({1})").format(f.get("idx") or "?", f.get("type") or _("no type"))
		if f.get("verdict") not in USABLE_VERDICTS:
			notes.append(_("{0}: skipped, verdict is {1}.").format(label, f.get("verdict") or _("not set")))
			continue
		if f.get("challenger_verdict") == "Disagree":
			notes.append(_("{0}: skipped, the challenger disagrees.").format(label))
			continue

		try:
			kind = f.get("type")
			if kind in LINE_TYPES:
				if f.get("bill_or_delivery_type") != "Sales Invoice" or not f.get("bill_or_delivery"):
					raise CorrectionError(_("a {0} finding must point to a Sales Invoice.").format(kind))
				item = _invoice_item(f.get("bill_or_delivery"), f.get("item"))
				lines[(f.get("bill_or_delivery"), item)].append(f)
			elif kind == "Not Billed":
				for row in _not_billed(f):
					key = (row["original_document"], row["item_code"])
					if key not in unbilled:
						unbilled[key] = row
						rows.append(row)
					elif row != unbilled[key]:
						raise CorrectionError(
							_("another finding bills {0} on {1} with a different quantity or rate.").format(
								row["item_code"], row["original_document"]
							)
						)
			elif kind == "Payment":
				row = _payment(f)
				if not row:
					notes.append(_("{0}: the payment is already with the right customer.").format(label))
				elif row["original_document"] not in seen_payments:
					seen_payments.add(row["original_document"])
					rows.append(row)
			else:
				notes.append(_("{0}: needs a manual correction.").format(label))
		except CorrectionError as e:
			errors.append(f"{label}: {e}")

	for (invoice, item), line_findings in lines.items():
		try:
			rows.extend(_invoice_line(invoice, item, line_findings))
		except CorrectionError as e:
			errors.append(_("{0}, item {1}: {2}").format(invoice, item, e))

	if errors:
		raise CorrectionError("<br>".join(errors))
	return rows, notes


def apply_to_dispute(dispute):
	"""Replace the proposed corrections with freshly calculated ones. Posted corrections stay: they are
	part of what is billed now, so only the difference is proposed."""
	rows, notes = calculate(dispute.findings)
	dispute.set("corrections", [c for c in dispute.corrections if c.status == "Posted"])
	for row in rows:
		dispute.append("corrections", row)
	dispute.calculated_on = now_datetime()
	return notes


def settled_status(dispute):
	"""The status that follows from a dispute's corrections and findings."""
	if any(c.status == "Proposed" for c in dispute.corrections):
		return "Sales Approval"
	if any(f.verdict == "Not proven" for f in dispute.findings):
		return "Waiting for Proof"
	return "Corrected" if dispute.corrections else "No Correction"


def price_line_name(item):
	"""Name of a note line that corrects only the price. It has no item code, so ERPNext does not count
	its quantity as returned goods, and a later return of the same item can still be credited."""
	return f"Price correction: {item}"[:140]


def _invoice_line(invoice, item, findings):
	"""The correct line, less what is billed now including earlier credit and debit notes."""
	billed_qty, billed_rate = _billed_line(invoice, item)
	true_qty, true_rate = true_line(billed_qty, billed_rate, findings)
	now_qty, now_net = _billed_now(invoice, item)
	if now_qty <= 0 and abs(now_net) > 0.01:
		raise CorrectionError(_("the credit notes on this line do not add up; correct it by hand."))
	now_rate = now_net / now_qty if now_qty else billed_rate
	tax = tax_rate("Sales Invoice", invoice)
	kept_qty = min(true_qty, now_qty)
	rows = []
	for kind, qty, rate in line_corrections(now_qty, now_rate, true_qty, true_rate):
		row = _row(kind, "Sales Invoice", invoice, item, qty, rate, tax)
		row["price_only"] = int(flt(rate, 6) == flt(abs(true_rate - now_rate), 6) and qty == kept_qty)
		if row["net_amount"] > 0.01:
			rows.append(row)
	return rows


def _billed_now(invoice, item):
	"""Quantity and net amount of an item on an invoice after its credit and debit notes."""
	notes = frappe.get_all("Sales Invoice", filters={"return_against": invoice, "docstatus": 1}, pluck="name")
	lines = frappe.get_all(
		"Sales Invoice Item",
		filters={"parent": ["in", [invoice, *notes]], "parenttype": "Sales Invoice"},
		fields=["item_code", "item_name", "qty", "net_amount"],
	)
	qty = sum(flt(line.qty) for line in lines if line.item_code == item)
	net = sum(
		flt(line.net_amount)
		for line in lines
		if line.item_code == item or (not line.item_code and line.item_name == price_line_name(item))
	)
	return flt(qty, 6), flt(net, 2)


def _not_billed(f):
	if f.get("bill_or_delivery_type") != "Delivery Note" or not f.get("bill_or_delivery"):
		raise CorrectionError(_("a Not Billed finding must point to a Delivery Note."))
	note = f.get("bill_or_delivery")
	if not frappe.db.get_value("Delivery Note", {"name": note, "docstatus": 1, "is_return": 0}):
		raise CorrectionError(_("{0} is not a submitted delivery note.").format(note))

	filters = {"parent": note, "parenttype": "Delivery Note"}
	if f.get("item"):
		filters["item_code"] = f.get("item")
	delivered = frappe.get_all("Delivery Note Item", filters=filters, fields=["item_code", "qty", "net_rate"])
	if not delivered:
		raise CorrectionError(_("{0} has no line for item {1}.").format(note, f.get("item")))
	if len(delivered) > 1 and (f.get("fact_qty") or f.get("fact_rate")):
		raise CorrectionError(_("{0} has several lines; set the Item on the finding.").format(note))

	tax = tax_rate("Delivery Note", note)
	billed = defaultdict(float)
	for line in frappe.get_all(
		"Sales Invoice Item", filters={"delivery_note": note, "docstatus": 1}, fields=["item_code", "qty"]
	):
		billed[line.item_code] += flt(line.qty)
	rows = []
	for line in delivered:
		qty = flt((flt(f.get("fact_qty")) or line.qty) - billed[line.item_code], 6)
		if qty > 0:
			rate = flt(f.get("fact_rate")) or line.net_rate
			rows.append(_row(NEW_INVOICE, "Delivery Note", note, line.item_code, qty, rate, tax))
	return rows


def _payment(f):
	if f.get("bill_or_delivery_type") == "Payment Entry" and f.get("bill_or_delivery"):
		payment = f.get("bill_or_delivery")
	elif f.get("proof_doctype") == "Payment Entry" and f.get("proof_name"):
		payment = f.get("proof_name")
	else:
		raise CorrectionError(_("a Payment finding must point to the Payment Entry."))
	if not f.get("correct_customer"):
		raise CorrectionError(_("a Payment finding needs the Correct Customer."))

	# A payment that was moved before is cancelled and amended, so look at the newest version.
	moved = False
	while amended := frappe.db.get_value("Payment Entry", {"amended_from": payment, "docstatus": [">", 0]}):
		payment, moved = amended, True
	pe = frappe.db.get_value("Payment Entry", payment, ["party", "paid_amount", "docstatus"], as_dict=True)
	if not pe or not (pe.docstatus == 1 or (moved and pe.docstatus == 2)):
		raise CorrectionError(_("{0} is not a submitted payment.").format(payment))
	if pe.docstatus == 1 and pe.party == f.get("correct_customer"):
		return None
	return {
		"correction_kind": PAYMENT_REASSIGNMENT,
		"original_doctype": "Payment Entry",
		"original_document": payment,
		"new_customer": f.get("correct_customer"),
		"qty": 0,
		"rate": 0,
		"net_amount": flt(pe.paid_amount, 2),
		"gst_amount": 0,
		"total": flt(pe.paid_amount, 2),
		"status": "Proposed",
	}


def _row(kind, original_doctype, original_document, item, qty, rate, tax_percent):
	net, tax, total = amounts(qty, rate, tax_percent)
	return {
		"correction_kind": kind,
		"original_doctype": original_doctype,
		"original_document": original_document,
		"item_code": item,
		"qty": flt(qty, 6),
		"rate": flt(rate, 6),
		"net_amount": net,
		"gst_amount": tax,
		"total": total,
		"status": "Proposed",
	}


def _invoice_item(invoice, item):
	"""The item a finding is about: its own item, or the invoice's only item."""
	if not frappe.db.get_value("Sales Invoice", {"name": invoice, "docstatus": 1, "is_return": 0}):
		raise CorrectionError(_("{0} is not a submitted sales invoice.").format(invoice))
	if item:
		return item
	items = set(
		frappe.get_all(
			"Sales Invoice Item",
			filters={"parent": invoice, "parenttype": "Sales Invoice"},
			pluck="item_code",
		)
	)
	if len(items) != 1:
		raise CorrectionError(_("{0} has several items; set the Item on the finding.").format(invoice))
	return items.pop()


def _billed_line(invoice, item):
	"""Billed quantity and net rate of an item on an invoice."""
	rows = frappe.get_all(
		"Sales Invoice Item",
		filters={"parent": invoice, "parenttype": "Sales Invoice", "item_code": item},
		fields=["qty", "net_rate"],
	)
	if not rows:
		raise CorrectionError(_("{0} has no line for item {1}.").format(invoice, item))
	rates = {flt(r.net_rate, 6) for r in rows}
	if len(rates) > 1:
		raise CorrectionError(_("{0} bills {1} at more than one rate.").format(invoice, item))
	return flt(sum(flt(r.qty) for r in rows), 6), rates.pop()
