"""INPROOM-282 (story INPROOM-42 AC 2, 3, 4): interrupted processes resume without duplicate actions.

Workers are stopped at each point of an agent step, leases expire mid-call, two workers meet on one instance,
providers fail, stall or drop the connection, and people race a timer. In every case the provider is called at
most once per decision, and the instance ends in a state a person can act on."""

import dataclasses
import threading
import uuid

import pytest
import yaml
from sqlalchemy import text

from app.config import get_settings
from app.db import tenant_session
from app.modules import models
from app.processes import runtime
from app.sync import queue, worker
from tests import test_confluence_sources_integration as conf
from tests.approval_helpers import proposed
from tests.test_model_api_integration import answer, e, fake  # noqa: F401 - fixtures
from tests.test_process_definitions_integration import publish
from tests.test_process_instances_integration import act, admin, person, start
from tests.test_process_pins_integration import put
from tests.test_process_steps_integration import (  # noqa: F401
    AGENTIC,
    ASK,
    drain,
    instance,
    ledger,
    now_due,
    research,
)

pytestmark = pytest.mark.integration
env = conf.env


class Crash(Exception):
    """The worker stops here (a kill, an OOM, a deploy): nothing after this line runs."""


def _crash_before_send(real):
    def run(*args, **kwargs):
        raise Crash("stopped before sending")

    return run


def _crash_after_send(real):
    def run(*args, **kwargs):
        real(*args, **kwargs)
        raise Crash("stopped after sending")

    return run


@pytest.mark.parametrize("point", ["before_send", "after_send", "before_commit"])
def test_a_worker_stopped_at_any_point_never_causes_a_second_send(
    research,  # noqa: F811
    fake,  # noqa: F811
    monkeypatch,
    owner_engine,
    point,
):
    fake.script[:] = [answer(1)]
    real_send, real_move = models.run_as, runtime.move
    if point == "before_commit":
        calls = []

        def move_then_crash(conn, actor, row, d, event, **kw):
            if actor.system and event.outcome == "done" and not calls:
                calls.append(1)
                raise Crash("stopped before committing")
            return real_move(conn, actor, row, d, event, **kw)

        monkeypatch.setattr(runtime, "move", move_then_crash)
    else:
        wrap = _crash_before_send if point == "before_send" else _crash_after_send
        monkeypatch.setattr(models, "run_as", wrap(real_send))
    iid = start(research, "acme-research", ASK)["id"]
    drain(research)
    monkeypatch.setattr(models, "run_as", real_send)
    monkeypatch.setattr(runtime, "move", real_move)
    sent = 0 if point == "before_send" else 1
    assert len(fake.requests) == sent
    assert ledger(research, iid) == [(1, "started", 1, None)]  # everything after the record rolled back
    now_due(owner_engine, research, "sync_jobs", "run_after", iid)
    drain(research)  # the retried job finds the record, not the result
    row = instance(research, iid)
    assert (row["status"], row["hold"]["code"], len(fake.requests)) == ("held", runtime.EFFECT_UNKNOWN, sent)
    act(research, iid, runtime.settle, admin(research), "send_again", "checked with the provider")
    drain(research)
    assert (instance(research, iid)["stage"], len(fake.requests)) == ("review", sent + 1)
    assert ledger(research, iid) == [(1, "succeeded", 2, None)]


