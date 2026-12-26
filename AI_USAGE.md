# AI usage

## Tools and what they were used for
- **Claude Code (Anthropic)** wrote most of the code in this app: the agent loop, the tools, the calculation, the posting, the report, the tests and the documentation. It also drove the browser for the screen recording.
- **Gemini** (`gemini-flash-lite-latest`) is the model the app itself calls. It was not used to write code.

## Something the AI got wrong
The Investigator and the Challenger both agreed that Elm Events' bills SI-E1 and SI-E2 were the same bill sent twice. They compared date, quantity and amount, but did not notice that there were two separate deliveries of 30 chairs (DN-E1 and DN-E2). The app proposed a credit of 10,620 that was not owed.

It was found by running the dispute with the real model and comparing the answer with the documents. The automated tests had all passed, because they use scripted AI replies.

The fix is in code, not only in the prompt: `check_finding()` refuses "Billed Twice" unless more was billed on the order than was delivered. A second live run then showed the same unbilled delivery recorded twice, which would have billed it twice; that is now refused as well.

Another live run missed the driver's note about 10 missing boxes, so both agents now receive every message about the customer at the start.

## How the code was checked
- `bill_dispute.evaluate.run`, which compares live results with answers worked out beforehand. The results are in the README.
- Trying the forms in a browser as a sales manager and as an accounts manager.
- `ruff` for linting and formatting.
