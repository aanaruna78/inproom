"""INPROOM-234 (story INPROOM-37 AC 2, 3, 4, 5): what the gateway sends, accepts, retries and refuses."""

import logging

import pytest
from pydantic import BaseModel, ConfigDict

from app.models import contract as c
from app.models import gateway


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str
    score: int


GOOD = '{"text": "ok", "score": 1}'
REQUEST = c.Request((c.Message("system", "Be brief."), c.Message("user", "Question?")), 100)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Fake:
    """Plays a script: text, a Completion, or an exception; each call takes `takes` seconds."""

    def __init__(
        self, *script, name="m", location="cloud", structured="schema", context=10_000, limit=1000, takes=0
    ):
        self.ref = c.ModelRef(name, "fake", "model-1", location, c.Capabilities(structured, context, limit))
        self.script, self.takes, self.calls, self.clock = list(script), takes, [], None

    def complete(self, request, timeout):
        self.calls.append((request, timeout))
        if self.clock:
            self.clock.now += self.takes
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step if isinstance(step, c.Completion) else c.Completion(step, "stop", "model-1-x", "req-1")


def run(*models, policy="cloud_allowed", request=REQUEST, timeout=60, **kw):
    clock = Clock()
    for m in models:
        m.clock = clock
    return gateway.run(models, policy, request, Answer, timeout=timeout, clock=clock, **kw)


def fails(code, *models, **kw):
    with pytest.raises(c.ModelError) as e:
        run(*models, **kw)
    assert e.value.code == code, e.value
    return e.value


def test_a_typed_result_with_its_attempt():
    m = Fake(GOOD)
    r = run(m)
    assert r.output == Answer(text="ok", score=1) and r.completion.model == "model-1-x" and r.ref is m.ref
    assert [(a.number, a.outcome) for a in r.attempts] == [(1, "SUCCEEDED")]
    sent = m.calls[0][0]
    assert sent.messages == REQUEST.messages and sent.output.schema["additionalProperties"] is False
    assert r.completion.usage == c.Usage(None, None, None, None)  # not reported is not zero


@pytest.mark.parametrize(
    ("code", "models", "kw"),
    [
        ("MODEL_NOT_CONFIGURED", [], {}),
        ("MODEL_POLICY_DENIED", [Fake(), Fake(name="n")], {"policy": "local_only"}),
        ("MODEL_POLICY_DENIED", [Fake(location="local")], {"policy": "something_new"}),
        ("MODEL_UNSUPPORTED_CAPABILITY", [Fake(structured="none")], {}),
        ("MODEL_UNSUPPORTED_CAPABILITY", [Fake(limit=99)], {}),
        ("MODEL_CONTEXT_TOO_LARGE", [Fake(context=150)], {}),
        ("MODEL_TIMEOUT", [Fake(GOOD)], {"timeout": 0.5}),
    ],
)
def test_failed_checks_send_nothing(code, models, kw):
    recorded = []
    assert fails(code, *models, on_attempt=recorded.append, **kw).attempts == []
    assert not any(m.calls for m in models) and recorded == []


def test_local_only_never_reaches_a_cloud_model_even_by_fallback():
    cloud, local, other = Fake(GOOD), Fake(c.ModelOverloaded(), location="local"), Fake(GOOD, name="n")
    fails("MODEL_OVERLOADED", cloud, local, other, policy="local_only")
    assert len(local.calls) == 1 and not cloud.calls and not other.calls


def test_the_size_estimate_leans_high_for_every_script():
    def size(text):
        return gateway.estimate_tokens(c.Request((c.Message("user", text),), 1))

    assert size("word " * 1000) >= 1250  # about 1.25 tokens a word at the worst
    assert size("漢字" * 1000) >= 2000  # about one token a character
    assert size("0f3a9c" * 500) >= 1500


@pytest.mark.parametrize("error", [c.ModelOverloaded, c.ModelUnavailable, c.ModelTimeout])
def test_only_availability_errors_fall_back(error):
    a, b = Fake(error()), Fake(GOOD, name="b")
    r = run(a, b)
    assert r.ref.name == "b" and [x.outcome for x in r.attempts] == [error.code, "SUCCEEDED"]
    assert a.calls[0][0] == b.calls[0][0]  # the same normalized request
    assert fails(error.code, Fake(error()), Fake(error(), name="b")).attempts[1].ref.name == "b"


