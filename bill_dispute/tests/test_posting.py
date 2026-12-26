"""Approvals and posting, on the sample cases. Each test posts real documents and is rolled back."""

import frappe
from frappe.tests import IntegrationTestCase

from bill_dispute.bill_dispute.doctype.bill_dispute.bill_dispute import complaint_query
from bill_dispute.bill_dispute.report.true_customer_balance.true_customer_balance import execute
from bill_dispute.corrections import calculate, settled_status

SALES = "bd-sales@example.com"
ACCOUNTS = "bd-accounts@example.com"
BOTH = "bd-both@example.com"


def make_user(email, roles):
	if frappe.db.exists("User", email):
		user = frappe.get_doc("User", email)
	else:
		user = frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": email.split("@")[0], "send_welcome_email": 0}
		)
		user.insert(ignore_permissions=True)
	user.add_roles(*roles)


def finding(**values):
	return {"raised_by": "Customer", "verdict": "True", "what_is_claimed": "claim", **values}


class TestPosting(IntegrationTestCase):
	def setUp(self):
		if not frappe.db.exists("Sales Invoice", "SI-A1"):
			self.skipTest("sample cases are not loaded")
		frappe.set_user("Administrator")
		make_user(SALES, ["Sales Manager", "Sales User"])
		make_user(ACCOUNTS, ["Accounts Manager", "Accounts User", "Sales User"])
		make_user(BOTH, ["Sales Manager", "Accounts Manager", "Accounts User", "Sales User"])
		self.company = frappe.db.get_value("Sales Invoice", "SI-A1", "company")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def make_dispute(self, customer, findings):
		dispute = frappe.get_doc(
			{
				"doctype": "Bill Dispute",
				"customer": customer,
				"company": self.company,
				"complaint_text": "test complaint",
				"status": "Sales Approval",
				"findings": findings,
			}
		)
		dispute.flags.system_update = True
		dispute.insert(ignore_permissions=True)
		dispute.calculate_corrections()
		return dispute

	def approve(self, dispute):
		frappe.set_user(SALES)
		dispute = frappe.get_doc("Bill Dispute", dispute.name)
		dispute.approve_sales()
		self.assertNotIn("has been posted", dispute.draft_reply or "")
		frappe.set_user(ACCOUNTS)
		dispute = frappe.get_doc("Bill Dispute", dispute.name)
		made = dispute.approve_accounts()
		frappe.set_user("Administrator")
		dispute.reload()
		return dispute, made

	def test_aster_credit_note(self):
		dispute = self.make_dispute(
			"Aster Stores",
			[
				finding(
					type="Price",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-A1",
					fact_rate=100,
				),
				finding(
					type="Quantity",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-A1",
					fact_qty=90,
				),
			],
		)
		dispute, made = self.approve(dispute)

		self.assertEqual(dispute.status, "Corrected")
		self.assertEqual((dispute.sales_approver, dispute.accounts_approver), (SALES, ACCOUNTS))
		self.assertEqual(len(made), 1)
		note = frappe.get_doc("Sales Invoice", made[0]["name"])
		self.assertEqual((note.docstatus, note.is_return, note.return_against), (1, 1, "SI-A1"))
		self.assertEqual([(i.qty, i.rate) for i in note.items], [(-10, 110), (-90, 10)])
		self.assertEqual((note.net_total, note.grand_total), (-2000, -2360))
		# The reply names the document once, with the total of both corrections.
		self.assertEqual(dispute.draft_reply.count(note.name), 1)
		self.assertIn("2,360.00, against invoice SI-A1", dispute.draft_reply)
		# SI-A1 is already paid, so the credit stays on the credit note for the customer to use.
		self.assertEqual((note.update_outstanding_for_self, note.outstanding_amount), (1, -2360))
		self.assertTrue(
			all(c.status == "Posted" and c.created_document == note.name for c in dispute.corrections)
		)

	def test_fern_credit_note_for_return_and_price(self):
		dispute = self.make_dispute(
			"Fern Clinics",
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
			],
		)
		_, made = self.approve(dispute)
		note = frappe.get_doc("Sales Invoice", made[0]["name"])
		self.assertEqual((note.grand_total, note.update_outstanding_for_self), (-(6750 * 1.18), 0))
		self.assertEqual(
			frappe.db.get_value("Sales Invoice", "SI-F1", "outstanding_amount"), 47200 - 6750 * 1.18
		)

	def test_debit_note_when_billed_too_low(self):
		dispute = self.make_dispute(
			"Birch Retail",
			[
				finding(
					type="Price",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-B1",
					fact_rate=210,
				)
			],
		)
		_, made = self.approve(dispute)
		note = frappe.get_doc("Sales Invoice", made[0]["name"])
		self.assertEqual((note.is_debit_note, note.is_return, note.return_against), (1, 0, "SI-B1"))
		self.assertEqual([(i.qty, i.rate) for i in note.items], [(50, 10)])
		self.assertEqual(note.grand_total, 590)

	def test_elm_new_invoice_for_unbilled_delivery(self):
		dispute = self.make_dispute(
			"Elm Events",
			[
				finding(
					raised_by="Agent",
					type="Not Billed",
					bill_or_delivery_type="Delivery Note",
					bill_or_delivery="DN-E3",
				)
			],
		)
		_, made = self.approve(dispute)
		invoice = frappe.get_doc("Sales Invoice", made[0]["name"])
		self.assertEqual((invoice.customer, invoice.is_return, invoice.grand_total), ("Elm Events", 0, 3540))
		self.assertEqual([(i.delivery_note, i.qty, i.rate) for i in invoice.items], [("DN-E3", 10, 300)])
		self.assertEqual(frappe.db.get_value("Delivery Note", "DN-E3", "per_billed"), 100)

	def test_cedar_payment_moves_to_the_right_customer(self):
		dispute = self.make_dispute(
			"Cedar Hotels",
			[
				finding(
					type="Payment",
					bill_or_delivery_type="Payment Entry",
					bill_or_delivery="PAY-C1",
					correct_customer="Cedar Hotels",
				)
			],
		)
		dispute, made = self.approve(dispute)
		self.assertIn(f"Payment {made[0]['name']} for", dispute.draft_reply)
		self.assertIn("now recorded on your account", dispute.draft_reply)
		self.assertEqual(frappe.db.get_value("Payment Entry", "PAY-C1", "docstatus"), 2)
		payment = frappe.get_doc("Payment Entry", made[0]["name"])
		self.assertEqual(
			(payment.party, payment.amended_from, payment.paid_amount), ("Cedar Hotels", "PAY-C1", 23600)
		)
		self.assertEqual(
			[(r.reference_name, r.allocated_amount) for r in payment.references], [("SI-C1", 23600)]
		)
		self.assertEqual(frappe.db.get_value("Sales Invoice", "SI-C1", "outstanding_amount"), 0)
		self.assertEqual(frappe.db.get_value("Sales Invoice", "SI-C2", "outstanding_amount"), 23600)

	def test_one_person_cannot_give_both_approvals(self):
		dispute = self.make_dispute(
			"Aster Stores",
			[
				finding(
					type="Price",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-A1",
					fact_rate=100,
				)
			],
		)
		frappe.set_user(BOTH)
		dispute = frappe.get_doc("Bill Dispute", dispute.name)
		dispute.approve_sales()
		with self.assertRaisesRegex(frappe.ValidationError, "someone other than the sales approver"):
			frappe.get_doc("Bill Dispute", dispute.name).approve_accounts()

	def test_roles_and_order_are_enforced(self):
		dispute = self.make_dispute(
			"Aster Stores",
			[
				finding(
					type="Price",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-A1",
					fact_rate=100,
				)
			],
		)
		frappe.set_user(ACCOUNTS)
		with self.assertRaises(frappe.ValidationError):  # not waiting for accounts yet
			frappe.get_doc("Bill Dispute", dispute.name).approve_accounts()
		with self.assertRaises(frappe.PermissionError):  # accounts cannot give the sales approval
			frappe.get_doc("Bill Dispute", dispute.name).approve_sales()

	def test_findings_are_frozen_after_sales_approval(self):
		dispute = self.make_dispute(
			"Aster Stores",
			[
				finding(
					type="Price",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-A1",
					fact_rate=100,
				)
			],
		)
		frappe.set_user(SALES)
		dispute = frappe.get_doc("Bill Dispute", dispute.name)
		dispute.approve_sales()
		dispute = frappe.get_doc("Bill Dispute", dispute.name)
		dispute.findings[0].fact_rate = 50
		dispute.findings[0].change_reason = "cheaper"
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be changed after sales approval"):
			dispute.save()

	def test_human_change_needs_a_reason_and_recalculates(self):
		dispute = self.make_dispute(
			"Aster Stores",
			[
				finding(
					type="Price",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-A1",
					fact_rate=100,
				)
			],
		)
		frappe.set_user(SALES)
		dispute = frappe.get_doc("Bill Dispute", dispute.name)
		dispute.findings[0].verdict = "False"
		with self.assertRaisesRegex(frappe.ValidationError, "Change Reason"):
			dispute.save()
		dispute = frappe.get_doc("Bill Dispute", dispute.name)
		dispute.findings[0].verdict = "False"
		dispute.findings[0].change_reason = "The order was revised to 110 by phone."
		dispute.save()
		dispute.reload()
		self.assertEqual(
			(dispute.findings[0].changed_by, dispute.findings[0].original_verdict), (SALES, "True")
		)
		self.assertEqual((dispute.status, len(dispute.corrections)), ("No Correction", 0))

	def test_send_back_clears_approvals(self):
		dispute = self.make_dispute(
			"Fern Clinics",
			[
				finding(
					type="Goods Returned",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-F1",
					fact_qty=3,
				)
			],
		)
		frappe.set_user(SALES)
		dispute = frappe.get_doc("Bill Dispute", dispute.name)
		dispute.approve_sales()
		frappe.set_user(ACCOUNTS)
		dispute = frappe.get_doc("Bill Dispute", dispute.name)
		dispute.send_back("The warehouse found a second carton.")
		dispute.reload()
		self.assertEqual((dispute.status, dispute.sales_approver), ("Waiting for Proof", None))
		self.assertTrue(all(c.status == "Proposed" for c in dispute.corrections))

	def test_failed_posting_keeps_nothing(self):
		dispute = self.make_dispute(
			"Aster Stores",
			[
				finding(
					type="Price",
					bill_or_delivery_type="Sales Invoice",
					bill_or_delivery="SI-A1",
					fact_rate=100,
				)
			],
		)
		frappe.db.set_value("Dispute Correction", dispute.corrections[0].name, "total", 1)  # tampered
		frappe.db.set_value("Dispute Correction", dispute.corrections[0].name, "net_amount", 1)
		frappe.set_user(SALES)
		frappe.get_doc("Bill Dispute", dispute.name).approve_sales()
		frappe.set_user(ACCOUNTS)
		with self.assertRaisesRegex(frappe.ValidationError, "approved correction is"):
			frappe.get_doc("Bill Dispute", dispute.name).approve_accounts()

	def fern_findings(self, returned):
		bill = {
			"bill_or_delivery_type": "Sales Invoice",
			"bill_or_delivery": "SI-F1",
			"verdict": "Partly true",
		}
		return [
			finding(type="Price", fact_rate=950, **bill),
			finding(type="Goods Returned", fact_qty=returned, **bill),
		]

	def reinvestigated(self, dispute, findings):
		"""The dispute as the agents leave it after looking again."""
		dispute.set("findings", findings)
		dispute.draft_reply = None
		dispute.recalculate()
		dispute.status = settled_status(dispute)
		dispute.save_as_system()
		return dispute

	def balance(self, customer):
		rows = execute({"company": self.company, "customer": customer})[1]
		ledger = frappe.get_all(
			"GL Entry",
			filters={"party_type": "Customer", "party": customer, "is_cancelled": 0, "company": self.company},
			fields=["debit", "credit"],
		)
		self.assertAlmostEqual(rows[0]["books"], sum(g.debit - g.credit for g in ledger), 2)
		return rows[0]

	def test_new_proof_posts_only_the_difference(self):
		dispute = self.make_dispute("Fern Clinics", self.fern_findings(3))
		before = self.balance("Fern Clinics")
		self.assertEqual((before["books"], before["waiting"], before["after"]), (47200, -5723, 41477))
		dispute, first = self.approve(dispute)
		self.assertEqual((self.balance("Fern Clinics")["books"], dispute.status), (41477, "Corrected"))

		# The same findings again: nothing is left to correct.
		dispute = self.reinvestigated(dispute, self.fern_findings(3))
		self.assertEqual(
			(dispute.status, [c.status for c in dispute.corrections]), ("Corrected", ["Posted"] * 2)
		)

		# The second carton: 2 more monitors at the right price of 950, plus GST.
		dispute = self.reinvestigated(dispute, self.fern_findings(5))
		new = [c for c in dispute.corrections if c.status == "Proposed"]
		self.assertEqual([(c.qty, c.rate, c.total) for c in new], [(2, 950, 2242)])
		dispute, second = self.approve(dispute)
		self.assertNotEqual(first[0]["name"], second[0]["name"])
		self.assertEqual(frappe.db.get_value("Sales Invoice", first[0]["name"], "docstatus"), 1)
		self.assertEqual(self.balance("Fern Clinics")["books"], 35 * 950 * 1.18)
		self.assertFalse(calculate(self.fern_findings(5))[0])

	def test_recalculating_after_posting_gives_nothing(self):
		payment = finding(
			type="Payment",
			bill_or_delivery_type="Payment Entry",
			bill_or_delivery="PAY-C1",
			correct_customer="Cedar Hotels",
		)
		unbilled = finding(type="Not Billed", bill_or_delivery_type="Delivery Note", bill_or_delivery="DN-E3")
		price = finding(
			type="Price", bill_or_delivery_type="Sales Invoice", bill_or_delivery="SI-B1", fact_rate=210
		)
		for customer, row, balance in (
			("Cedar Hotels", payment, 0),
			("Elm Events", unbilled, 24780),
			("Birch Retail", price, 12390),
		):
			with self.subTest(customer):
				frappe.set_user("Administrator")
				self.approve(self.make_dispute(customer, [row]))
				self.assertEqual(calculate([row])[0], [])
				self.assertEqual(self.balance(customer)["books"], balance)

	def test_a_document_posted_later_stops_the_approval(self):
		dispute = self.make_dispute("Fern Clinics", self.fern_findings(3))
		self.approve(self.make_dispute("Fern Clinics", self.fern_findings(3)))
		dispute, made = self.approve(dispute)
		self.assertEqual((made, dispute.accounts_approver, dispute.sales_approver), ([], None, None))
		self.assertFalse(dispute.corrections)

	def test_double_click_posts_once(self):
		dispute = self.make_dispute("Fern Clinics", self.fern_findings(3))
		frappe.set_user(SALES)
		frappe.get_doc("Bill Dispute", dispute.name).approve_sales()
		frappe.set_user(ACCOUNTS)
		first, second = (frappe.get_doc("Bill Dispute", dispute.name) for _ in range(2))
		first.approve_accounts()
		with self.assertRaisesRegex(frappe.ValidationError, "not waiting for"):
			second.approve_accounts()
		self.assertEqual(frappe.db.count("Sales Invoice", {"return_against": "SI-F1", "docstatus": 1}), 1)

	def test_cancelled_correction_returns_to_accounts(self):
		payment = finding(
			type="Payment",
			bill_or_delivery_type="Payment Entry",
			bill_or_delivery="PAY-C1",
			correct_customer="Cedar Hotels",
		)
		for customer, findings in (("Fern Clinics", self.fern_findings(3)), ("Cedar Hotels", [payment])):
			with self.subTest(customer):
				frappe.set_user("Administrator")
				dispute, made = self.approve(self.make_dispute(customer, findings))
				books = self.balance(customer)["books"]
				frappe.get_doc(made[0]["doctype"], made[0]["name"]).cancel()
				dispute.reload()
				self.assertEqual((dispute.status, dispute.accounts_approver), ("Accounts Approval", None))
				self.assertEqual({c.status for c in dispute.corrections}, {"Proposed"})
				frappe.set_user(ACCOUNTS)
				self.assertEqual(len(frappe.get_doc("Bill Dispute", dispute.name).approve_accounts()), 1)
				frappe.set_user("Administrator")
				self.assertEqual(self.balance(customer)["books"], books)

	def test_unproven_part_keeps_the_dispute_open(self):
		findings = [*self.fern_findings(3), finding(type="Other", verdict="Not proven")]
		dispute, made = self.approve(self.make_dispute("Fern Clinics", findings))
		self.assertEqual((len(made), dispute.status), (1, "Waiting for Proof"))
		self.assertEqual(self.balance("Fern Clinics")["not_proven"], 1)

	def test_user_permissions_hold_in_report_and_logs(self):
		dispute = self.make_dispute("Fern Clinics", self.fern_findings(3))
		run = frappe.get_doc(
			{
				"doctype": "Dispute Agent Run",
				"bill_dispute": dispute.name,
				"agent": "Investigator",
				"status": "Completed",
				"steps": [{"step_no": 1, "tool": "search_payments", "result": '[{"party": "Cedar Homes"}]'}],
			}
		).insert()
		self.assertTrue(frappe.has_permission("Dispute Agent Run", "read", run, user=SALES))
		frappe.permissions.add_user_permission("Customer", "Fern Clinics", SALES, ignore_permissions=True)
		self.assertFalse(frappe.has_permission("Dispute Agent Run", "read", run, user=SALES))
		frappe.set_user(SALES)
		self.assertEqual({r["customer"] for r in execute({"company": self.company})[1]}, {"Fern Clinics"})

	def test_sales_manager_sees_only_complaints_of_customers(self):
		frappe.set_user(SALES)
		found = complaint_query("Communication", "", "name", 0, 50, {"customer": "Elm Events"})
		self.assertEqual([row[1:] for row in found], [("Same bill sent twice", "Elm Events")])
		self.assertEqual(
			{row[2] for row in complaint_query("Communication", "", "name", 0, 50, {})} & {None}, set()
		)
