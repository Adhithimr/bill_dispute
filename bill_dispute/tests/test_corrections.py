import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase

from bill_dispute.corrections import (
	CREDIT_NOTE,
	DEBIT_NOTE,
	NEW_INVOICE,
	PAYMENT_REASSIGNMENT,
	CorrectionError,
	amounts,
	calculate,
	line_corrections,
	true_line,
)


def finding(**values):
	return frappe._dict({"raised_by": "Customer", "verdict": "True", **values})


class TestCorrectionMaths(UnitTestCase):
	def test_rate_and_quantity_on_one_line_are_not_credited_twice(self):
		# Billed 100 @ 110, truth 90 @ 100: 11000 billed, 9000 owed.
		lines = line_corrections(100, 110, 90, 100)
		self.assertEqual(lines, [(CREDIT_NOTE, 10, 110), (CREDIT_NOTE, 90, 10)])
		self.assertEqual(sum(q * r for _, q, r in lines), 2000)

	def test_lamps_example_from_the_brief(self):
		# 100 lamps billed at 60; 90 were received and the price is 50. The credit is 1,500, not 1,600.
		findings = [finding(type="Price", fact_rate=50), finding(type="Quantity", fact_qty=90)]
		qty, rate = true_line(100, 60, findings)
		credit = sum(q * r for _kind, q, r in line_corrections(100, 60, qty, rate))
		self.assertEqual((qty * rate, credit), (4500, 1500))

	def test_price_and_discount_together(self):
		findings = [finding(type="Price", fact_rate=100), finding(type="Discount", fact_discount_percent=5)]
		self.assertEqual(true_line(10, 110, findings), (10, 95))

	def test_under_billing_gives_debit_notes(self):
		lines = line_corrections(10, 100, 12, 90)
		self.assertEqual(lines, [(DEBIT_NOTE, 2, 90), (CREDIT_NOTE, 10, 10)])
		self.assertEqual(sum((q * r if k == DEBIT_NOTE else -q * r) for k, q, r in lines), 80)

	def test_nothing_to_correct(self):
		self.assertEqual(line_corrections(50, 200, 50, 200), [])

	def test_amounts_round_to_paise(self):
		self.assertEqual(amounts(3, 33.333, 18), (100.0, 18.0, 118.0))

	def test_true_line_combines_findings(self):
		found = [
			finding(type="Goods Returned", fact_qty=5),
			finding(type="Price", fact_rate=950),
		]
		self.assertEqual(true_line(40, 1000, found), (35, 950))

	def test_discount_applies_to_the_true_rate(self):
		self.assertEqual(true_line(200, 200, [finding(type="Discount", fact_discount_percent=5)]), (200, 190))

	def test_billed_twice_zeroes_the_line(self):
		self.assertEqual(true_line(30, 300, [finding(type="Billed Twice")]), (0, 300))

	def test_conflicting_findings_are_refused(self):
		with self.assertRaises(CorrectionError):
			true_line(10, 100, [finding(type="Price", fact_rate=90), finding(type="Price", fact_rate=80)])

	def test_more_returned_than_billed_is_refused(self):
		with self.assertRaises(CorrectionError):
			true_line(10, 100, [finding(type="Goods Returned", fact_qty=11)])


class TestCorrectionsOnSampleCases(IntegrationTestCase):
	"""Uses the documents from sample_data/cases.json; skipped on a site without them."""

	def setUp(self):
		if not frappe.db.exists("Sales Invoice", "SI-A1"):
			self.skipTest("sample cases are not loaded")

	def test_aster_price_and_short_delivery(self):
		rows, notes = calculate(
			[
				finding(
					idx=1,
					type="Price",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-A1",
					fact_rate=100,
				),
				finding(
					idx=2,
					type="Quantity",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-A1",
					fact_qty=90,
				),
			]
		)
		self.assertEqual(notes, [])
		self.assertEqual(
			[
				(r["correction_kind"], r["qty"], r["rate"], r["net_amount"], r["gst_amount"], r["total"])
				for r in rows
			],
			[(CREDIT_NOTE, 10, 110, 1100, 198, 1298), (CREDIT_NOTE, 90, 10, 900, 162, 1062)],
		)
		self.assertTrue(
			all(r["original_document"] == "SI-A1" and r["item_code"] == "Storage Box" for r in rows)
		)

	def test_fern_partial_return_and_agreed_price(self):
		# The customer asked for 900 and 5 monitors; the agreed price was 950 and 5 were accepted in the end.
		rows, _ = calculate(
			[
				finding(
					type="Price",
					verdict="Partly true",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-F1",
					fact_rate=950,
				),
				finding(
					type="Goods Returned",
					verdict="Partly true",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-F1",
					fact_qty=5,
				),
			]
		)
		self.assertEqual(
			[(r["qty"], r["rate"], r["net_amount"]) for r in rows], [(5, 1000, 5000), (35, 50, 1750)]
		)

	def test_elm_false_duplicate_but_unbilled_delivery(self):
		rows, notes = calculate(
			[
				finding(
					idx=1,
					type="Billed Twice",
					verdict="False",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-E2",
				),
				finding(
					idx=2,
					raised_by="Agent",
					type="Not Billed",
					bill_or_delivery_type="Delivery Note",
					bill_or_delivery="DN-E3",
				),
			]
		)
		self.assertEqual(len(notes), 1)
		self.assertEqual(
			[(r["correction_kind"], r["original_document"], r["qty"], r["rate"], r["total"]) for r in rows],
			[(NEW_INVOICE, "DN-E3", 10, 300, 3540)],
		)

	def test_same_delivery_is_billed_once(self):
		unbilled = {
			"type": "Not Billed",
			"bill_or_delivery_type": "Delivery Note",
			"bill_or_delivery": "DN-E3",
		}
		rows, _ = calculate([finding(idx=1, **unbilled), finding(idx=2, item="Chair", **unbilled)])
		self.assertEqual([(r["original_document"], r["qty"]) for r in rows], [("DN-E3", 10)])
		with self.assertRaisesRegex(CorrectionError, "different quantity"):
			calculate([finding(idx=1, **unbilled), finding(idx=2, fact_qty=5, **unbilled)])

	def test_cedar_payment_booked_to_wrong_customer(self):
		rows, _ = calculate(
			[
				finding(
					type="Payment",
					bill_or_delivery_type="Payment Entry",
					bill_or_delivery="PAY-C1",
					correct_customer="Cedar Hotels",
				),
			]
		)
		self.assertEqual(
			[(r["correction_kind"], r["original_document"], r["total"]) for r in rows],
			[(PAYMENT_REASSIGNMENT, "PAY-C1", 23600)],
		)
		self.assertEqual(rows[0]["new_customer"], "Cedar Hotels")

	def test_unproven_and_challenged_findings_give_nothing(self):
		rows, notes = calculate(
			[
				finding(
					type="Quantity",
					verdict="False",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-B1",
					fact_qty=50,
				),
				finding(type="Other", verdict="Not proven"),
				finding(
					type="Price",
					challenger_verdict="Disagree",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-G1",
					fact_rate=0.01,
				),
			]
		)
		self.assertEqual(rows, [])
		self.assertEqual(len(notes), 3)

	def test_line_finding_must_point_to_an_invoice(self):
		with self.assertRaises(CorrectionError):
			calculate(
				[
					finding(
						type="Quantity",
						bill_or_delivery_type="Delivery Note",
						bill_or_delivery="DN-B1",
						fact_qty=40,
					)
				]
			)
