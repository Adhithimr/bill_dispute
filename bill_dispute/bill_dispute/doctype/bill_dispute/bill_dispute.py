# Copyright (c) 2026, Adhithi M R and contributors
# For license information, please see license.txt

"""Bill Dispute: one customer complaint, from investigation to posted corrections.

Status flow:
	New -> Investigating -> Sales Approval -> Accounts Approval -> Corrected
	                     -> No Correction
	                     -> Failed
	Sales Approval / Accounts Approval -> Waiting for Proof (sent back) -> Investigating ...

A sales manager approves first, then a different person, an accounts manager, approves and the
corrections are posted. Once a dispute reaches Accounts Approval its findings and corrections are frozen.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder import DocType, Order
from frappe.utils import escape_html, fmt_money, formatdate, now_datetime, nowdate
from frappe.utils.data import flt

from bill_dispute import agents, corrections, posting

SALES_ROLE = "Sales Manager"
ACCOUNTS_ROLE = "Accounts Manager"
FROZEN_STATUSES = ("Accounts Approval", "Corrected")

# Fields that change what a finding proves, and so what gets corrected.
FACT_FIELDS = (
	"type",
	"bill_or_delivery_type",
	"bill_or_delivery",
	"item",
	"verdict",
	"fact_qty",
	"fact_rate",
	"fact_discount_percent",
	"correct_customer",
)
CORRECTION_FIELDS = (
	"correction_kind",
	"original_document",
	"new_customer",
	"item_code",
	"qty",
	"rate",
	"total",
)


class BillDispute(Document):
	def before_validate(self):
		self.fill_from_complaint()

	def validate(self):
		if self.is_new() or self.flags.system_update:
			return
		before = self.get_doc_before_save()
		if not before:
			return
		if before.status in FROZEN_STATUSES:
			if _signature(before) != _signature(self):
				frappe.throw(_("Findings and corrections cannot be changed after sales approval."))
			return
		if before.status == "Investigating" and _signature(before) != _signature(self):
			frappe.throw(_("The agents are still working on this dispute."))
		if self.record_human_changes(before):
			self.recalculate()

	def fill_from_complaint(self):
		"""Copy the complaint email's text, and its customer if the email is linked to one."""
		if not self.complaint or (self.complaint_text and not self.has_value_changed("complaint")):
			return
		message = frappe.db.get_value(
			"Communication", self.complaint, ["content", "reference_doctype", "reference_name"], as_dict=True
		)
		if not message:
			return
		if message.reference_doctype != "Customer" or (
			self.customer and self.customer != message.reference_name
		):
			frappe.throw(_("The complaint must be a message linked to the customer."))
		self.complaint_text = message.content
		if not self.customer:
			self.customer = message.reference_name

	def record_human_changes(self, before):
		"""Stamp findings a person changed, and insist on a reason. Returns True if any changed."""
		old = {row.name: row for row in before.findings}
		changed = False
		for row in self.findings:
			previous = old.get(row.name)
			if previous and all(_same(previous.get(f), row.get(f)) for f in FACT_FIELDS):
				continue
			changed = True
			if not (row.change_reason or "").strip() or (
				previous and row.change_reason == previous.change_reason
			):
				frappe.throw(_("Row {0}: say why the finding was changed, in Change Reason.").format(row.idx))
			if previous and row.verdict != previous.verdict and not row.original_verdict:
				row.original_verdict = previous.verdict
			row.changed_by = frappe.session.user
		return changed or len(self.findings) != len(before.findings)

	def recalculate(self):
		notes = corrections.apply_to_dispute(self)
		if self.status in ("Sales Approval", "No Correction", "Waiting for Proof"):
			self.status = corrections.settled_status(self)
		return notes

	# ---------------------------------------------------------------------------------------------
	# Actions
	# ---------------------------------------------------------------------------------------------

	@frappe.whitelist()
	def start_investigation(self):
		"""Queue the agents. The form shows the status as they work."""
		self.check_permission("write")
		if self.is_new():
			frappe.throw(_("Save the dispute first."))
		if self.status not in agents.EDITABLE_STATUSES:
			frappe.throw(_("A dispute in status {0} cannot be investigated.").format(self.status))
		if not frappe.utils.strip_html(self.complaint_text or "").strip():
			frappe.throw(_("Link the complaint email or type the complaint first."))
		self.db_set({"status": "Investigating", "error_message": None})
		agents.enqueue_investigation(self.name)

	@frappe.whitelist()
	def calculate_corrections(self):
		"""Work out the corrections from the proven findings and save them as Proposed."""
		self.check_permission("write")
		if self.status in ("Investigating", *FROZEN_STATUSES):
			frappe.throw(_("Corrections cannot be calculated in status {0}.").format(self.status))
		notes = self.recalculate()
		self.save_as_system()
		if notes:
			frappe.msgprint("<br>".join(notes), title=_("Findings left out"))
		return notes

	@frappe.whitelist()
	def approve_sales(self):
		self._require(SALES_ROLE, "Sales Approval")
		if not any(c.status == "Proposed" for c in self.corrections):
			frappe.throw(_("There are no proposed corrections to approve."))
		self.sales_approver = frappe.session.user
		self.sales_approved_on = now_datetime()
		self.status = "Accounts Approval"
		self.save_as_system()
		self.add_comment("Comment", _("Approved by sales."))

	@frappe.whitelist()
	def approve_accounts(self):
		"""Approve and post the corrections, all in one transaction."""
		self._require(ACCOUNTS_ROLE, "Accounts Approval")
		if frappe.session.user == self.sales_approver:
			frappe.throw(_("The accounts approval must be given by someone other than the sales approver."))
		if self.posted_since_calculation():
			self.recalculate()
			self.status = corrections.settled_status(self)
			self.sales_approver = self.sales_approved_on = None
			self.save_as_system()
			frappe.msgprint(
				_(
					"Something was posted for this customer after the calculation. It was calculated again and needs new approval."
				),
				title=_("Nothing was posted"),
			)
			return []
		self.accounts_approver = frappe.session.user
		self.accounts_approved_on = now_datetime()
		made = posting.post_corrections(self)
		self.status = corrections.settled_status(self)
		self.draft_reply = (self.draft_reply or "") + self._posted_note({d.name for d in made})
		self.save_as_system()
		self.add_comment(
			"Comment",
			_("Approved by accounts. Posted: {0}").format(", ".join(f"{d.doctype} {d.name}" for d in made)),
		)
		return [{"doctype": d.doctype, "name": d.name} for d in made]

	@frappe.whitelist()
	def send_back(self, reason):
		"""Stop the approval and wait for more proof, for example a new message from the warehouse."""
		if self.status not in ("Sales Approval", "Accounts Approval"):
			frappe.throw(_("Only a dispute waiting for approval can be sent back."))
		roles = frappe.get_roles()
		if SALES_ROLE not in roles and ACCOUNTS_ROLE not in roles:
			frappe.throw(
				_("Only a sales or accounts manager can send a dispute back."), frappe.PermissionError
			)
		if not (reason or "").strip():
			frappe.throw(_("Say what proof is missing."))
		self.status = "Waiting for Proof"
		self.sales_approver = self.sales_approved_on = None
		self.accounts_approver = self.accounts_approved_on = None
		self.save_as_system()
		self.add_comment("Comment", _("Sent back for proof: {0}").format(frappe.utils.escape_html(reason)))

	def posted_since_calculation(self):
		"""Whether the ledger or a delivery of a customer in this dispute changed after the calculation."""
		customers = {self.customer, *(c.new_customer for c in self.corrections if c.new_customer)}
		since = [">", self.calculated_on]
		return bool(
			frappe.db.exists(
				"GL Entry", {"party_type": "Customer", "party": ["in", customers], "creation": since}
			)
			or frappe.db.exists(
				"Delivery Note", {"customer": self.customer, "docstatus": [">", 0], "modified": since}
			)
		)

	def _posted_note(self, made):
		"""The lines added to the draft reply once the corrections are posted. The agents write the reply
		before the approvals, so only this part may say that something was corrected."""
		totals = {}
		for row in self.corrections:
			if row.status == "Posted" and row.created_document in made:
				kind = row.correction_kind
				if kind == corrections.PAYMENT_REASSIGNMENT and row.new_customer != self.customer:
					kind = "Payment of another customer"
				key = (kind, row.created_document, row.original_document)
				totals[key] = totals.get(key, 0) + flt(row.total)

		texts = {
			corrections.CREDIT_NOTE: _("Credit note {0} for {1}, against invoice {2}"),
			corrections.DEBIT_NOTE: _("Debit note {0} for {1}, against invoice {2}"),
			corrections.NEW_INVOICE: _("Invoice {0} for {1}, for delivery {2}"),
			corrections.PAYMENT_REASSIGNMENT: _("Payment {0} for {1}, now recorded on your account"),
			"Payment of another customer": _("Payment {2} for {1}, moved to the customer who paid it"),
		}
		currency = frappe.get_cached_value("Company", self.company, "default_currency")
		lines = "".join(
			f"<li>{escape_html(texts[kind].format(created, fmt_money(total, currency=currency), original))}</li>"
			for (kind, created, original), total in totals.items()
		)
		heading = _("Update on {0}: the review is complete and the following has been posted:").format(
			formatdate(nowdate())
		)
		return f"<p>{heading}</p><ul>{lines}</ul>"

	def _require(self, role, status):
		self.check_permission("write")
		# Locks the dispute, so that of two approvals at the same moment the second sees the new status.
		current = frappe.db.get_value("Bill Dispute", self.name, "status", for_update=True)
		if self.status != status or current != status:
			frappe.throw(_("This dispute is not waiting for {0}.").format(status))
		if role not in frappe.get_roles():
			frappe.throw(_("Only a {0} can give this approval.").format(role), frappe.PermissionError)

	def save_as_system(self):
		self.flags.system_update = True
		self.save()
		self.flags.system_update = False


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def complaint_query(doctype, txt, searchfield, start, page_len, filters):
	"""Messages received from the customers the user may read. Frappe hides emails from anyone without
	an email account, which would leave a sales manager with an empty list."""
	frappe.has_permission("Bill Dispute", "write", throw=True)
	names = {"name": filters["customer"]} if (filters or {}).get("customer") else {}
	customers = frappe.get_list("Customer", filters=names, pluck="name", limit=0)
	if not customers:
		return []
	C = DocType("Communication")
	text = f"%{txt}%"
	return (
		frappe.qb.from_(C)
		.select(C.name, C.subject, C.reference_name)
		.where((C.communication_type == "Communication") & (C.sent_or_received == "Received"))
		.where((C.reference_doctype == "Customer") & C.reference_name.isin(customers))
		.where(C.name.like(text) | C.subject.like(text))
		.orderby(C.communication_date, order=Order.desc)
		.limit(page_len)
		.offset(start)
		.run()
	)


def _signature(doc):
	return (
		[tuple(_norm(r.get(f)) for f in FACT_FIELDS) for r in doc.findings],
		[tuple(_norm(r.get(f)) for f in CORRECTION_FIELDS) for r in doc.corrections],
	)


def _same(a, b):
	return _norm(a) == _norm(b)


def _norm(value):
	if value in (None, "", 0):
		return None
	if isinstance(value, int | float):
		return flt(value, 6)
	return value
