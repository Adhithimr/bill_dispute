"""Who may read the agents' logs. search_payments looks at every customer's payments, so a log can hold
data of a customer the reader may not see."""

import frappe
from frappe.utils.data import cstr


def agent_run_query(user=None):
	user = user or frappe.session.user
	allowed = _allowed_customers(user)
	if allowed is None:
		return ""
	names = ", ".join(frappe.db.escape(c) for c in allowed) or "''"
	return (
		"`tabDispute Agent Run`.bill_dispute in "
		f"(select name from `tabBill Dispute` where customer in ({names}))"
	)


def agent_run_permission(doc, ptype=None, user=None):
	user = user or frappe.session.user
	allowed = _allowed_customers(user)
	if allowed is None:
		return True
	if doc.bill_dispute and frappe.db.get_value("Bill Dispute", doc.bill_dispute, "customer") not in allowed:
		return False
	for step in doc.get("steps") or []:
		if step.tool != "search_payments" or step.is_error:
			continue
		payments = frappe.parse_json(cstr(step.result) or "[]")
		if any(p.get("party") not in allowed for p in payments):
			return False
	return True


def _allowed_customers(user):
	"""The customers a user is limited to by User Permissions, or None for no limit."""
	if user == "Administrator":
		return None
	limits = frappe.permissions.get_user_permissions(user).get("Customer")
	return {row.get("doc") for row in limits} if limits else None
