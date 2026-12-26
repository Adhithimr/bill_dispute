"""The agent pipeline, run against the sample cases with a scripted fake in place of Gemini."""

import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from bill_dispute import agents
from bill_dispute.agents import AgentError, investigate


def call(tool, **arguments):
	return {"name": tool, "arguments": arguments}


def submit(**answer):
	return call("submit_answer", **answer)


class FakeGemini:
	"""Plays back a script of turns per agent. Each turn is the list of calls the model makes."""

	def __init__(self, script):
		self.script = {agent: list(turns) for agent, turns in script.items()}
		self.prompts = {agent: [] for agent in script}

	def generate(self, system, history, tools, config=None):
		agent = next(a for a in ("Reader", "Investigator", "Challenger") if f"You are the {a}." in system)
		if len(history) == 1:
			self.prompts[agent].append(history[0]["parts"][0]["text"])
		turns = self.script[agent]
		calls = turns.pop(0) if len(turns) > 1 else turns[0]
		return {
			"role": "model",
			"parts": [{"functionCall": {"name": c["name"], "args": c["arguments"]}} for c in calls],
		}, calls


def message(message_id):
	return frappe.db.get_value("Communication", {"message_id": message_id}, "name")


class TestAgents(IntegrationTestCase):
	def setUp(self):
		if not frappe.db.exists("Sales Invoice", "SI-A1"):
			self.skipTest("sample cases are not loaded")
		self.company = frappe.db.get_value("Sales Invoice", "SI-A1", "company")

	def make_dispute(self, complaint_id):
		return frappe.get_doc(
			{"doctype": "Bill Dispute", "company": self.company, "complaint": message(complaint_id)}
		).insert(ignore_permissions=True)

	def run_pipeline(self, dispute, script, max_requests=8):
		fake = FakeGemini(script)
		config = frappe._dict(model="fake", api_key="x", max_requests=max_requests)
		with (
			patch("bill_dispute.llm.generate", fake.generate),
			patch("bill_dispute.llm.settings", return_value=config),
		):
			investigate(dispute.name)
		dispute.reload()
		return fake

	def aster_script(self, challenger_turns=None):
		return {
			"Reader": [
				[call("get_document", doctype="Sales Invoice", name="SI-A1")],
				[
					submit(
						claims=[
							{
								"type": "Price",
								"what_is_claimed": "Charged 110, order was 100",
								"bill_or_delivery_type": "Sales Invoice",
								"bill_or_delivery": "SI-A1",
							},
							{
								"type": "Quantity",
								"what_is_claimed": "Got 10 boxes less",
								"bill_or_delivery_type": "Sales Invoice",
								"bill_or_delivery": "SI-A1",
							},
						]
					)
				],
			],
			"Investigator": [
				[
					call("get_document", doctype="Sales Order", name="SO-A1"),
					call("get_messages", doctype="Delivery Note", name="DN-A1"),
				],
				[
					submit(
						findings=[
							{
								"finding": 1,
								"verdict": "True",
								"true_fact": "SO-A1 is at 100.",
								"fact_rate": 100,
								"proof_doctype": "Sales Order",
								"proof_name": "SO-A1",
							},
							{
								"finding": 2,
								"verdict": "True",
								"true_fact": "Only 90 delivered.",
								"fact_qty": 90,
								"proof_doctype": "Communication",
								"proof_name": message("a-pod"),
								"proof_quote": "signed for  90 boxes",
							},
						],
						summary="Both claims hold.",
						draft_reply="Dear Aster Stores,\n\nYou are right on both points.",
					)
				],
			],
			"Challenger": challenger_turns
			or [
				[
					submit(
						reviews=[
							{"finding": 1, "challenger_verdict": "Agree", "reason": "ok"},
							{"finding": 2, "challenger_verdict": "Agree", "reason": "ok"},
						]
					)
				]
			],
		}

	def test_complaint_fills_customer_and_text(self):
		dispute = self.make_dispute("a-msg")
		self.assertEqual(dispute.customer, "Aster Stores")
		self.assertIn("charged 110", dispute.complaint_text)

	def test_aster_end_to_end(self):
		dispute = self.make_dispute("a-msg")
		self.run_pipeline(dispute, self.aster_script())

		self.assertEqual(dispute.status, "Sales Approval")
		self.assertEqual(
			[(f.raised_by, f.type, f.verdict) for f in dispute.findings],
			[("Customer", "Price", "True"), ("Customer", "Quantity", "True")],
		)
		self.assertEqual(sum(c.total for c in dispute.corrections), 2360)
		self.assertIn("<p>You are right on both points.</p>", dispute.draft_reply)

		runs = frappe.get_all(
			"Dispute Agent Run",
			filters={"bill_dispute": dispute.name},
			fields=["name", "agent", "status"],
			order_by="creation asc",
		)
		self.assertEqual(
			[(r.agent, r.status) for r in runs],
			[("Reader", "Completed"), ("Investigator", "Completed"), ("Challenger", "Completed")],
		)
		steps = frappe.get_doc("Dispute Agent Run", runs[1].name).steps
		self.assertEqual([s.tool for s in steps], ["get_document", "get_messages", "submit_answer"])
		self.assertIn("SO-A1", steps[0].result)

	def test_challenger_disagreement_goes_back_and_blocks_the_correction(self):
		dispute = self.make_dispute("a-msg")
		disagree = submit(
			reviews=[
				{"finding": 1, "challenger_verdict": "Agree", "reason": "ok"},
				{"finding": 2, "challenger_verdict": "Disagree", "reason": "The driver note is unsigned."},
			]
		)
		still = submit(
			reviews=[{"finding": 2, "challenger_verdict": "Disagree", "reason": "Still unsigned."}]
		)
		script = self.aster_script(challenger_turns=[[disagree], [still]])
		script["Investigator"].append(script["Investigator"][1])  # second round answers both again
		fake = self.run_pipeline(dispute, script)

		self.assertEqual(len(fake.prompts["Investigator"]), 2)
		self.assertIn("The driver note is unsigned.", fake.prompts["Investigator"][1])
		self.assertNotIn('"finding": 1', fake.prompts["Investigator"][1])
		self.assertEqual([f.challenger_verdict for f in dispute.findings], ["Agree", "Disagree"])
		self.assertEqual(dispute.findings[1].challenge_round, 2)
		self.assertEqual(
			(dispute.findings[1].verdict, dispute.findings[1].original_verdict), ("Not proven", "True")
		)
		# Only the agreed price finding is corrected: 100 boxes at 10 less.
		self.assertEqual([(c.qty, c.rate) for c in dispute.corrections], [(100, 10)])

	def test_customer_cannot_prove_their_own_claim(self):
		dispute = self.make_dispute("g-msg")
		self.run_pipeline(
			dispute,
			{
				"Reader": [
					[
						submit(
							claims=[
								{
									"type": "Other",
									"what_is_claimed": "SI-G1 is not right",
									"bill_or_delivery_type": "Sales Invoice",
									"bill_or_delivery": "SI-G1",
								}
							]
						)
					]
				],
				"Investigator": [
					[
						submit(
							findings=[
								{
									"finding": 1,
									"type": "Billed Twice",
									"verdict": "True",
									"true_fact": "Already proven.",
									"bill_or_delivery_type": "Sales Invoice",
									"bill_or_delivery": "SI-G1",
									"proof_doctype": "Communication",
									"proof_name": message("g-msg"),
									"proof_quote": "already checked and proven",
								}
							],
							summary="s",
							draft_reply="r",
						)
					]
				],
				"Challenger": [
					[submit(reviews=[{"finding": 1, "challenger_verdict": "Agree", "reason": "ok"}])]
				],
			},
		)
		finding = dispute.findings[0]
		self.assertEqual((finding.verdict, finding.original_verdict), ("Not proven", "True"))
		self.assertIn("complaint itself", finding.change_reason)
		self.assertEqual(dispute.status, "Waiting for Proof")
		self.assertFalse(dispute.corrections)

	def test_proof_check(self):
		dispute = self.make_dispute("f-msg")

		def checked(**values):
			row = frappe._dict({"verdict": "True", "type": "Price", "original_verdict": None, **values})
			return agents.check_finding(dispute, row), row.verdict

		# A sales manager's message proves a fact, but only with a quote that is really in it.
		self.assertEqual(
			checked(
				proof_doctype="Communication",
				proof_name=message("f-prom"),
				proof_quote="Confirmed: 950 per monitor",
			)[1],
			"True",
		)
		reason, verdict = checked(
			proof_doctype="Communication", proof_name=message("f-prom"), proof_quote="900 for 40 monitors"
		)
		self.assertEqual(verdict, "Not proven")
		self.assertIn("quote is not in", reason)
		self.assertEqual(
			checked(
				bill_or_delivery_type="Sales Invoice",
				bill_or_delivery="SI-A1",
				proof_doctype="Sales Order",
				proof_name="SO-F1",
			)[1],
			"Not proven",
		)
		self.assertEqual(checked()[1], "Not proven")
		self.assertIsNone(checked(verdict="False")[0])

	def test_billed_twice_needs_more_billed_than_delivered(self):
		def problem(invoice):
			row = frappe._dict(
				verdict="True",
				type="Billed Twice",
				bill_or_delivery_type="Sales Invoice",
				bill_or_delivery=invoice,
				proof_doctype="Sales Invoice",
				proof_name=invoice,
			)
			customer = frappe.db.get_value("Sales Invoice", invoice, "customer")
			return agents.check_finding(frappe._dict(customer=customer), row)

		# Two equal bills for two equal deliveries.
		self.assertIn("60.0 were billed", problem("SI-E2"))
		self.assertIn("not a duplicate", problem("SI-B1"))

		duplicate = frappe.copy_doc(frappe.get_doc("Sales Invoice", "SI-B1"))
		duplicate.po_no = "PO-B1"
		duplicate.insert(ignore_permissions=True)
		duplicate.reload()
		duplicate.submit()
		self.assertIsNone(problem(duplicate.name))

		frappe.db.set_value("Sales Invoice", duplicate.name, "po_no", None)
		self.assertIn("no order was found", problem(duplicate.name))

	def test_rejected_verdict_goes_back_to_the_investigator(self):
		dispute = self.make_dispute("e-msg")
		duplicate = {
			"finding": 1,
			"type": "Billed Twice",
			"verdict": "True",
			"true_fact": "The bills are identical.",
			"bill_or_delivery_type": "Sales Invoice",
			"bill_or_delivery": "SI-E2",
			"proof_doctype": "Sales Invoice",
			"proof_name": "SI-E1",
		}
		separate = {**duplicate, "verdict": "False", "true_fact": "They bill two deliveries."}
		unbilled = {
			"finding": 0,
			"type": "Not Billed",
			"verdict": "True",
			"true_fact": "10 chairs were never billed.",
			"bill_or_delivery_type": "Delivery Note",
			"bill_or_delivery": "DN-E3",
			"proof_doctype": "Delivery Note",
			"proof_name": "DN-E3",
		}
		claim = {"type": "Billed Twice", "what_is_claimed": "SI-E1 and SI-E2 are the same"}
		reviews = [{"finding": n, "challenger_verdict": "Agree", "reason": "ok"} for n in (1, 2)]
		fake = self.run_pipeline(
			dispute,
			{
				"Reader": [[submit(claims=[claim])]],
				"Investigator": [
					[
						submit(
							findings=[duplicate, unbilled], summary="s1", draft_reply="We will cancel SI-E2."
						)
					],
					[
						submit(
							findings=[separate, unbilled], summary="s2", draft_reply="Both bills are correct."
						)
					],
				],
				"Challenger": [[submit(reviews=reviews)]],
			},
		)
		self.assertIn("not a duplicate", fake.prompts["Investigator"][1])
		for agent in ("Investigator", "Challenger"):
			self.assertIn("Last 10 chairs received", fake.prompts[agent][0])
		self.assertEqual([f.verdict for f in dispute.findings], ["False", "True"])
		self.assertIn("Both bills are correct", dispute.draft_reply)
		self.assertEqual([(c.original_document, c.qty) for c in dispute.corrections], [("DN-E3", 10)])

	def test_message_named_by_its_document_is_found_by_the_quote(self):
		dispute = self.make_dispute("a-msg")
		script = self.aster_script()
		answer = script["Investigator"][1][0]["arguments"]
		answer["findings"][1].update(proof_name="DN-A1", proof_quote="10 boxes were not on the truck")
		self.run_pipeline(dispute, script)
		finding = dispute.findings[1]
		self.assertEqual((finding.verdict, finding.proof_name), ("True", message("a-pod")))

	def test_request_budget(self):
		dispute = self.make_dispute("a-msg")
		with self.assertRaises(AgentError):
			self.run_pipeline(dispute, {"Reader": [[call("search_customers", text="Aster")]]}, max_requests=3)
		run = frappe.get_last_doc("Dispute Agent Run", filters={"bill_dispute": dispute.name})
		self.assertEqual((run.status, run.requests_used, len(run.steps)), ("Failed", 3, 3))
		self.assertIn("all 3 requests", run.error)

	def test_tool_errors_go_back_to_the_model(self):
		dispute = self.make_dispute("a-msg")
		script = self.aster_script()
		script["Reader"].insert(0, [call("get_document", doctype="User", name="Administrator")])
		self.run_pipeline(dispute, script)
		run = frappe.get_all(
			"Dispute Agent Run", filters={"bill_dispute": dispute.name, "agent": "Reader"}, pluck="name"
		)[0]
		first = frappe.get_doc("Dispute Agent Run", run).steps[0]
		self.assertTrue(first.is_error)
		self.assertIn("doctype must be one of", json.loads(first.result)["error"])
		self.assertEqual(dispute.status, "Sales Approval")

	def test_incomplete_answer_goes_back_to_the_agent(self):
		check = agents._all_answered("findings", [1])
		self.assertIn("no answer for findings [1]", check({"findings": []}))
		price = {"finding": 1, "type": "Price", "verdict": "True"}
		self.assertIn("needs fact_rate", check({"findings": [price]}))
		self.assertIsNone(check({"findings": [{**price, "fact_rate": 100}]}))
		self.assertIsNone(check({"findings": [{**price, "verdict": "False"}]}))
