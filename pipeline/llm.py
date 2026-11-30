"""Provider-neutral JSON generation (PLAN.md 6.6: summaries must not depend on one vendor).

A provider takes a system prompt, a user prompt and a JSON schema, and returns the parsed
object. Providers: Anthropic (Claude) and Gemini, chosen in pipeline/ai.yaml. Schemas are
written once in Gemini's style (OBJECT, STRING, propertyOrdering); `to_json_schema` turns them
into the JSON Schema Claude expects. Keys come from the environment and never appear in
errors or logs.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Protocol

GEMINI_ROOT = "https://generativelanguage.googleapis.com/v1beta/models"
_MAX_ATTEMPTS = 6


class LLMError(Exception):
    pass


class LLMUnavailable(LLMError):
    """The provider refuses every call until a person acts: no credit, spend limit reached,
    key revoked. Callers stop at once instead of trying the next item, and the job reports it
    (found 2026-11-30: Gemini answered 402 for 7 days while every run looked fine)."""


class Provider(Protocol):
    name: str
    model: str

    def generate_json(self, system: str, user: str, schema: dict) -> dict: ...


def _post(url: str, headers: dict, body: dict, timeout: int = 120) -> tuple[int, dict]:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read() or b"{}")
        except ValueError:
            return err.code, {}
    except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
        return 599, {"error": {"message": f"network: {err}"}}


def _retry_delay(reply: dict, attempt: int) -> float:
    """Google puts the wait in error.details[].retryDelay, e.g. "17s"."""
    for detail in (reply.get("error") or {}).get("details") or []:
        delay = detail.get("retryDelay")
        if delay:
            match = re.match(r"([\d.]+)s", delay)
            if match:
                return min(float(match.group(1)) + 1, 120.0)
    return float(min(2 ** (attempt + 2), 60))


class GeminiProvider:
    name = "google"

    def __init__(
        self,
        api_key: str,
        model: str,
        min_interval: float = 0.0,
        post: Callable = _post,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not api_key:
            raise LLMError("GEMINI_API_KEY is not set")
        self._key = api_key
        self.model = model
        self._min_interval = min_interval
        self._post = post
        self._sleep = sleep
        self._clock = clock
        self._last_call = None
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def generate_json(self, system: str, user: str, schema: dict) -> dict:
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": schema,
                "temperature": 0.2,
            },
        }
        url = f"{GEMINI_ROOT}/{self.model}:generateContent"
        headers = {"x-goog-api-key": self._key, "Content-Type": "application/json"}
        for attempt in range(_MAX_ATTEMPTS):
            self._pace()
            status, reply = self._post(url, headers, body)
            self.calls += 1
            if status == 200:
                usage = reply.get("usageMetadata") or {}
                self.input_tokens += int(usage.get("promptTokenCount") or 0)
                # Thinking tokens are billed as output too.
                self.output_tokens += int(usage.get("candidatesTokenCount") or 0) + int(
                    usage.get("thoughtsTokenCount") or 0
                )
                return _parse_candidate(reply)
            if status == 429 or status >= 500:
                self._sleep(_retry_delay(reply, attempt))
                continue
            message = str((reply.get("error") or {}).get("message", ""))[:300]
            if status in (401, 402, 403):
                raise LLMUnavailable(f"Gemini {status}: {message}")
            raise LLMError(f"Gemini {status}: {message}")
        raise LLMError(f"Gemini: still failing after {_MAX_ATTEMPTS} attempts")

    def _pace(self) -> None:
        if self._last_call is not None:
            wait = self._min_interval - (self._clock() - self._last_call)
            if wait > 0:
                self._sleep(wait)
        self._last_call = self._clock()


def _parse_candidate(reply: dict) -> dict:
    candidates = reply.get("candidates") or []
    if not candidates:
        reason = (reply.get("promptFeedback") or {}).get("blockReason", "no candidates")
        raise LLMError(f"Gemini returned nothing ({reason})")
    first = candidates[0]
    parts = (first.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    if not text:
        raise LLMError(f"Gemini returned no text (finishReason {first.get('finishReason')})")
    try:
        return json.loads(text)
    except ValueError as err:
        raise LLMError(f"Gemini returned invalid JSON: {err}") from err


def to_json_schema(schema: dict) -> dict:
    """Gemini-style schema -> JSON Schema for Claude's structured outputs: lower-case types,
    no propertyOrdering, and additionalProperties false on every object."""
    out: dict = {}
    for key, value in schema.items():
        if key == "propertyOrdering":
            continue
        if key == "type":
            out[key] = str(value).lower()
        elif key == "properties":
            out[key] = {name: to_json_schema(sub) for name, sub in value.items()}
        elif key == "items":
            out[key] = to_json_schema(value)
        else:
            out[key] = value
    if out.get("type") == "object":
        out["additionalProperties"] = False
    return out


class AnthropicProvider:
    """Claude through the official SDK, with thinking off: the tasks are short summaries
    checked by code afterwards, and thinking tokens would be billed as output."""

    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        model: str,
        min_interval: float = 0.0,
        client=None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        max_tokens: int = 2048,
    ) -> None:
        if not api_key and client is None:
            raise LLMError("ANTHROPIC_API_KEY is not set")
        if client is None:
            import anthropic

            # The SDK retries 429, 5xx and network errors itself.
            client = anthropic.Anthropic(api_key=api_key, max_retries=4, timeout=120.0)
        self._client = client
        self.model = model
        self._max_tokens = max_tokens
        self._min_interval = min_interval
        self._sleep = sleep
        self._clock = clock
        self._last_call = None
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def generate_json(self, system: str, user: str, schema: dict) -> dict:
        import anthropic

        self._pace()
        self.calls += 1
        try:
            response = self._client.messages.create(
                model=self.model,
                max_tokens=self._max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                thinking={"type": "disabled"},
                output_config={
                    "effort": "low",
                    "format": {"type": "json_schema", "schema": to_json_schema(schema)},
                },
            )
        except (
            anthropic.AuthenticationError,
            anthropic.PermissionDeniedError,
            anthropic.PaymentRequiredError,
            anthropic.EnforcedSpendLimitReachedError,
            anthropic.ContractSpendLimitReachedError,
            anthropic.OrganizationOnHoldError,
        ) as err:
            raise LLMUnavailable(f"Claude {err.status_code}: {_api_message(err)}") from None
        except anthropic.BadRequestError as err:
            message = _api_message(err)
            if "credit balance" in message.lower():  # how the API reports an empty balance
                raise LLMUnavailable(f"Claude 400: {message}") from None
            raise LLMError(f"Claude 400: {message}") from None
        except anthropic.APIStatusError as err:
            raise LLMError(f"Claude {err.status_code}: {_api_message(err)}") from None
        except anthropic.APIConnectionError as err:
            raise LLMError(f"Claude: network: {type(err).__name__}") from None

        usage = response.usage
        self.input_tokens += int(usage.input_tokens or 0)
        self.output_tokens += int(usage.output_tokens or 0)
        if response.stop_reason == "refusal":
            raise LLMError("Claude declined the request")
        if response.stop_reason == "max_tokens":
            raise LLMError("Claude answer cut off at max_tokens")
        text = next((b.text for b in response.content if b.type == "text"), "")
        if not text:
            raise LLMError(f"Claude returned no text (stop_reason {response.stop_reason})")
        try:
            return json.loads(text)
        except ValueError as err:
            raise LLMError(f"Claude returned invalid JSON: {err}") from None

    def _pace(self) -> None:
        if self._last_call is not None:
            wait = self._min_interval - (self._clock() - self._last_call)
            if wait > 0:
                self._sleep(wait)
        self._last_call = self._clock()


def _api_message(err) -> str:
    """The API's own error message, never the request (which holds no key, but stay short)."""
    body = getattr(err, "body", None)
    if isinstance(body, dict):
        inner = body.get("error") if isinstance(body.get("error"), dict) else body
        message = inner.get("message")
        if message:
            return str(message)[:300]
    return str(getattr(err, "message", "") or type(err).__name__)[:300]


def make_provider(config: dict, env: dict) -> Provider:
    min_interval = float(config.get("min_seconds_between_calls", 0))
    if config["provider"] == "anthropic":
        return AnthropicProvider(
            env.get("ANTHROPIC_API_KEY", ""), config["model"], min_interval=min_interval
        )
    if config["provider"] == "gemini":
        key = env.get("GEMINI_API_KEY", "")
        return GeminiProvider(key, config["model"], min_interval=min_interval)
    raise LLMError(f"unknown provider {config['provider']!r}")
