"""INPROOM-280 (story INPROOM-42 AC 2, 4, 5): the worker runs agent steps and timers, and the effect ledger
makes sure no action is sent twice, whatever stops the worker."""

import uuid

import pytest
import yaml
from sqlalchemy import select, text

from app.api_errors import ApiError
from app.db import tenant_session
from app.db_schema import process_effects
from app.modules import models
from app.processes import runtime
from app.processes.worker import ledger_action
from app.sync import worker
from tests import test_confluence_sources_integration as conf
from tests.test_model_api_integration import CANARY, answer, e, fake  # noqa: F401 - fixtures
from tests.test_process_definitions_integration import publish
from tests.test_process_instances_integration import act, admin, person, refused, start
from tests.test_process_pins_integration import put

pytestmark = pytest.mark.integration
env = conf.env
ASK = {"ask": {"question": "Which queue is named heron?"}}  # not the model suite's question
AGENTIC = {
    "schema": "inproom.process/v1",
    "key": "acme-research",
    "version": 1,
    "name": "Research",
    "start": "ask",
    "end": ["finished"],
    "stages": [
        {
            "id": "ask",
            "name": "Ask",
            "kind": "agent",
            "agent": {"task": "knowledge.answer@1", "retry": {"max_attempts": 2, "backoff_seconds": 0}},
        },
        {"id": "review", "name": "Review", "kind": "human", "roles": ["developer"], "timeout_seconds": 60},
        {"id": "triage", "name": "Triage", "kind": "human", "roles": ["developer"]},
        {"id": "finished", "name": "Finished", "kind": "human", "roles": ["developer"]},
    ],
    "transitions": [
        {"from": "ask", "to": "review", "outcome": "done"},
        {"from": "ask", "to": "triage", "outcome": "failed"},
        {"from": "review", "to": "finished", "outcome": "done"},
        {"from": "review", "to": "triage", "outcome": "timeout"},
        {"from": "triage", "to": "finished", "outcome": "done"},
    ],
}


@pytest.fixture
def research(e):  # noqa: F811 - the knowledge fixture: one uploaded, indexed document
    assert publish(e, yaml.safe_dump(AGENTIC)).status_code == 201
    assert put(e, processes={"sdlc": 1, "stlc": 1, "acme-research": 1}).status_code == 200
    return e


def drain(x):
    while worker.run_once("w", transports={}, schedule=False, tenant=x.tenant) is not None:
        pass


def instance(x, iid):
    with tenant_session(x.tenant) as conn:
        return runtime.load(conn, uuid.UUID(x.pid), iid)


def ledger(x, iid):
    with tenant_session(x.tenant) as conn:
        f = process_effects.c
        stmt = (
            select(f.attempt, f.status, f.sends, f.error).where(f.instance_id == iid).order_by(f.created_at)
        )
        return [tuple(r) for r in conn.execute(stmt)]


def now_due(owner_engine, x, table, column, iid):
    with owner_engine.begin() as c:
        key = "source_id" if table == "sync_jobs" else "id"
        c.execute(
            text(f"UPDATE {table} SET {column} = now() - interval '1 second' WHERE {key} = :i"), {"i": iid}
        )


@pytest.mark.parametrize(
    ("status", "repeatable", "action"),
    [
        (None, False, "send"),
        ("succeeded", False, "reuse"),
        ("failed", False, "reuse"),
        ("started", False, "hold"),
        ("started", True, "send"),
        ("unknown", False, "wait"),
        ("settled", False, "send"),
    ],
)
def test_the_ledger_decides_from_what_it_recorded(status, repeatable, action):
    assert ledger_action(status, repeatable) == action


def test_an_agent_step_runs_once_as_the_starter_and_moves_on(research, fake):  # noqa: F811
    fake.script[:] = [answer(1)]
    iid = start(research, "acme-research", ASK)["id"]
    drain(research)
    row = instance(research, iid)
    assert (row["stage"], row["entry"], row["status"]) == ("review", 2, "active")
    assert ledger(research, iid) == [(1, "succeeded", 1, None)]
    assert len(fake.requests) == 1
    drain(research)  # nothing left to do: never sent again
    assert len(fake.requests) == 1
    with tenant_session(research.tenant) as conn:
        last = runtime.journal(conn, iid)[-1]
    assert (last["outcome"], last["actor"], last["system"]) == ("done", runtime.SYSTEM_ACTOR, True)
    assert research.q("SELECT actor FROM model_calls WHERE tenant_id=:t") == "alice"  # as the starter
    kept = research.q("SELECT result FROM process_effects WHERE tenant_id=:t")
    assert set(kept) == {"call_id", "status", "citations"} and CANARY not in str(kept)  # metadata only


def test_failures_retry_within_the_definition_then_follow_failed(research, fake):  # noqa: F811
    fake.script[:] = [{"status": 400, "raw": b"bad request"}]
    iid = start(research, "acme-research", ASK)["id"]
    drain(research)
    row = instance(research, iid)
    assert (row["stage"], row["status"]) == ("triage", "active")
    assert [(a, s, n) for a, s, n, _ in ledger(research, iid)] == [(1, "failed", 1), (2, "failed", 1)]
    assert all(err["code"] for *_, err in ledger(research, iid))


