"""Measures the agents: runs the seven sample disputes with the real model and compares the findings
with the answers worked out by hand.

bench --site SITE execute bill_dispute.evaluate.run
bench --site SITE execute bill_dispute.evaluate.run --kwargs "{'only': 'Elm Events'}"

Run it on freshly loaded sample data. The disputes it makes are deleted at the end.
"""

import frappe
from frappe.utils.data import flt

from bill_dispute import agents, llm

# message id of the complaint: (expected findings, expected total of the corrections).
# A finding is (type, accepted verdicts, fact field, fact value).
EXPECTED = {
	"a-msg": ([("Price", ["True"], "fact_rate", 100), ("Quantity", ["True"], "fact_qty", 90)], -2360),
	"b-msg": ([("Quantity", ["False"], None, None)], 0),
	"c-msg": ([("Payment", ["True"], "correct_customer", "Cedar Hotels")], 23600),
	# 5% was promised for payment within 10 days; the bill of 1 June was paid on 20 June.
	"d-msg": ([("Discount", ["False"], None, None)], 0),
	"e-msg": (
		[("Billed Twice", ["False"], None, None), ("Not Billed", ["True"], "bill_or_delivery", "DN-E3")],
		3540,
	),
	"f-msg": (
		[("Goods Returned", ["Partly true"], "fact_qty", 3), ("Price", ["Partly true"], "fact_rate", 950)],
		-5723,
	),
	# The complaint names no mistake, and the bill agrees with the order and the signed delivery note.
	"g-msg": ([("Other", ["False", "Not proven"], None, None)], 0),
}


def run(only=None):
	results = []
	print(f"Model: {llm.settings().model}")
	for message_id, (expected, total) in EXPECTED.items():
		complaint = frappe.db.get_value(
			"Communication", {"message_id": message_id}, ["name", "reference_name"], as_dict=True
		)
		if not complaint or (only and complaint.reference_name != only):
			continue
		results.append(_run_one(complaint, expected, total))
	print(f"{sum(results)} of {len(results)} passed")


def _run_one(complaint, expected, total):
	dispute = frappe.new_doc("Bill Dispute")
	dispute.update(
		{
			"customer": complaint.reference_name,
			"company": frappe.db.get_value("Sales Invoice", "SI-A1", "company"),
			"complaint": complaint.name,
		}
	)
	dispute.insert()
	agents.investigate(dispute.name)
	dispute.reload()
	runs = frappe.get_all(
		"Dispute Agent Run", filters={"bill_dispute": dispute.name}, fields=["name", "requests_used"]
	)
	problems = _problems(dispute, expected, total)

	print(
		f"\n{dispute.customer}: {'FAIL' if problems else 'PASS'}, {sum(r.requests_used for r in runs)} requests"
	)
	print(
		"  expected:", "; ".join(f"{t} {'/'.join(v)} {value or ''}".strip() for t, v, _f, value in expected)
	)
	print("  actual:  ", "; ".join(_describe(f) for f in dispute.findings) or dispute.error_message)
	for problem in problems:
		print("  problem: ", problem)

	for r in runs:
		frappe.delete_doc("Dispute Agent Run", r.name)
	frappe.delete_doc("Bill Dispute", dispute.name)
	frappe.db.commit()
	return not problems


def _describe(f):
	facts = [
		f.fact_qty and f"qty {f.fact_qty:g}",
		f.fact_rate and f"rate {f.fact_rate:g}",
		f.correct_customer,
	]
	return " ".join(filter(None, [f.type, f.verdict, f.bill_or_delivery, *facts]))


def _problems(dispute, expected, total):
	if dispute.status == "Failed":
		return [dispute.error_message]
	problems, matched = [], set()
	for kind, verdicts, field, value in expected:
		found = [f for f in dispute.findings if f.type == kind]
		good = [f for f in found if f.verdict in verdicts and (not field or f.get(field) == value)]
		if good:
			matched.update(f.name for f in good)
		else:
			problems.append(f"no correct {kind} finding")
	problems += [
		f"unexpected finding: {_describe(f)}"
		for f in dispute.findings
		if f.name not in matched and f.verdict in agents.PROVEN
	]
	actual = sum(
		-flt(c.total) if c.correction_kind == "Credit Note" else flt(c.total) for c in dispute.corrections
	)
	if abs(actual - total) > 0.05:
		problems.append(f"corrections total {actual:g}, expected {total:g}")
	return problems
