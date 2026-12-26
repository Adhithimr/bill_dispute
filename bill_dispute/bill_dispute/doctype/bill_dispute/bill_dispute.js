// Copyright (c) 2026, Adhithi M R and contributors
// For license information, please see license.txt

const INVESTIGATE_STATUSES = [
	"New",
	"Failed",
	"Waiting for Proof",
	"Sales Approval",
	"No Correction",
	"Corrected",
];

frappe.ui.form.on("Bill Dispute", {
	setup(frm) {
		frm.set_query("complaint", () => ({
			query: "bill_dispute.bill_dispute.doctype.bill_dispute.bill_dispute.complaint_query",
			filters: { customer: frm.doc.customer },
		}));
	},

	refresh(frm) {
		if (frm.is_new()) return;

		const awaiting_approval = ["Sales Approval", "Accounts Approval"].includes(frm.doc.status);

		if (INVESTIGATE_STATUSES.includes(frm.doc.status)) {
			const label = frm.doc.findings?.length ? __("Investigate Again") : __("Investigate");
			const button = frm.add_custom_button(label, () => start_investigation(frm));
			if (!awaiting_approval) button.addClass("btn-primary");
		}

		if (frm.doc.status === "Sales Approval" && frappe.user.has_role("Sales Manager")) {
			frm.add_custom_button(__("Approve (Sales)"), () =>
				frappe.confirm(__("Approve these corrections and pass them to accounts?"), () =>
					call_and_reload(frm, "approve_sales")
				)
			).addClass("btn-primary");
		}

		if (
			frm.doc.status === "Accounts Approval" &&
			frappe.user.has_role("Accounts Manager") &&
			frappe.session.user !== frm.doc.sales_approver
		) {
			frm.add_custom_button(__("Approve and Post"), () => approve_and_post(frm)).addClass(
				"btn-primary"
			);
		}

		if (
			awaiting_approval &&
			(frappe.user.has_role("Sales Manager") || frappe.user.has_role("Accounts Manager"))
		) {
			frm.add_custom_button(__("Send Back for Proof"), () => send_back(frm));
		}

		if (
			frm.doc.findings?.length &&
			!["Investigating", "Accounts Approval", "Corrected"].includes(frm.doc.status)
		) {
			frm.add_custom_button(__("Recalculate Corrections"), () =>
				call_and_reload(frm, "calculate_corrections")
			);
		}

		frm.add_custom_button(
			__("Agent Runs"),
			() => frappe.set_route("List", "Dispute Agent Run", { bill_dispute: frm.doc.name }),
			__("View")
		);

		if (frm.doc.status === "Investigating") {
			frm.dashboard.set_headline(
				__("The agents are investigating. This page refreshes when they finish.")
			);
			poll_until_done(frm);
		} else if (frm.doc.status === "Failed" && frm.doc.error_message) {
			frm.dashboard.set_headline(frm.doc.error_message, "red");
		}
	},
});

async function call_and_reload(frm, method, args) {
	await frm.call(method, args);
	frm.reload_doc();
}

function start_investigation(frm) {
	if (frm.is_dirty()) {
		frappe.msgprint(__("Save the dispute first."));
		return;
	}
	const go = async () => {
		await frm.call("start_investigation");
		frappe.show_alert({ message: __("Investigation started"), indicator: "blue" });
		frm.reload_doc();
	};
	if (frm.doc.findings?.length) {
		frappe.confirm(
			__("This replaces the current findings and proposed corrections. Continue?"),
			go
		);
	} else {
		go();
	}
}

function poll_until_done(frm) {
	if (frm._bd_polling) return;
	frm._bd_polling = setInterval(async () => {
		if (frm.doc.status !== "Investigating" || frm.doc.doctype !== "Bill Dispute") {
			clearInterval(frm._bd_polling);
			frm._bd_polling = null;
			return;
		}
		const { message } = await frappe.db.get_value("Bill Dispute", frm.doc.name, "status");
		if (message?.status && message.status !== "Investigating") {
			clearInterval(frm._bd_polling);
			frm._bd_polling = null;
			frm.reload_doc();
		}
	}, 5000);
}

function approve_and_post(frm) {
	const total = (frm.doc.corrections || [])
		.filter((c) => c.status === "Proposed")
		.reduce((sum, c) => sum + (c.total || 0), 0);
	frappe.confirm(
		__(
			"Approve and post {0} corrections ({1} in total)? This creates and submits the documents.",
			[
				(frm.doc.corrections || []).filter((c) => c.status === "Proposed").length,
				format_currency(total),
			]
		),
		async () => {
			const { message } = await frm.call("approve_accounts");
			if (!message?.length) return frm.reload_doc();
			const links = (message || []).map((d) =>
				frappe.utils.get_form_link(d.doctype, d.name, true)
			);
			frappe.msgprint({
				title: __("Corrections posted"),
				message: links.join("<br>"),
				indicator: "green",
			});
			frm.reload_doc();
		}
	);
}

function send_back(frm) {
	frappe.prompt(
		{
			fieldname: "reason",
			fieldtype: "Small Text",
			label: __("What proof is missing?"),
			reqd: 1,
		},
		({ reason }) => call_and_reload(frm, "send_back", { reason }),
		__("Send Back for Proof"),
		__("Send Back")
	);
}
