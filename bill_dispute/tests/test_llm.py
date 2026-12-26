from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests import UnitTestCase

from bill_dispute import llm


def response(status, body):
	r = MagicMock(status_code=status)
	r.json.return_value = body
	r.text = str(body)
	return r


OK = response(
	200,
	{
		"candidates": [
			{
				"content": {
					"role": "model",
					"parts": [{"functionCall": {"name": "t", "args": {"a": 1}}, "thoughtSignature": "sig"}],
				}
			}
		]
	},
)
BUSY = response(503, {"error": {"message": "high demand"}})
BUSY.headers = {}
CONFIG = frappe._dict(model="m", api_key="k", max_requests=3)
TOOL = {
	"name": "t",
	"description": "d",
	"parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}


@patch("bill_dispute.llm.time.sleep")
class TestGeminiClient(UnitTestCase):
	def test_reads_calls_and_keeps_the_content_as_returned(self, _sleep):
		with patch("bill_dispute.llm.requests.request", return_value=OK) as request:
			content, calls = llm.generate("sys", [llm.user_message("hi")], [TOOL], CONFIG)
		self.assertEqual(calls, [{"name": "t", "arguments": {"a": 1}}])
		self.assertEqual(content["parts"][0]["thoughtSignature"], "sig")
		sent = request.call_args.kwargs["json"]
		self.assertNotIn("additionalProperties", sent["tools"][0]["functionDeclarations"][0]["parameters"])
		self.assertEqual(request.call_args.kwargs["headers"], {"x-goog-api-key": "k"})

	def test_retries_when_busy(self, sleep):
		with patch("bill_dispute.llm.requests.request", side_effect=[BUSY, requests.Timeout("slow"), OK]):
			_, calls = llm.generate("sys", [], [TOOL], CONFIG)
		self.assertEqual(len(calls), 1)
		self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 8])

	def test_waits_as_long_as_the_rate_limit_asks(self, sleep):
		limited = response(
			429,
			{
				"error": {
					"message": "quota",
					"details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "59s"}],
				}
			},
		)
		limited.headers = {}
		with patch("bill_dispute.llm.requests.request", side_effect=[limited, OK]):
			llm.generate("sys", [], [TOOL], CONFIG)
		self.assertEqual([c.args[0] for c in sleep.call_args_list], [60])

	def test_gives_up_after_the_last_retry(self, _sleep):
		with patch("bill_dispute.llm.requests.request", return_value=BUSY) as request:
			with self.assertRaisesRegex(llm.LLMError, "503: high demand"):
				llm.generate("sys", [], [TOOL], CONFIG)
		self.assertEqual(request.call_count, 5)

	def test_uses_the_url_from_settings(self, _sleep):
		config = frappe._dict(CONFIG, api_url="https://proxy.example.com/v1/")
		with patch("bill_dispute.llm.requests.request", return_value=OK) as request:
			llm.generate("sys", [], [TOOL], config)
			self.assertEqual(
				request.call_args.args[1], "https://proxy.example.com/v1/models/m:generateContent"
			)
			llm.generate("sys", [], [TOOL], CONFIG)
			self.assertEqual(request.call_args.args[1], f"{llm.DEFAULT_API_URL}/models/m:generateContent")

	def test_does_not_retry_a_bad_request(self, _sleep):
		bad = response(400, {"error": {"message": "bad schema"}})
		with patch("bill_dispute.llm.requests.request", return_value=bad) as request:
			with self.assertRaisesRegex(llm.LLMError, "bad schema"):
				llm.generate("sys", [], [TOOL], CONFIG)
		self.assertEqual(request.call_count, 1)