@pytest.mark.parametrize(
    "step",
    [
        c.ModelRateLimited(retry_after=7),
        c.ModelRequestRejected(),
        c.ModelCredentialInvalid(),
        c.Completion(GOOD, "refusal", None, None),
        c.Completion(GOOD, "length", None, None),
    ],
)
def test_everything_else_stops_there(step):
    b = Fake(GOOD, name="b")
    with pytest.raises(c.ModelError) as e:
        run(Fake(step), b)
    assert not b.calls and len(e.value.attempts) == 1
    if isinstance(step, c.Completion):  # valid JSON in a refused or truncated answer is still not a result
        assert e.value.code == {"refusal": "MODEL_REFUSED", "length": "MODEL_OUTPUT_TRUNCATED"}[step.finish]


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "not json",
        "```json\n" + GOOD + "\n```",
        '{"text": "ok"}',
        '{"text": "ok", "score": "1"}',  # no coercion
        '{"text": "ok", "score": 1, "extra": true}',
        GOOD + GOOD,
        "null",
    ],
)
def test_invalid_output_gets_exactly_one_repair_on_the_same_model(bad):
    m, b, seen = Fake(bad, GOOD), Fake(GOOD, name="b"), []
    r = run(m, b, on_attempt=seen.append)
    assert r.output.score == 1 and not b.calls
    assert (
        [a.outcome for a in seen] == ["MODEL_OUTPUT_INVALID", "SUCCEEDED"] == [a.outcome for a in r.attempts]
    )
    repair = m.calls[1][0].messages
    assert repair[:2] == REQUEST.messages and repair[-1].role == "user" and all(x.text for x in repair)
    m, b = Fake(bad, bad), Fake(GOOD, name="b")
    assert len(fails("MODEL_OUTPUT_INVALID", m, b).attempts) == 2
    assert len(m.calls) == 2 and not b.calls


def test_a_well_typed_answer_can_still_be_unacceptable():
    def check(a):
        if a.score != 2:
            raise ValueError("score must be 2")

    m = Fake(GOOD, '{"text": "ok", "score": 2}')
    assert run(m, check=check).output.score == 2
    assert "score must be 2" in m.calls[1][0].messages[-1].text
    fails("MODEL_OUTPUT_INVALID", Fake(GOOD, GOOD), check=check)


def test_an_invalid_answer_never_hides_a_failed_repair():
    for step, code in (
        (c.ModelOverloaded(), "MODEL_OVERLOADED"),
        (c.Completion(GOOD, "refusal", None, None), "MODEL_REFUSED"),
    ):
        b = Fake(GOOD, name="b")
        assert len(fails(code, Fake("bad", step), b).attempts) == 2 and not b.calls


def test_one_deadline_covers_every_attempt():
    a, b = Fake(c.ModelTimeout(), takes=30), Fake(GOOD, name="b", takes=5)
    assert run(a, b, timeout=50).ref.name == "b"
    assert a.calls[0][1] == 30 and b.calls[0][1] == 20  # time is kept for the fallback
    a, b = Fake(c.ModelOverloaded(), takes=49.5), Fake(GOOD, name="b")
    fails("MODEL_OVERLOADED", a, b, timeout=50)
    assert not b.calls  # too little time left
    late = Fake(GOOD, takes=51)
    assert fails("MODEL_TIMEOUT", late, timeout=50).attempts[0].outcome == "MODEL_TIMEOUT"
    slow = Fake("bad", GOOD, takes=49.5)
    fails("MODEL_OUTPUT_INVALID", slow, timeout=50)
    assert len(slow.calls) == 1  # no time to repair


def test_an_adapter_bug_leaks_nothing(caplog):
    secret = "sk-canary and the prompt"
    with caplog.at_level(logging.DEBUG):
        e = fails("MODEL_UNAVAILABLE", Fake(RuntimeError(secret)))
    assert secret not in f"{e} {e.detail} {e.attempts}" + caplog.text and e.__cause__ is None
    attempt = run(Fake('{"text": "private", "score": 1}')).attempts[0]
    assert "private" not in repr(attempt)
