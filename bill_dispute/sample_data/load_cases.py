"""Loads the sample customers, orders, deliveries, invoices, payments and messages.

Copy this file and the JSON files into your app, then run for example:
bench --site SITE execute your_app.load_cases.load --kwargs '{"path": "/full/path/cases.json", "company": "Your Company"}'

Use a new site with ERPNext 16 set up: one company in INR and a fiscal year that covers May to July 2026.
Running it twice creates nothing new.

The invoices were typed by hand, so they are not linked to an order. They share only the customer's PO number.
"""

import json

import frappe

GST_RATE = 18


def load(path, company):
	with open(path) as f:
		data = json.load(f)

	gst = _gst_account(company)
	group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
	territory = frappe.db.get_value("Territory", {"is_group": 0}, "name")
	uom = "Nos"
	item_group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")

	for customer in data["customers"]:
		_insert(
			{
				"doctype": "Customer",
				"customer_name": customer,
				"customer_group": group,
				"territory": territory,
			},
			customer,
		)
	for item in data["items"]:
		_insert(
			{
				"doctype": "Item",
				"item_code": item,
				"item_name": item,
				"item_group": item_group,
				"stock_uom": uom,
				"is_stock_item": 0,
			},
			item,
		)

	common = {"company": company, "currency": "INR", "conversion_rate": 1, "ignore_pricing_rule": 1}
	tax = [{"charge_type": "On Net Total", "account_head": gst, "description": "GST", "rate": GST_RATE}]

	for row in data["orders"]:
		_insert(
			{
				**common,
				"doctype": "Sales Order",
				"customer": row["customer"],
				"transaction_date": row["date"],
				"delivery_date": row["date"],
				"po_no": row["name"].replace("SO", "PO"),
				"po_date": row["date"],
				"taxes": tax,
				"items": [
					{
						"item_code": row["item"],
						"qty": row["qty"],
						"rate": row["rate"],
						"delivery_date": row["date"],
					}
				],
			},
			row["name"],
			submit=True,
		)

	orders, lines = _orders(data["orders"])
	for row in data["deliveries"]:
		order, line = orders[row["order"]], lines[row["order"]]
		_insert(
			{
				**common,
				"doctype": "Delivery Note",
				"customer": order.customer,
				"posting_date": row["date"],
				"set_posting_time": 1,
				"taxes": tax,
				"items": [
					{
						"item_code": line.item_code,
						"qty": row["qty"],
						"rate": line.rate,
						"against_sales_order": order.name,
						"so_detail": line.name,
					}
				],
			},
			row["name"],
			submit=True,
		)

	for row in data["invoices"]:
		order, line = orders[row["order"]], lines[row["order"]]
		_insert(
			{
				**common,
				"doctype": "Sales Invoice",
				"customer": order.customer,
				"posting_date": row["date"],
				"due_date": row["due"],
				"set_posting_time": 1,
				"po_no": order.po_no,
				"taxes": tax,
				"items": [{"item_code": line.item_code, "qty": row["qty"], "rate": row["rate"]}],
			},
			row["name"],
			submit=True,
		)

	for row in data["payments"]:
		_payment(row, company)

	for row in data["messages"]:
		_message(row)

	frappe.db.commit()
	print("Loaded", path)


def _orders(rows):
	"""The loaded orders and their only line, each by order name."""
	names = [row["name"] for row in rows]
	orders = frappe.get_all(
		"Sales Order", filters={"name": ["in", names]}, fields=["name", "customer", "po_no"]
	)
	lines = frappe.get_all(
		"Sales Order Item",
		filters={"parent": ["in", names], "parenttype": "Sales Order"},
		fields=["name", "parent", "item_code", "rate"],
	)
	return {o.name: o for o in orders}, {line.parent: line for line in lines}


def _insert(values, name, submit=False):
	if frappe.db.exists(values["doctype"], name):
		return
	doc = frappe.get_doc(values)
	doc.insert(set_name=name)
	if submit:
		doc.submit()


def _payment(row, company):
	if frappe.db.exists("Payment Entry", row["name"]):
		return
	bank = _bank_account(company)
	receivable = frappe.get_cached_value("Company", company, "default_receivable_account")
	doc = frappe.get_doc(
		{
			"doctype": "Payment Entry",
			"payment_type": "Receive",
			"company": company,
			"posting_date": row["date"],
			"party_type": "Customer",
			"party": row["customer"],
			"paid_from": receivable,
			"paid_to": bank,
			"paid_from_account_currency": "INR",
			"paid_to_account_currency": "INR",
			"paid_amount": row["amount"],
			"received_amount": row["amount"],
			"source_exchange_rate": 1,
			"target_exchange_rate": 1,
			"reference_no": row["bank_text"],
			"reference_date": row["date"],
			"references": [
				{
					"reference_doctype": "Sales Invoice",
					"reference_name": row["invoice"],
					"allocated_amount": row["amount"],
				}
			],
		}
	)
	doc.insert(set_name=row["name"])
	doc.submit()


def _message(row):
	if frappe.db.exists("Communication", {"message_id": row["id"]}):
		return
	frappe.get_doc(
		{
			"doctype": "Communication",
			"communication_type": "Communication",
			"communication_medium": "Email",
			"message_id": row["id"],
			"subject": row["subject"],
			"content": row["text"],
			"sender_full_name": row["from"],
			"sent_or_received": row["direction"],
			"communication_date": row["date"] + " 10:00:00",
			"reference_doctype": row["linked_to"][0],
			"reference_name": row["linked_to"][1],
		}
	).insert(ignore_permissions=True)


def _gst_account(company):
	existing = frappe.db.get_value(
		"Account", {"company": company, "account_name": "Output GST", "is_group": 0}
	)
	if existing:
		return existing
	parent = frappe.db.get_value(
		"Account", {"company": company, "account_name": "Duties and Taxes", "is_group": 1}
	)
	return (
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "Output GST",
				"parent_account": parent,
				"company": company,
				"account_type": "Tax",
			}
		)
		.insert()
		.name
	)


def _bank_account(company):
	existing = frappe.db.get_value(
		"Account", {"company": company, "account_name": "Main Bank", "is_group": 0}
	)
	if existing:
		return existing
	parent = frappe.db.get_value("Account", {"company": company, "account_type": "Bank", "is_group": 1})
	return (
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "Main Bank",
				"parent_account": parent,
				"company": company,
				"account_type": "Bank",
			}
		)
		.insert()
		.name
	)