def test_a_lease_that_expires_mid_call_loses_the_result_not_the_guarantee(
    research,  # noqa: F811
    fake,  # noqa: F811
    monkeypatch,
    owner_engine,
):
    fake.script[:] = [answer(1)]
    real = models.run_as
    second = []

    def slow(*args, **kwargs):
        body = real(*args, **kwargs)
        with owner_engine.begin() as c:  # the call outlived the lease; the scheduler recovers the job
            c.execute(
                text("UPDATE sync_jobs SET locked_until = now() - interval '1 s' WHERE source_kind='process'")
            )
        worker.schedule_tick(research.tenant)
        second.append(worker.run_once("w2", transports={}, schedule=False, tenant=research.tenant))
        return body

    monkeypatch.setattr(models, "run_as", slow)
    iid = start(research, "acme-research", ASK)["id"]
    first = worker.run_once("w1", transports={}, schedule=False, tenant=research.tenant)
    monkeypatch.setattr(models, "run_as", real)
    assert first["status"] == "LOST_LEASE"  # its commit re-checked the lease and rolled back
    assert second[0]["result"]["held"] == runtime.EFFECT_UNKNOWN  # the new holder found the record
    assert len(fake.requests) == 1
    assert ledger(research, iid) == [(1, "unknown", 1, None)]


def test_a_second_worker_waits_while_the_first_one_is_in_flight(research, fake, monkeypatch):  # noqa: F811
    fake.script[:] = [answer(1)]
    real = models.run_as
    other = []

    def meanwhile(*args, **kwargs):
        with tenant_session(research.tenant) as conn:  # e.g. a timer or a resume queues another job
            row = runtime.load(conn, uuid.UUID(research.pid), iid[0])
            queue.enqueue(
                conn, research.tenant, row["project_id"], "process", row["id"], "manual", hints={"x": 1}
            )
        other.append(worker.run_once("w2", transports={}, schedule=False, tenant=research.tenant))
        return real(*args, **kwargs)

    monkeypatch.setattr(models, "run_as", meanwhile)
    iid = [start(research, "acme-research", ASK)["id"]]
    first = worker.run_once("w1", transports={}, schedule=False, tenant=research.tenant)
    monkeypatch.setattr(models, "run_as", real)
    assert other[0]["result"] == {"retry": "QUEUED"}  # PROCESS_STEP_BUSY: not held, not sent
    assert first["result"]["moved"] == "done" and len(fake.requests) == 1
    assert instance(research, iid[0])["stage"] == "review"


