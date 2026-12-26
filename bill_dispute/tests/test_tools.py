import json

import frappe
from frappe.tests import IntegrationTestCase

from bill_dispute.tools import TOOLS, run_tool, tool_schemas


class TestTools(IntegrationTestCase):
	"""Uses the documents from sample_data/cases.json; skipped on a site without them."""

	def setUp(self):
		if not frappe.db.exists("Sales Invoice", "SI-A1"):
			self.skipTest("sample cases are not loaded")

	def call(self, tool, **arguments):
		result, is_error = run_tool(tool, arguments)
		self.assertFalse(is_error, result)
		return json.loads(result)

	def test_every_tool_has_a_schema(self):
		self.assertEqual({s["name"] for s in tool_schemas()}, set(TOOLS))
		self.assertTrue(all(s["description"] for s in tool_schemas()))

	def test_similar_customer_names(self):
		names = {c["name"] for c in self.call("search_customers", text="Cedar")}
		self.assertTrue({"Cedar Hotels", "Cedar Homes"} <= names)

	def test_invoice_shows_lines_tax_and_payments(self):
		doc = self.call("get_document", doctype="Sales Invoice", name="SI-A1")
		self.assertEqual(
			[(i["item_code"], i["qty"], i["rate"]) for i in doc["items"]], [("Storage Box", 100, 110)]
		)
		self.assertEqual(doc["tax_rate_percent"], 18)
		self.assertEqual([p["name"] for p in doc["payments"]], ["PAY-A1"])

	def test_order_shows_all_deliveries(self):
		doc = self.call("get_document", doctype="Sales Order", name="SO-E1")
		self.assertEqual([d["name"] for d in doc["deliveries"]], ["DN-E1", "DN-E2", "DN-E3"])

	def test_invoice_found_by_po_number(self):
		po = frappe.db.get_value("Sales Order", "SO-E1", "po_no")
		found = self.call("find_documents_by_po", po_no=po)
		self.assertEqual([d["name"] for d in found["Sales Invoice"]], ["SI-E1", "SI-E2"])

	def test_customer_messages_include_document_notes(self):
		messages = self.call("get_customer_messages", customer="Aster Stores")
		senders = [m["from"] for m in messages]
		self.assertIn("Delivery driver", senders)
		self.assertIn("Aster Stores", senders)

	def test_payment_found_by_bank_text(self):
		rows = self.call("search_payments", text="CEDAR HOTELS")
		self.assertEqual([(r["name"], r["party"]) for r in rows], [("PAY-C1", "Cedar Homes")])

	def test_bad_calls_return_errors(self):
		for name, arguments in [
			("drop_table", {}),
			("get_document", {"doctype": "User", "name": "Administrator"}),
			("get_document", {"doctype": "Sales Invoice"}),
			("get_document", {"doctype": "Sales Invoice", "name": "SI-A1", "fields": "*"}),
			("list_customer_documents", {"customer": "Nobody Ltd"}),
		]:
			result, is_error = run_tool(name, arguments)
			self.assertTrue(is_error, name)
			self.assertIn("error", json.loads(result))
		self.assertTrue(run_tool("search_customers", "{not json")[1])
