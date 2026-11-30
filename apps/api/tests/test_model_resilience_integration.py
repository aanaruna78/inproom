"""INPROOM-237 (story INPROOM-37 AC 4, 7, 8): faults during a model call, at the API."""

import json
import logging
import threading
import time
from dataclasses import replace

import pytest
from sqlalchemy import text

from app.db import get_engine
from app.models import tasks
from app.modules import models
from tests import test_confluence_sources_integration as conf
from tests import test_model_api_integration as api
from tests.fakes.models import FakeOpenAI
from tests.test_model_api_integration import CANARY, answer, ask, rows

pytestmark = pytest.mark.integration
env, e, pair, fake = conf.env, api.e, api.pair, api.fake


@pytest.fixture
def short(monkeypatch):
    spec = replace(tasks.KNOWLEDGE_ANSWER, timeout_seconds=3.0)
    monkeypatch.setitem(tasks.TASKS, spec.name, spec)


def test_one_deadline_covers_a_stalled_model_and_its_fallback(e, pair, short, owner_engine):
    for s in pair:
        s.script[:] = [{"sleep": 20}]
    started = time.monotonic()
    r = ask(e)
    assert (r.status_code, r.json()["code"]) == (504, "MODEL_TIMEOUT") and time.monotonic() - started < 5
    assert [x["outcome"] for x in rows(e, owner_engine)] == ["MODEL_TIMEOUT", "MODEL_TIMEOUT"]


def test_a_stalled_model_leaves_time_for_the_fallback(e, pair, short):
    pair[0].script[:], pair[1].script[:] = [{"sleep": 20}], [answer(1)]
    body = ask(e).json()
    assert [a["outcome"] for a in body["attempts"]] == ["MODEL_TIMEOUT", "SUCCEEDED"]


@pytest.mark.parametrize("fault", [{"drop": True}, {"raw": b"{"}, {"status": 500}, {"status": 503}])
def test_a_broken_model_falls_back(e, pair, fault):
    pair[0].script[:], pair[1].script[:] = [fault], [answer(1)]
    assert ask(e).json()["model"]["name"] == "m1"


@pytest.mark.parametrize(
    "final", [{"status": 400}, {"status": 401}, {"status": 429}, {"finish": "refusal"}, {"finish": "length"}]
)
def test_a_final_answer_never_goes_to_another_model(e, pair, final):
    pair[0].script[:] = [final]
    assert ask(e).status_code >= 400 and pair[1].requests == []


def test_no_database_connection_is_held_while_the_model_answers(e, fake):
    held = []

    def look(_):
        held.append(get_engine().pool.checkedout())
        return answer(1)["text"]

    fake.script[:] = [{"text": look}]
    assert ask(e).status_code == 200 and held == [0]


def test_the_same_key_at_the_same_time_calls_once(e, fake):
    reached, go, results = threading.Event(), threading.Event(), []

    def wait(_):
        reached.set()
        go.wait(10)
        return answer(1)["text"]

    fake.script[:] = [{"text": wait}]
    first = threading.Thread(target=lambda: results.append(ask(e, key="k1")))
    first.start()
    assert reached.wait(10)
    assert ask(e, key="k1").json()["code"] == "IDEMPOTENCY_IN_PROGRESS"
    go.set()
    first.join(10)
    assert results[0].status_code == 200 and len(fake.requests) == 1


def test_a_restart_during_a_call_frees_the_key_after_the_lease(e, fake, owner_engine, monkeypatch):
    class Killed(BaseException):
        pass

    def die(*a, **kw):
        raise Killed

    with monkeypatch.context() as m:
        m.setattr(models.gateway, "run", die)
        m.setattr("app.idempotency._release", lambda *a: None)  # a killed process releases nothing
        with pytest.raises(BaseException):  # noqa: B017
            ask(e, key="k1")
    assert ask(e, key="k1").json()["code"] == "IDEMPOTENCY_IN_PROGRESS" and fake.requests == []
    with owner_engine.begin() as c:
        stmt = "UPDATE idempotency_keys SET created_at = now() - interval '3 minutes' WHERE tenant_id=:t"
        c.execute(text(stmt), {"t": e.tenant})
    fake.script[:] = [answer(1)]
    assert ask(e, key="k1").status_code == 200 and len(fake.requests) == 1


def test_an_answer_that_cannot_be_recorded_is_not_served(e, fake, monkeypatch, owner_engine):
    fake.script[:] = [answer(1)]

    def broken(*a, **kw):
        raise RuntimeError("ledger down")

    with monkeypatch.context() as m:
        m.setattr(models, "_record", broken)
        with pytest.raises(RuntimeError, match="ledger down"):
            ask(e, key="k1")
    assert ask(e, key="k1").status_code == 200  # the key was released


def test_one_line_of_telemetry_per_run_without_text(e, pair, caplog):
    pair[0].script[:], pair[1].script[:] = [{"status": 503}], [answer(1), {"status": 400}]
    with caplog.at_level(logging.INFO, logger="app.modules.models"):
        ok = ask(e).json()
        pair[0].script[:] = [{"status": 503}]
        assert ask(e).status_code == 502
        ask(e, "xylophone zeppelins", kinds=["jira"])
    lines = [r.getMessage() for r in caplog.records if r.name == "app.modules.models"]
    done, failed, none = [json.loads(x[x.index("{") :]) for x in lines]
    assert done["call_id"] == ok["call_id"] and done["outcome"] == "answered"
    assert done["attempts"] == ["m0:MODEL_OVERLOADED", "m1:SUCCEEDED"] and done["output_tokens"] == 30
    assert failed["outcome"] == "MODEL_REQUEST_REJECTED" and len(failed["attempts"]) == 2
    assert none["outcome"] == "insufficient_evidence" and none["attempts"] == []
    for canary in (CANARY, "quicksilver", "heron", FakeOpenAI.KEY):
        assert canary not in "".join(lines)
