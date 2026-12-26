# Copyright (c) 2026, Adhithi M R and contributors
# For license information, please see license.txt

"""What each customer owes in the books, and what they will owe once waiting corrections are posted."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.query_builder import DocType
from frappe.query_builder.functions import Sum
from frappe.utils.data import flt

from bill_dispute.corrections import CREDIT_NOTE, PAYMENT_REASSIGNMENT


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return get_columns(), get_data(filters)


def get_columns():
	def money(fieldname, label):
		return {"fieldname": fieldname, "label": label, "fieldtype": "Currency", "width": 170}

	return [
		{
			"fieldname": "customer",
			"label": _("Customer"),
			"fieldtype": "Link",
			"options": "Customer",
			"width": 200,
		},
		money("books", _("Balance in Books")),
		money("posted", _("Corrections Posted")),
		money("waiting", _("Corrections Waiting")),
		money("after", _("Balance After Corrections")),
		{"fieldname": "not_proven", "label": _("Claims Not Proven"), "fieldtype": "Int", "width": 150},
	]


def get_data(filters):
	# get_list applies the reader's User Permissions on Customer.
	names = {"name": filters.customer} if filters.customer else {}
	customers = frappe.get_list("Customer", filters=names, pluck="name", order_by="name asc", limit=0)
	if not customers:
		return []
	books = _ledger_balances(filters.company, customers)
	posted, waiting = _corrections(filters.company)
	not_proven = _not_proven(filters.company)

	return [
		{
			"customer": c,
			"books": books[c],
			"posted": posted[c],
			"waiting": waiting[c],
			"after": flt(books[c] + waiting[c], 2),
			"not_proven": not_proven[c],
		}
		for c in customers
		if c in books or c in posted or c in waiting or c in not_proven
	]


def _ledger_balances(company, customers):
	GL = DocType("GL Entry")
	rows = (
		frappe.qb.from_(GL)
		.select(GL.party, Sum(GL.debit - GL.credit).as_("balance"))
		.where((GL.company == company) & (GL.party_type == "Customer") & (GL.is_cancelled == 0))
		.where(GL.party.isin(customers))
		.groupby(GL.party)
		.run(as_dict=True)
	)
	return defaultdict(float, {row.party: flt(row.balance, 2) for row in rows})


def _corrections(company):
	"""Effect of posted and waiting corrections on each customer's balance."""
	BD, DC, PE = DocType("Bill Dispute"), DocType("Dispute Correction"), DocType("Payment Entry")
	rows = (
		frappe.qb.from_(DC)
		.join(BD)
		.on(BD.name == DC.parent)
		.left_join(PE)
		.on((DC.original_doctype == "Payment Entry") & (PE.name == DC.original_document))
		.select(BD.customer, DC.correction_kind, DC.total, DC.status, DC.new_customer, PE.party, PE.docstatus)
		.where((BD.company == company) & DC.status.isin(["Posted", "Proposed"]))
		.run(as_dict=True)
	)
	totals = {"Posted": defaultdict(float), "Proposed": defaultdict(float)}
	for row in rows:
		total = totals[row.status]
		if row.correction_kind != PAYMENT_REASSIGNMENT:
			total[row.customer] += -flt(row.total) if row.correction_kind == CREDIT_NOTE else flt(row.total)
			continue
		total[row.new_customer] -= flt(row.total)
		# A cancelled payment that waits to be posted again no longer counts for its old customer.
		if row.party != row.new_customer and (row.status == "Posted" or row.docstatus == 1):
			total[row.party] += flt(row.total)
	return totals["Posted"], totals["Proposed"]


def _not_proven(company):
	BD, DF = DocType("Bill Dispute"), DocType("Dispute Finding")
	rows = (
		frappe.qb.from_(DF)
		.join(BD)
		.on(BD.name == DF.parent)
		.select(BD.customer)
		.where((BD.company == company) & (DF.verdict == "Not proven") & (BD.status != "Investigating"))
		.run(as_dict=True)
	)
	counts = defaultdict(int)
	for row in rows:
		counts[row.customer] += 1
	return counts
