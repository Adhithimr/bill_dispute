"""A small client for the LLM chosen in Dispute Settings.

Only Gemini is supported for now. It is called over its REST API with `requests`, which Frappe already
ships, so the app needs no extra packages.

The agent loop talks to this module in one neutral shape:

* history: a list of Gemini "contents" entries, kept as the API returned them so that any thought
  signatures go back unchanged on the next request;
* generate() returns (content, calls): the model's content entry to append to the history, and its
  function calls as a list of {"name": ..., "arguments": {...}}.
"""

import time

import frappe
import requests
from frappe import _
from frappe.utils.data import cint, flt

# Used when API URL is empty in Dispute Settings.
DEFAULT_API_URL = "https://generativelanguage.googleapis.com/v1beta"
TIMEOUT = 90
# Seconds to wait before each retry of a busy or timed-out request.
RETRY_WAITS = (2, 8, 20, 30)
# Longest wait honoured when Gemini asks for one (its per-minute limit asks for up to 60 seconds).
MAX_WAIT = 75
RETRY_STATUSES = (429, 500, 502, 503, 504)

# JSON-schema keys Gemini's function declarations do not accept.
_UNSUPPORTED_SCHEMA_KEYS = ("additionalProperties", "$schema")


class LLMError(Exception):
	pass


def settings():
	s = frappe.get_cached_doc("Dispute Settings")
	if s.ai_provider != "Gemini":
		raise LLMError(_("Only Gemini is supported. Choose it in Dispute Settings."))
	key = s.get_password("api_key", raise_exception=False)
	if not key:
		raise LLMError(_("Set the Gemini API key in Dispute Settings."))
	if not s.model:
		raise LLMError(_("Set the model in Dispute Settings."))
	return frappe._dict(
		model=s.model.strip(),
		api_key=key,
		api_url=s.api_url,
		max_requests=cint(s.max_requests) or 12,
	)


def generate(system, history, tools, config=None):
	"""One request. `tools` are schemas from tools.tool_schemas(); the model must call one of them."""
	config = config or settings()
	body = {
		"systemInstruction": {"parts": [{"text": system}]},
		"contents": history,
		"tools": [{"functionDeclarations": [_gemini_declaration(t) for t in tools]}],
		"toolConfig": {"functionCallingConfig": {"mode": "ANY"}},
		"generationConfig": {"temperature": 0},
	}
	data = _post(f"models/{config.model}:generateContent", body, config.api_key, config.api_url)

	candidates = data.get("candidates") or []
	if not candidates or not candidates[0].get("content"):
		reason = (candidates[0].get("finishReason") if candidates else None) or (
			data.get("promptFeedback") or {}
		).get("blockReason")
		raise LLMError(_("Gemini returned no answer ({0}).").format(reason or "empty response"))

	content = candidates[0]["content"]
	content.setdefault("role", "model")
	calls = [
		{"name": p["functionCall"].get("name"), "arguments": p["functionCall"].get("args") or {}}
		for p in content.get("parts", [])
		if "functionCall" in p
	]
	return content, calls


def user_message(text):
	return {"role": "user", "parts": [{"text": text}]}


def tool_results(results):
	"""History entry answering the model's calls. `results` is a list of (name, result_dict)."""
	return {
		"role": "user",
		"parts": [{"functionResponse": {"name": name, "response": result}} for name, result in results],
	}


def list_models():
	"""Models this key can use for generateContent, to help choose one in Dispute Settings."""
	s = frappe.get_cached_doc("Dispute Settings")
	key = s.get_password("api_key", raise_exception=False)
	if not key:
		raise LLMError(_("Set the Gemini API key in Dispute Settings."))
	models, token = [], None
	while True:
		data = _get("models", key, {"pageSize": 100, **({"pageToken": token} if token else {})}, s.api_url)
		models.extend(
			{"model": m["name"].removeprefix("models/"), "name": m.get("displayName")}
			for m in data.get("models", [])
			if "generateContent" in m.get("supportedGenerationMethods", [])
		)
		token = data.get("nextPageToken")
		if not token:
			return models


def _gemini_declaration(schema):
	return {
		"name": schema["name"],
		"description": schema["description"],
		"parameters": _strip_schema(schema["parameters"]),
	}


def _strip_schema(value):
	if isinstance(value, dict):
		return {k: _strip_schema(v) for k, v in value.items() if k not in _UNSUPPORTED_SCHEMA_KEYS}
	if isinstance(value, list):
		return [_strip_schema(v) for v in value]
	return value


def _post(path, body, key, api_url=None):
	return _request("POST", path, key, api_url, json=body)


def _get(path, key, params, api_url=None):
	return _request("GET", path, key, api_url, params=params)


def _asked_wait(response):
	"""Seconds Gemini asks us to wait: RetryInfo in the error, or a Retry-After header. 0 if none."""
	try:
		for detail in response.json().get("error", {}).get("details", []):
			if detail.get("@type", "").endswith("RetryInfo") and detail.get("retryDelay"):
				return flt(str(detail["retryDelay"]).rstrip("s")) + 1
	except ValueError, AttributeError:
		pass
	return flt(response.headers.get("Retry-After")) if hasattr(response, "headers") else 0


def _request(method, path, key, api_url=None, **kwargs):
	"""Call Gemini, retrying when it is busy (429, 5xx) or does not answer in time."""
	url = f"{(api_url or DEFAULT_API_URL).strip().rstrip('/')}/{path}"
	for attempt, wait in enumerate((*RETRY_WAITS, None)):
		try:
			response = requests.request(
				method, url, headers={"x-goog-api-key": key}, timeout=TIMEOUT, **kwargs
			)
		except (requests.Timeout, requests.ConnectionError) as e:
			if wait is None:
				raise LLMError(_("Could not reach Gemini after {0} tries: {1}").format(attempt + 1, e)) from e
		except requests.RequestException as e:
			raise LLMError(_("Could not reach Gemini: {0}").format(e)) from e
		else:
			if response.status_code not in RETRY_STATUSES or wait is None:
				break
			# A rate limit says how long to wait; waiting less only uses up the retries.
			wait = max(wait, min(_asked_wait(response), MAX_WAIT))
		time.sleep(wait)

	if response.status_code != 200:
		try:
			message = response.json().get("error", {}).get("message")
		except ValueError:
			message = None
		raise LLMError(
			_("Gemini error {0}: {1}").format(response.status_code, message or response.text[:300])
		)
	return response.json()
