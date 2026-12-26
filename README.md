# Bill Dispute

A Frappe app for ERPNext that investigates customer complaints about bills. AI agents find out what happened, Python code calculates the correct bill, and two people approve before anything is posted.

## Versions
- Frappe 16.68.0
- ERPNext 16.64.0
- Python 3.14, Node 24

## Install
```bash
bench get-app https://github.com/Adhithimr/bill_dispute.git --branch main
bench --site SITE install-app bill_dispute
bench --site SITE migrate
```

Load the sample data on a site with ERPNext set up (a company in INR, and a fiscal year that covers May to July 2026):
```bash
bench --site SITE execute bill_dispute.sample_data.load_cases.load \
  --kwargs "{'path': '/full/path/to/bill_dispute/sample_data/cases.json', 'company': 'Your Company'}"
```

In **Dispute Settings**, set AI Provider to Gemini, then enter a model and an API key. Only Gemini is supported. A background worker must be running (`bench start`).

## Commands
```bash
# Automated tests. They use fake AI replies and need the sample data.
bench --site SITE run-tests --app bill_dispute

# Run all seven disputes with the real model and compare with the expected findings
bench --site SITE execute bill_dispute.evaluate.run

# New proof: load it after the disputes are corrected, then click Investigate Again
bench --site SITE execute bill_dispute.sample_data.load_cases.load \
  --kwargs "{'path': '/full/path/to/bill_dispute/sample_data/new-proof.json', 'company': 'Your Company'}"
```

Run the evaluation and the tests on freshly loaded sample data. Posted corrections change the expected amounts.

## How it works
| File | Role |
|---|---|
| `llm.py` | Gemini REST client, with waits and retries for busy replies |
| `tools.py` | Read-only tools for the agents |
| `agents.py` | The Reader, Investigator and Challenger, the loop that runs them, and the proof checks |
| `corrections.py` | Calculates the correct bill and the difference, without AI |
| `posting.py` | Posts credit notes, debit notes, invoices and moved payments |
| `permissions.py` | Who may read the agents' logs |
| `evaluate.py` | Compares live results with the expected findings |

## Results with the real model
Model: `gemini-flash-lite-latest`, on 26 December 2026, run with `bill_dispute.evaluate.run`. "Pass" means that the findings and facts match the expected answer.

| Customer | First run | Requests | Second run | Requests |
|---|---|---|---|---|
| Aster Stores | **Fail** | 17 | Pass | 14 |
| Birch Traders | Pass | 9 | not repeated | |
| Cedar Hotels | **Fail** | 3 | Pass | 14 |
| Dune Cafe | Pass | 12 | not repeated | |
| Elm Events | Pass | 24 | not repeated | |
| Fern Clinic | Pass | 13 | not repeated | |
| Grove School | Pass | 13 | not repeated | |

The first run passed 5 of 7. Only the two failures were run again:

- **Aster:** the AI added a Payment finding that was not a complaint, and gave a Price finding without its rate. The second run passed with no code change, so the model's answers vary between runs. After that, I added a check that refuses a proven finding without its rate, quantity, discount or customer. The seven cases have not been run again since that check was added.
- **Cedar:** a database deadlock stopped the run, because the tests were running on the same site at the same time. It was not a wrong answer from the model.

## Design decisions
- **The correction is always a difference.** The code works out what the bill should be and subtracts what is billed now, including earlier credit and debit notes. Calculating again after posting gives 0, and new proof posts only what is missing.
- **Price corrections have no item code on the credit note.** ERPNext would otherwise count their quantity as returned goods, and refuse a later credit for goods that really came back.
- **The agents give all findings in one answer.** Instead of the separate `record_finding` and `finish` tools in the brief, one `submit_answer` call holds every finding. It is refused while a claim has no finding. The reading tools also differ in name: for example, `get_document` and `list_customer_documents` cover orders, deliveries and bills.
- **Proof is checked in code.** The document must exist and belong to the customer, a quote must really be in the message, and a customer's own message is never proof. A finding that fails becomes Not proven and goes back to the Investigator once, with the reason.
- **"Billed Twice" is also checked in code.** It is refused unless more was billed on the order than was delivered.
- **Both agents receive every message about the customer** at the start, so evidence cannot be missed.
- **If the Challenger still disagrees after the second try,** the finding becomes Not proven.
- **The draft reply only says "proposed".** After posting, the app adds the real document numbers. It is never sent.
- **Investigate Again looks at all findings again,** not only the open ones. The posted corrections stay, so only the difference can be posted.
- **A document posted for the customer after the calculation** stops the approval. The correction is calculated again and starts from sales approval.
- **Logs of `search_payments`** are hidden from users who may not see every customer in the result.

## Unfinished or limited
- Only Gemini is implemented. Groq appears in the settings, but gives a clear error.
- AI answers change from run to run, so a person should check the findings before approving.
- An invoice that bills the same item at two different rates must be corrected by hand.
- The tests depend on the sample data, and are skipped or fail without it.
- There is no CI.