def test_a_crash_after_sending_holds_the_instance_until_a_person_settles_it(
    research,
    fake,  # noqa: F811
    monkeypatch,
    owner_engine,
):
    fake.script[:] = [answer(1)]
    real = models.run_as

    def sent_then_died(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("worker stopped before committing")

    monkeypatch.setattr(models, "run_as", sent_then_died)
    again, fail = (start(research, "acme-research", ASK, title=t)["id"] for t in ("again", "fail"))
    drain(research)
    monkeypatch.setattr(models, "run_as", real)
    assert len(fake.requests) == 2  # one send each, then the "crash"
    for iid in (again, fail):
        assert ledger(research, iid) == [(1, "started", 1, None)]
        now_due(owner_engine, research, "sync_jobs", "run_after", iid)  # the retried job, without the wait
    drain(research)
    for iid in (again, fail):
        row = instance(research, iid)
        assert (row["status"], row["hold"]["code"]) == ("held", runtime.EFFECT_UNKNOWN)
        assert ledger(research, iid) == [(1, "unknown", 1, None)]
    assert len(fake.requests) == 2  # never sent again on its own
    boss = admin(research)
    assert refused(research, again, runtime.resume, boss, "try") == runtime.EFFECT_UNKNOWN
    act(research, again, runtime.settle, boss, "send_again", "the provider has no record of it")
    act(research, fail, runtime.settle, boss, "fail", "assume it failed")
    drain(research)
    assert len(fake.requests) == 4  # once more for each: send_again, and fail's second attempt
    assert ledger(research, again) == [(1, "succeeded", 2, None)]
    assert [(a, s, n) for a, s, n, _ in ledger(research, fail)] == [(1, "failed", 1), (2, "succeeded", 1)]
    assert ledger(research, fail)[0][3]["code"] == "SETTLED_AS_FAILED"
    for iid in (again, fail):
        assert instance(research, iid)["stage"] == "review"
    with pytest.raises(ApiError) as caught:
        act(research, again, runtime.settle, boss, "fail", "x")
    assert caught.value.code == "PROCESS_NOTHING_TO_SETTLE"


def test_a_result_that_arrives_while_held_is_reused_after_resuming(research, fake, monkeypatch):  # noqa: F811
    fake.script[:] = [answer(1)]
    real = models.run_as
    held = []

    def hold_meanwhile(*args, **kwargs):
        act(research, held[0], runtime.hold, admin(research), runtime.HELD_BY_ADMIN, "pause")
        return real(*args, **kwargs)

    monkeypatch.setattr(models, "run_as", hold_meanwhile)
    held.append(start(research, "acme-research", ASK)["id"])
    drain(research)
    monkeypatch.setattr(models, "run_as", real)
    iid = held[0]
    assert (instance(research, iid)["status"], ledger(research, iid)) == ("held", [(1, "succeeded", 1, None)])
    act(research, iid, runtime.resume, admin(research), "go on")
    drain(research)
    assert instance(research, iid)["stage"] == "review" and len(fake.requests) == 1
    with tenant_session(research.tenant) as conn:
        assert runtime.journal(conn, iid)[-1]["detail"]["reused"] is True


def test_a_starter_who_lost_access_holds_the_instance_and_nothing_is_sent(research, fake):  # noqa: F811
    fake.script[:] = [answer(1)]
    dev = person(research, "dev", "developer")
    with tenant_session(research.tenant) as conn:
        project = {"id": uuid.UUID(research.pid)} | dict(
            conn.execute(text("SELECT * FROM projects WHERE id=:p"), {"p": research.pid}).mappings().one()
        )
        iid = runtime.start(conn, dev, project, "acme-research", "by dev", ASK)["id"]
    gone = research.client.delete(f"/v1/projects/{research.pid}/members/dev", headers=research.h())
    assert gone.status_code in (200, 204), gone.text
    drain(research)
    row = instance(research, iid)
    assert (row["status"], row["hold"]["code"]) == ("held", runtime.ACTOR_REVOKED)
    assert fake.requests == [] and ledger(research, iid) == []


def test_timers_fire_once_only_for_the_same_active_entry(research, fake, owner_engine):  # noqa: F811
    fake.script[:] = [answer(1)]
    late, paused, moved = (
        start(research, "acme-research", ASK, title=t)["id"] for t in ("late", "paused", "moved")
    )
    drain(research)  # all three reach review, which has a 60 s timeout
    act(research, paused, runtime.hold, admin(research), runtime.HELD_BY_ADMIN, "pause")
    for iid in (late, paused, moved):
        now_due(owner_engine, research, "process_instances", "due_at", iid)
    dev = person(research, "dev", "developer")
    act(research, moved, runtime.end_stage, dev, "done", 2)  # moved on before the timer ran
    assert worker.schedule_tick(research.tenant)["timers"] == 1  # late only: paused is held, moved is not due
    drain(research)
    assert [instance(research, i)["stage"] for i in (late, paused, moved)] == ["triage", "review", "finished"]
    with tenant_session(research.tenant) as conn:
        last = runtime.journal(conn, late)[-1]
    assert (last["outcome"], last["detail"]) == ("timeout", {"timer": True})
    act(research, paused, runtime.resume, admin(research), "go on")
    assert worker.schedule_tick(research.tenant)["timers"] == 1  # overdue: fires after resuming
    drain(research)
    assert instance(research, paused)["stage"] == "triage"
    assert worker.schedule_tick(research.tenant)["timers"] == 0  # once