def migrate(x, iid):
    r = x.client.post(
        f"/v1/projects/{x.pid}/process-instances/migrate",
        json={"process": "acme-research", "instance_ids": [str(iid)]},
        headers=x.h() | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert r.status_code == 200, r.text
    return [(i["result"], i.get("detail")) for i in r.json()]


def test_an_instance_is_not_migrated_while_its_paid_call_is_in_flight(research, fake, monkeypatch):  # noqa: F811
    """INPROOM-283: migrating mid-call would run the call again under the new entry."""
    fake.script[:] = [answer(1)]
    real = models.run_as
    newer = dict(AGENTIC, version=2, name="Research v2", migrates_from={"from_version": 1, "stages": {}})
    during = []

    def migrated_meanwhile(*args, **kwargs):  # a project admin migrates it while the call is in flight
        assert publish(research, yaml.safe_dump(newer)).status_code == 201
        assert put(research, processes={"sdlc": 1, "stlc": 1, "acme-research": 2}).status_code == 200
        during.extend(migrate(research, iid[0]))
        return real(*args, **kwargs)

    monkeypatch.setattr(models, "run_as", migrated_meanwhile)
    iid = [start(research, "acme-research", ASK)["id"]]
    drain(research)
    assert during == [("refused", "an agent action is in flight: migrate after it finishes")]
    row = instance(research, iid[0])
    assert (row["process_version"], row["stage"], row["entry"], len(fake.requests)) == (1, "review", 2, 1)
    assert ledger(research, iid[0]) == [(1, "succeeded", 1, None)]
    assert migrate(research, iid[0])[0][0] == "migrated"  # once the call has finished
    drain(research)
    assert (instance(research, iid[0])["stage"], len(fake.requests)) == ("review", 1)


def test_a_known_result_that_cannot_move_the_stage_is_kept_and_held(e, fake, monkeypatch):  # noqa: F811
    """INPROOM-284: a definition stored before agent evidence was refused. The engine refuses the move after a
    successful call; the result stays succeeded, the instance is held with the reason, nothing is resent."""
    from app.processes import validate

    real_check = validate.check

    def lenient(d, tasks=None):
        return [p for p in real_check(d, tasks) if p.path != "stages[0].evidence"]

    monkeypatch.setattr(validate, "check", lenient)
    old = dict(AGENTIC, stages=[dict(AGENTIC["stages"][0], evidence=["document"]), *AGENTIC["stages"][1:]])
    assert publish(e, yaml.safe_dump(old)).status_code == 201
    monkeypatch.setattr(validate, "check", real_check)
    assert put(e, processes={"sdlc": 1, "stlc": 1, "acme-research": 1}).status_code == 200
    fake.script[:] = [answer(1)]
    iid = start(e, "acme-research", ASK)["id"]
    drain(e)
    row = instance(e, iid)
    assert (row["stage"], row["status"], row["hold"]["code"]) == ("ask", "held", runtime.STAGE_BLOCKED)
    assert "evidence" in row["hold"]["message"]
    assert ledger(e, iid) == [(1, "succeeded", 1, None)] and len(fake.requests) == 1
    act(e, iid, runtime.resume, admin(e), "tried again")
    drain(e)  # the result is reused, refused again, and held again: still one send
    row = instance(e, iid)
    assert (row["status"], row["hold"]["code"], len(fake.requests)) == ("held", runtime.STAGE_BLOCKED, 1)


@pytest.mark.parametrize(
    "scenario",
    [{"status": 503, "raw": b"unavailable"}, {"drop": True}, {"sleep": 3}],
    ids=["provider 5xx", "connection dropped", "provider stalls"],
)
def test_provider_failures_and_timeouts_follow_the_definitions_retries(
    research,  # noqa: F811
    fake,  # noqa: F811
    monkeypatch,
    scenario,
):
    if "sleep" in scenario:  # the task's own limit, shortened: the provider answers after it
        task = models.tasks.TASKS["knowledge.answer@1"]
        monkeypatch.setitem(models.tasks.TASKS, task.name, dataclasses.replace(task, timeout_seconds=1.0))
    fake.script[:] = [scenario]
    get_settings.cache_clear()
    iid = start(research, "acme-research", ASK)["id"]
    drain(research)
    row = instance(research, iid)
    assert (row["stage"], row["status"]) == ("triage", "active")  # failed twice, then the failed transition
    effects = ledger(research, iid)
    assert [(a, s, n) for a, s, n, _ in effects] == [(1, "failed", 1), (2, "failed", 1)]
    assert all(err and err["code"] for *_, err in effects)  # an actionable reason on each attempt


def test_a_person_and_a_timer_on_one_entry_move_it_once(research, fake, owner_engine):  # noqa: F811
    fake.script[:] = [answer(1)]
    iid = start(research, "acme-research", ASK)["id"]
    drain(research)  # at review (entry 2), which has a timeout
    now_due(owner_engine, research, "process_instances", "due_at", iid)
    assert worker.schedule_tick(research.tenant)["timers"] == 1
    dev = person(research, "dev", "developer")
    outcomes = []

    def by_person():
        try:
            outcomes.append(act(research, iid, runtime.end_stage, dev, "done", 2)["stage"])
        except Exception as exc:  # noqa: BLE001
            outcomes.append(getattr(exc, "code", repr(exc)))

    def by_timer():
        outcomes.append(worker.run_once("t", transports={}, schedule=False, tenant=research.tenant)["result"])

    threads = [threading.Thread(target=by_person), threading.Thread(target=by_timer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    moves = research.q("SELECT count(*) FROM process_steps WHERE instance_id=:i AND entry=3", i=iid)
    assert moves == 1, outcomes  # exactly one of them moved entry 2
    assert instance(research, iid)["entry"] == 3


def test_sdlc_runs_end_to_end_through_the_api_and_the_worker(e, fake):  # noqa: F811
    fake.script[:] = [answer(1)]
    base = f"/v1/projects/{e.pid}/process-instances"

    def post(path, body, who):
        r = e.client.post(base + path, json=body, headers=who | {"Idempotency-Key": uuid.uuid4().hex})
        assert r.status_code in (200, 201), r.text
        return r.json()

    from tests.test_documents_integration import member

    po, po2 = member(e, "po", "product_owner"), member(e, "po2", "product_owner")
    tl, tl2 = member(e, "tl", "tech_lead"), member(e, "tl2", "tech_lead")
    dev, rev, rm = (
        member(e, "dev", "developer"),
        member(e, "rev", "reviewer"),
        member(e, "rm", "release_manager"),
    )
    inputs = {"research": {"question": "Which queue is named heron?"}}
    iid = post("", {"process": "sdlc", "title": "Queues", "inputs": inputs}, e.h())["id"]

    def work(who, kind, entry):
        post(f"/{iid}/evidence", {"kind": kind, "ref": f"{kind}-{entry}", "expected_entry": entry}, who)
        return post(f"/{iid}/events", {"outcome": "done", "expected_entry": entry}, who)

    def approve(proposer, voter, entry):  # INPROOM-43: votes name the proposal version they approve
        bound = proposed(e.client, f"{base}/{iid}", entry, proposer)
        return post(f"/{iid}/votes", {"decision": "approve", "expected_entry": entry} | bound, voter)

    assert work(po, "document", 1)["stage"] == "requirements_review"
    assert approve(po, po2, 2)["stage"] == "research"
    drain(e)  # the agent stage, once
    assert len(fake.requests) == 1
    assert work(tl, "document", 4)["stage"] == "plan_review"
    assert approve(tl, tl2, 5)["stage"] == "development"
    assert work(dev, "pull_request", 6)["stage"] == "verification"
    assert work(rev, "test_result", 7)["stage"] == "release_review"
    final = approve(rev, rm, 8)
    assert (final["stage"], final["status"]) == ("released", "completed")
    steps = e.client.get(f"{base}/{iid}", headers=e.h()).json()["steps"]
    assert [s["to_stage"] for s in steps if s["kind"] == "move"] == [
        "requirements_review",
        "research",
        "plan",
        "plan_review",
        "development",
        "verification",
        "release_review",
        "released",
    ]


def test_stlc_runs_end_to_end_with_a_defect_loop(env):
    base = f"/v1/projects/{env.pid}/process-instances"
    from tests.test_documents_integration import member

    qa, qa2, tester, dev = (
        member(env, u, r)
        for u, r in (("qa", "qa_lead"), ("qa2", "qa_lead"), ("t", "tester"), ("d", "developer"))
    )

    def post(path, body, who):
        r = env.client.post(base + path, json=body, headers=who | {"Idempotency-Key": uuid.uuid4().hex})
        assert r.status_code in (200, 201), r.text
        return r.json()

    iid = post("", {"process": "stlc", "title": "RC 1"}, env.h())["id"]

    def work(who, kind, entry, outcome="done"):
        if kind:
            post(f"/{iid}/evidence", {"kind": kind, "ref": f"{kind}-{entry}", "expected_entry": entry}, who)
        return post(f"/{iid}/events", {"outcome": outcome, "expected_entry": entry}, who)["stage"]

    def approve(proposer, voter, entry):  # INPROOM-43: votes name the proposal version they approve
        bound = proposed(env.client, f"{base}/{iid}", entry, proposer)
        return post(f"/{iid}/votes", {"decision": "approve", "expected_entry": entry} | bound, voter)

    assert work(qa, "test_plan", 1) == "test_plan_review"
    assert approve(qa, qa2, 2)["stage"] == "test_design"
    assert work(tester, "document", 3) == "execution"
    assert work(tester, None, 4, "rejected") == "defect_fixing"  # a defect
    assert work(dev, "defect", 5) == "execution"
    assert work(tester, "test_result", 6) == "sign_off"
    final = approve(tester, qa2, 7)
    assert (final["stage"], final["status"]) == ("signed_off", "completed")
