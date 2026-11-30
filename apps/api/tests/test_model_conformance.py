"""INPROOM-235 (story INPROOM-37 AC 1, 2, 4): ONE suite that every adapter passes, over real sockets. A new
adapter adds only itself and its fake to FAKES."""

import gzip
import json
import logging
import threading
import time
from typing import Annotated

import pytest
from pydantic import BaseModel, ConfigDict, Field

from app.config import get_settings
from app.models import contract as c
from app.models import gateway
from app.models.registry import build
from tests.fakes.models import FakeAnthropic, FakeOpenAI

FAKES = [FakeOpenAI, FakeAnthropic]
PROMPT = "canary-prompt-text"


class Part(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Annotated[str, Field(max_length=5)]


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Annotated[str, Field(min_length=1, pattern="^[a-z]+$")]
    score: Annotated[int, Field(ge=0, le=10)]
    parts: Annotated[list[Part], Field(max_length=3)] = []


GOOD = json.dumps({"text": "ok", "score": 1, "parts": [{"title": "a"}]})
REQUEST = c.Request(
    (c.Message("system", "Be brief."), c.Message("system", "Be kind."), c.Message("user", PROMPT)), 500
)


def entry(fake, **kw):
    return {
        "name": "main",
        "adapter": fake.ADAPTER,
        "model": "model-1",
        "location": "cloud",
        "base_url": f"{fake.origin}/v1",
        "api_key_env": "INPROOM_MODEL_KEY_MAIN",
        "context_tokens": 100_000,
        "max_output_tokens": 4000,
    } | kw


def models(monkeypatch, *entries):
    origins = ",".join(e["base_url"].removesuffix("/v1") for e in entries)
    for var in ("INPROOM_MODEL_ALLOWED_HOSTS", "INPROOM_MODEL_LOCAL_ALLOWED_HOSTS"):
        monkeypatch.setenv(var, origins)
    get_settings.cache_clear()
    return build(json.dumps(entries), {"INPROOM_MODEL_KEY_MAIN": FakeOpenAI.KEY})


@pytest.fixture(params=FAKES, ids=lambda f: f.ADAPTER)
def fake(request):
    server = request.param()
    yield server
    server.close()


@pytest.fixture
def ask(fake, monkeypatch):
    def call(*script, timeout=20, **config):
        fake.script[:] = script
        return gateway.run(
            models(monkeypatch, entry(fake, **config)), "cloud_allowed", REQUEST, Answer, timeout=timeout
        )

    return call


def fails(code, ask, *script, **kw):
    with pytest.raises(c.ModelError) as e:
        ask(*script, **kw)
    assert e.value.code == code, (e.value.code, e.value.detail)
    return e.value


def test_the_same_result_from_every_provider(fake, ask):
    r = ask({"text": GOOD})
    assert r.output == Answer(text="ok", score=1, parts=[Part(title="a")])
    assert r.completion.usage.input_tokens == 120 and r.completion.usage.cached_input_tokens == 100
    assert r.completion.usage.output_tokens == 30
    assert (r.completion.model, r.completion.request_id, r.completion.finish) == (
        "model-1-2026",
        "req-fake-1",
        "stop",
    )
    [(path, headers, body)] = fake.requests
    assert path == fake.PATH and fake.authorized(headers) and body["model"] == "model-1"
    assert fake.sent_system(body) == "Be brief.\n\nBe kind."
    assert body["messages"][-1] == {"role": "user", "content": PROMPT}
    assert 500 in (body.get("max_tokens"), body.get("max_completion_tokens"))
    assert not {"temperature", "top_p", "top_k", "tool_choice", "tools"} & set(body)


def test_the_schema_sent_is_portable_and_the_full_type_is_still_enforced(fake, ask):
    long = json.dumps({"text": "ok", "score": 11, "parts": [{"title": "too long"}]})
    r = ask({"text": long}, {"text": GOOD})
    assert [a.outcome for a in r.attempts] == ["MODEL_OUTPUT_INVALID", "SUCCEEDED"]
    schema = fake.sent_schema(fake.requests[0][2])
    assert set(schema["properties"]) == {"text", "score", "parts"} == set(schema["required"])
    part = schema["$defs"]["Part"]
    assert (
        "title" in part["properties"] and part["additionalProperties"] is False
    )  # a property, not a keyword
    assert not {"minLength", "maxLength", "pattern", "minimum", "maximum", "maxItems", "default"} & set(
        json.dumps(schema).replace('"', " ").split()
    )
    roles = [m["role"] for m in fake.requests[1][2]["messages"] if m["role"] != "system"]
    assert roles == ["user", "assistant", "user"]  # alternating, ending with the user: valid everywhere


def test_a_count_the_provider_did_not_report_is_unknown_not_zero(ask):
    assert ask({"text": GOOD, "usage": False}).completion.usage == c.Usage(None, None, None, None)
    wrong = {
        "usage": {"prompt_tokens": "12", "input_tokens": -1, "completion_tokens": True, "output_tokens": 1.5}
    }
    assert ask({"text": GOOD, "top": wrong}).completion.usage == c.Usage(None, None, None, None)


@pytest.mark.parametrize("bad", ["a\x00b", "a\ud800", 7])
def test_provider_metadata_that_cannot_be_stored_is_unknown(ask, bad):
    huge = {"prompt_tokens": 10**30, "input_tokens": 10**30}
    done = ask({"text": GOOD, "top": {"model": bad, "usage": huge}}).completion
    assert done.model is None and done.usage.input_tokens is None


@pytest.mark.parametrize(
    ("finish", "code"), [("refusal", "MODEL_REFUSED"), ("length", "MODEL_OUTPUT_TRUNCATED")]
)
def test_refused_and_truncated_answers_are_never_results(fake, ask, finish, code):
    e = fails(code, ask, {"text": GOOD, "finish": finish})
    assert len(fake.requests) == 1 and e.attempts[0].completion.text == ""


@pytest.mark.parametrize(
    ("scenario", "code", "retry_after"),
    [
        ({"status": 400}, "MODEL_REQUEST_REJECTED", None),
        ({"status": 400, "error": "context"}, "MODEL_CONTEXT_TOO_LARGE", None),
        ({"status": 413}, "MODEL_CONTEXT_TOO_LARGE", None),
        ({"status": 401}, "MODEL_CREDENTIAL_INVALID", None),
        ({"status": 403}, "MODEL_CREDENTIAL_INVALID", None),
        ({"status": 404}, "MODEL_REQUEST_REJECTED", None),
        ({"status": 402}, "MODEL_REQUEST_REJECTED", None),
        ({"status": 429, "headers": {"Retry-After": "17"}}, "MODEL_RATE_LIMITED", 17),
        ({"status": 429, "headers": {"Retry-After": "soon"}}, "MODEL_RATE_LIMITED", 30),
        ({"status": 429, "headers": {"Retry-After": "999999"}}, "MODEL_RATE_LIMITED", 3600),
        ({"status": 429, "headers": {"Retry-After": "9" * 5000}}, "MODEL_RATE_LIMITED", 3600),
        ({"status": 429, "headers": {"Retry-After": "0"}}, "MODEL_RATE_LIMITED", 30),
        (
            {"headers": {"Content-Encoding": "gzip"}, "raw": gzip.compress(b" " * 10**6)},
            "MODEL_UNAVAILABLE",
            None,
        ),
        ({"status": 429, "error": "spend"}, "MODEL_REQUEST_REJECTED", None),  # retrying cannot help
        ({"status": 500}, "MODEL_UNAVAILABLE", 30),
        ({"status": 503}, "MODEL_OVERLOADED", 30),
        ({"status": 529}, "MODEL_OVERLOADED", 30),
        ({"status": 500, "raw": b"<html>"}, "MODEL_UNAVAILABLE", 30),
        ({"status": 307, "headers": {"Location": "/v1/elsewhere"}}, "MODEL_REQUEST_REJECTED", None),
        ({"drop": True}, "MODEL_UNAVAILABLE", None),
        ({"raw": b"not json"}, "MODEL_UNAVAILABLE", None),
        ({"raw": b"[1]"}, "MODEL_UNAVAILABLE", None),
        ({"raw": b"null"}, "MODEL_UNAVAILABLE", None),
        ({"raw": b"{}"}, "MODEL_UNAVAILABLE", None),
        ({"raw": b"[" * 100_000}, "MODEL_UNAVAILABLE", None),
        ({"raw": b" " * (8 * 1024 * 1024 + 1)}, "MODEL_REQUEST_REJECTED", None),
        ({"top": {"choices": [], "content": "text"}}, "MODEL_UNAVAILABLE", None),
        (
            {"top": {"choices": [None, None], "content": [{"type": "text", "text": 5}]}},
            "MODEL_UNAVAILABLE",
            None,
        ),
        ({"top": {"choices": {}, "content": None}}, "MODEL_UNAVAILABLE", None),
    ],
)
def test_every_failure_maps_to_one_error_and_leaks_nothing(fake, ask, caplog, scenario, code, retry_after):
    with caplog.at_level(logging.DEBUG):
        e = fails(code, ask, {"text": GOOD} | scenario)
    assert e.retry_after == retry_after and len(fake.requests) == 1  # never retried, redirects never followed
    said = f"{e!r} {e} {e.detail} {e.attempts} {e.__cause__} {e.__context__}" + caplog.text
    assert PROMPT not in said and fake.KEY not in said and "echo of the prompt" not in said


@pytest.mark.parametrize(
    ("scenario", "says"),
    [
        ({"headers": {"Content-Encoding": "gzip"}, "raw": gzip.compress(b"{}")}, "encoding"),
        ({"status": 307, "headers": {"Location": "/v1/elsewhere"}}, "redirect"),
        ({"status": 402}, "spending limit"),
        ({"top": {"choices": [], "content": [{"type": "text", "text": 5}]}}, "cannot be read"),
    ],
)
def test_the_adapter_itself_says_what_was_wrong(fake, monkeypatch, scenario, says):
    fake.script[:] = [{"text": GOOD} | scenario]
    with pytest.raises(c.ModelError, match=says):  # without the gateway's own safety net
        models(monkeypatch, entry(fake))[0].complete(REQUEST, 10)
    assert fake.requests[0][1]["Accept-Encoding"] == "identity"


def test_an_unrequested_kind_of_answer_is_not_a_result(fake, ask):
    fails("MODEL_UNAVAILABLE", ask, {"text": GOOD, "choice": fake.UNFINISHED})


@pytest.mark.parametrize("scenario", [{"sleep": 30}, {"text": GOOD + " " * 400, "drip": 0.05}])
def test_the_deadline_is_a_real_total_even_when_bytes_keep_coming(fake, ask, scenario):
    started = time.monotonic()
    fails("MODEL_TIMEOUT", ask, scenario, timeout=2)
    assert time.monotonic() - started < 3


@pytest.mark.parametrize("scenario", [{"text": GOOD + " " * 4000, "drip": 0.05}, {"drip_headers": 0.05}])
def test_calls_abandoned_at_the_deadline_end_soon_after(fake, ask, scenario):
    fails("MODEL_TIMEOUT", ask, scenario, timeout=1.5)
    deadline = time.monotonic() + 5
    while any(t.name == "model-call" for t in threading.enumerate()) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not any(t.name == "model-call" for t in threading.enumerate())


def test_a_model_without_schema_support_is_asked_for_nothing_it_would_reject(fake, ask):
    if fake.ADAPTER == "anthropic":
        pytest.skip("no plain JSON mode; refused by the configuration")
    assert ask({"text": GOOD}, structured_output="json").output.score == 1
    assert fake.sent_schema(fake.requests[0][2]) is None
    assert fake.requests[0][2]["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize(("first", "second"), [FAKES, FAKES[::-1]])
def test_fallback_from_one_provider_to_the_other(monkeypatch, first, second):
    a, b = first(), second()
    try:
        pair = models(monkeypatch, entry(a), entry(b, name="other", location="local"))
        a.script[:], b.script[:] = [{"status": 503}], [{"text": GOOD}]
        r = gateway.run(pair, "tenant_default", REQUEST, Answer, timeout=20)
        assert r.ref.name == "other" and [x.outcome for x in r.attempts] == ["MODEL_OVERLOADED", "SUCCEEDED"]
        a.requests.clear()
        assert gateway.run(pair, "local_only", REQUEST, Answer, timeout=20).ref.name == "other"
        assert a.requests == []
    finally:
        a.close()
        b.close()


def test_a_refused_connection_is_unavailable(fake, monkeypatch):
    fake.close()
    with pytest.raises(c.ModelUnavailable):
        gateway.run(models(monkeypatch, entry(fake)), "cloud_allowed", REQUEST, Answer, timeout=5)


def test_proxy_settings_in_the_environment_are_ignored(fake, ask, monkeypatch):
    for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(var, "http://127.0.0.1:9")
    assert ask({"text": GOOD}).output.score == 1


def test_configuration_is_strict_and_never_quotes_a_value(monkeypatch):
    for var in ("INPROOM_MODEL_ALLOWED_HOSTS", "INPROOM_MODEL_LOCAL_ALLOWED_HOSTS"):
        monkeypatch.delenv(var, raising=False)
    get_settings.cache_clear()
    good = {
        "name": "main",
        "adapter": "openai-compatible",
        "model": "m",
        "location": "cloud",
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "INPROOM_MODEL_KEY_MAIN",
        "context_tokens": 9000,
        "max_output_tokens": 900,
    }
    env = {"INPROOM_MODEL_KEY_MAIN": "sk-canary", "HOME_SECRET": "sk-canary"}
    assert build("", env) == [] == build("  ", env)
    assert build(json.dumps([good]), env)[0].ref.name == "main"
    for change, says in (
        ({"location": "local"}, "not allowed for a local model"),  # a hosted API can never be called local
        ({"base_url": "https://evil.example/sk-canary"}, "not allowed for a cloud model"),
        ({"base_url": "http://api.openai.com/v1"}, "not allowed"),
        ({"base_url": "https://user:sk-canary@api.openai.com/v1"}, "not allowed"),
        ({"api_key_env": "HOME_SECRET"}, "api_key_env"),
        ({"api_key_env": "INPROOM_MODEL_KEY_OTHER"}, "INPROOM_MODEL_KEY_OTHER is not set"),
        ({"adapter": "anthropic", "structured_output": "json"}, "no plain JSON mode"),
        ({"context_tokens": "sk-canary"}, "context_tokens"),
        ({"api_key": "sk-canary"}, "api_key"),
    ):
        with pytest.raises(c.ModelNotConfigured) as e:
            build(json.dumps([good | change]), env)
        assert says in e.value.detail and "sk-canary" not in e.value.detail, change
    for raw in (json.dumps([good, good]), "{", '{"a": "sk-canary"}'):
        with pytest.raises(c.ModelNotConfigured) as e:
            build(raw, env)
        assert "sk-canary" not in e.value.detail
