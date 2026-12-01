"""The provider adapters (INPROOM-235): each turns a normalized Request into one HTTP call, and the reply
into a Completion or a ModelError. Raw HTTP, by decision (INPROOM-37): each adapter pins the
API version it speaks.
"""

import json
from dataclasses import replace
from typing import Any, Self

import httpx

from app.models.contract import (
    Completion,
    FinishReason,
    ModelContextTooLarge,
    ModelCredentialInvalid,
    ModelError,
    ModelOverloaded,
    ModelRateLimited,
    ModelRef,
    ModelRequestRejected,
    ModelUnavailable,
    Request,
    Usage,
)
from app.models.transport import Reply, Transport

# Keywords providers' schema subsets reject. The gateway validates the output against the full type.
_UNSUPPORTED = frozenset(
    "minLength maxLength pattern minimum maximum exclusiveMinimum exclusiveMaximum multipleOf minItems "
    "maxItems uniqueItems minProperties maxProperties default title examples".split()
)


def portable_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """The subset every provider accepts: no length or number limits, every object closed, every property
    required. Property names are data, not keywords: a property called `title` stays."""

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(x) for x in node]
        if not isinstance(node, dict):
            return node
        out = {}
        for key, value in node.items():
            if key in ("properties", "$defs"):
                out[key] = {name: walk(sub) for name, sub in value.items()}
            elif key in ("enum", "const"):
                out[key] = value
            elif key not in _UNSUPPORTED:
                out[key] = walk(value)
        if "properties" in out:
            out["additionalProperties"], out["required"] = False, list(out["properties"])
        return out

    return walk(schema)


def _count(value: Any) -> int | None:
    """A count nobody could store or believe is unknown, like one that was not reported."""
    return value if type(value) is int and 0 <= value < 2**31 else None


def _text(value: Any) -> str | None:
    return value[:200] if isinstance(value, str) and value and value.isprintable() else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _retry_after(reply: Reply) -> int:
    raw = reply.headers.get("retry-after", "")
    if not (raw.isascii() and raw.isdecimal()):
        return 30
    return min(int(raw[:9]), 3600) or 30


def _malformed() -> ModelError:
    return ModelUnavailable("The model returned a response that cannot be read")


def _failed(reply: Reply, spend_capped: bool, too_long: bool) -> ModelError:
    s = reply.status
    if s in (401, 403):
        return ModelCredentialInvalid("The model provider rejected this deployment's credential")
    if s == 402 or spend_capped:
        return ModelRequestRejected("The model provider's spending limit has been reached")
    if s == 429:
        return ModelRateLimited("The model provider is limiting requests", _retry_after(reply))
    if s in (503, 529):
        return ModelOverloaded("The model is overloaded", _retry_after(reply))
    if s >= 500 or s == 408:
        return ModelUnavailable(f"The model provider failed (HTTP {s})", _retry_after(reply))
    if s == 413 or too_long:
        return ModelContextTooLarge("The request does not fit in the model")
    return ModelRequestRejected(f"The model provider rejected the request (HTTP {s})")


REDACTED = "[REDACTED:MODEL_KEY]"
ANTHROPIC_VERSION = "2026-10-21"


def auth_headers(adapter: str, key: str | None) -> dict[str, str]:
    if adapter == "anthropic":
        return {"anthropic-version": ANTHROPIC_VERSION} | ({"x-api-key": key} if key else {})
    return {"Authorization": f"Bearer {key}"} if key else {}


class _Http:
    adapter: str

    def __init__(
        self, ref: ModelRef, base_url: str, key: str | None, transport: httpx.BaseTransport | None = None
    ):
        self.ref, self.base_url, self._key, self._transport = ref, base_url, key, transport
        self._http = Transport(base_url, auth_headers(self.adapter, key), transport)

    @property
    def keyed(self) -> bool:
        return bool(self._key)

    def with_key(self, key: str) -> Self:
        """The same model with another key, for one attempt (the credential broker, INPROOM-241)."""
        return type(self)(self.ref, self.base_url, key, self._transport)

    def redact(self, request: Request) -> tuple[Request, int]:
        """The request without this adapter's own key, and how often it was found. The content is JSON inside
        a message, so the key may appear escaped."""
        found, messages = 0, []
        for m in request.messages:
            found += sum(m.text.count(form) for form in self._forms())
            messages.append(replace(m, text=self._without_key(m.text)))
        return replace(request, messages=tuple(messages)), found

    def _forms(self) -> set[str]:
        return {self._key, json.dumps(self._key)[1:-1]} if self._key else set()

    def _without_key(self, value: Any) -> Any:
        if isinstance(value, str):
            for form in self._forms():
                value = value.replace(form, REDACTED)
            return value
        if isinstance(value, list):
            return [self._without_key(v) for v in value]
        if isinstance(value, dict):
            return {k: self._without_key(v) for k, v in value.items()}
        return value

    def _post(self, path: str, body: dict[str, Any], timeout: float) -> Reply:
        """The provider knows the key, and so does any proxy in front of it. If a reply repeats it, it is
        removed here, before anything is parsed, cut, returned or kept (INPROOM-242)."""
        reply = self._http.post(path, body, timeout)
        if not self._key:
            return reply
        headers = httpx.Headers([(k, self._without_key(v)) for k, v in reply.headers.multi_items()])
        return Reply(reply.status, headers, self._without_key(reply.body))


class OpenAICompatible(_Http):
    """Chat completions: OpenAI, vLLM, Ollama and others."""

    adapter = "openai-compatible"

    def complete(self, request: Request, timeout: float) -> Completion:
        body: dict[str, Any] = {
            "model": self.ref.model,
            "messages": [{"role": m.role, "content": m.text} for m in request.messages],
            # Local servers know max_tokens; OpenAI's reasoning models only accept the newer name.
            "max_tokens"
            if self.ref.location == "local"
            else "max_completion_tokens": request.max_output_tokens,
            "stream": False,
        }
        if request.output and self.ref.capabilities.structured_output == "schema":
            schema = {
                "name": request.output.name,
                "strict": True,
                "schema": portable_schema(request.output.schema),
            }
            body["response_format"] = {"type": "json_schema", "json_schema": schema}
        elif request.output and self.ref.capabilities.structured_output == "json":
            body["response_format"] = {"type": "json_object"}
        reply = self._post("/chat/completions", body, timeout)
        data = _dict(reply.body)
        if reply.status != 200:
            code = _dict(data.get("error")).get("code")
            raise _failed(reply, code == "insufficient_quota", code == "context_length_exceeded")
        choices = data.get("choices")
        choice = _dict(choices[0]) if isinstance(choices, list) and len(choices) == 1 else {}
        message = _dict(choice.get("message"))
        text, refusal = message.get("content"), message.get("refusal")
        reason = choice.get("finish_reason")
        finish: FinishReason
        if refusal or reason == "content_filter":
            finish = "refusal"
        elif reason == "length":
            finish = "length"
        elif reason == "stop" and isinstance(text, str):
            finish = "stop"
        else:
            raise _malformed()
        usage = _dict(data.get("usage"))
        return Completion(
            text if finish == "stop" else "",
            finish,
            _text(data.get("model")),
            _text(reply.headers.get("x-request-id")) or _text(data.get("id")),
            Usage(
                _count(usage.get("prompt_tokens")),
                _count(_dict(usage.get("prompt_tokens_details")).get("cached_tokens")),
                _count(usage.get("completion_tokens")),
                _count(_dict(usage.get("completion_tokens_details")).get("reasoning_tokens")),
            ),
        )


class Anthropic(_Http):
    """The Messages API. Provider-side refusal fallbacks are not requested: a refusal is final here."""

    VERSION = ANTHROPIC_VERSION

    adapter = "anthropic"

    def complete(self, request: Request, timeout: float) -> Completion:
        system = "\n\n".join(m.text for m in request.messages if m.role == "system")
        body: dict[str, Any] = {
            "model": self.ref.model,
            "max_tokens": request.max_output_tokens,
            "messages": [{"role": m.role, "content": m.text} for m in request.messages if m.role != "system"],
        }
        if system:
            body["system"] = system
        if request.output and self.ref.capabilities.structured_output == "schema":
            schema = portable_schema(request.output.schema)
            body["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
        reply = self._post("/messages", body, timeout)
        data = _dict(reply.body)
        if reply.status != 200:
            error = _dict(data.get("error"))
            capped = _dict(error.get("details")).get("error_code") == "enforced_spend_limit_reached"
            raise _failed(reply, capped, error.get("type") == "request_too_large")
        reason = data.get("stop_reason")
        if reason == "model_context_window_exceeded":
            reason = "max_tokens"
        finish: FinishReason | None = {"end_turn": "stop", "max_tokens": "length", "refusal": "refusal"}.get(
            reason if isinstance(reason, str) else ""
        )
        content = data.get("content")
        if finish is None or not isinstance(content, list):
            raise _malformed()
        # Thinking blocks are not the answer; anything else than text was not asked for.
        texts = [b.get("text") for b in map(_dict, content) if b.get("type") == "text"]
        if not all(isinstance(t, str) for t in texts):
            raise _malformed()
        usage = _dict(data.get("usage"))
        fresh = _count(usage.get("input_tokens"))  # excludes what was read from or written to the cache
        read, written = (
            _count(usage.get("cache_read_input_tokens")),
            _count(usage.get("cache_creation_input_tokens")),
        )
        return Completion(
            "".join(texts) if finish == "stop" else "",
            finish,
            _text(data.get("model")),
            _text(reply.headers.get("request-id")) or _text(data.get("id")),
            Usage(
                None if fresh is None else fresh + (read or 0) + (written or 0),
                read,
                _count(usage.get("output_tokens")),
                None,
            ),
        )
