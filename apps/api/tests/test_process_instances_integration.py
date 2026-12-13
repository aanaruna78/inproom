"""INPROOM-279 (story INPROOM-42 AC 1, 3, 7): process instances move only through the engine, one move per
stage entry, with a journal that never changes."""

import threading
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError

from app.api_errors import ApiError
from app.auth import Principal
from app.authz.guard import Forbidden
from app.db import tenant_session
from app.db_schema import projects, sync_jobs
from app.processes import runtime
from tests import test_confluence_sources_integration as conf
from tests.test_documents_integration import member
from tests.test_process_definitions_integration import publish, source
from tests.test_process_pins_integration import put

pytestmark = pytest.mark.integration
env = conf.env
QUESTION = {"research": {"question": "What does the login flow need?"}}


def person(e, user, role=None):
    if role:
        member(e, user, role)
    return runtime.Actor(Principal(user_id=user, tenant_id=e.tenant), frozenset({role} if role else ()))


def admin(e):
    return runtime.Actor(Principal(user_id="alice", tenant_id=e.tenant, roles=frozenset({"tenant_admin"})))


def start(e, key="sdlc", inputs=None, title="Login"):
    with tenant_session(e.tenant) as conn:
        project = dict(conn.execute(select(projects).where(projects.c.id == e.pid)).mappings().one())
        return runtime.start(conn, admin(e), project, key, title, QUESTION if inputs is None else inputs)


def act(e, iid, fn, *args, **kwargs):
    """Run one runtime call on the locked instance, in its own transaction, as the API will."""
    with tenant_session(e.tenant) as conn:
        row = runtime.load(conn, uuid.UUID(e.pid), iid, lock=True)
        return fn(conn, *args[:1], row, *args[1:], **kwargs)


def propose(e, iid, who, entry, summary="the plan"):
    """Submit a proposal to the approval stage (INPROOM-285); returns what a vote names (INPROOM-286)."""
    from app.processes import proposals

    with tenant_session(e.tenant) as conn:
        row = runtime.load(conn, uuid.UUID(e.pid), iid, lock=True)
        p, _ = proposals.submit(
            conn,
            who,
            row,
            summary=summary,
            body={"s": summary},
            target=None,
            source_ids=[],
            expected_entry=entry,
        )
    return {"proposal_version": p["version"], "proposal_sha256": p["sha256"]}


def refused(e, iid, fn, *args, **kwargs):
    with pytest.raises((ApiError, Forbidden)) as caught:
        act(e, iid, fn, *args, **kwargs)
    return getattr(caught.value, "code", None)


def test_sdlc_moves_by_people_and_votes_and_queues_its_agent_stage(env):
    row = start(env)
    iid = row["id"]
    assert (row["process_key"], row["process_version"], row["stage"], row["entry"], row["status"]) == (
        "sdlc",
        1,
        "requirements",
        1,
        "active",
    )
    po, po2, dev = (
        person(env, "po", "product_owner"),
        person(env, "po2", "product_owner"),
        person(env, "d", "developer"),
    )
    assert refused(env, iid, runtime.end_stage, dev, "done", 1) == "PROCESS_ACTOR_NOT_ALLOWED"
    assert refused(env, iid, runtime.end_stage, po, "done", 1) == "PROCESS_EVIDENCE_MISSING"
    act(env, iid, runtime.add_evidence, po, "document", "confluence:ENG/123", 1)
    act(env, iid, runtime.add_evidence, po, "document", "confluence:ENG/123", 1)  # the same again: no change
    assert refused(env, iid, runtime.add_evidence, po, "vibes", "x", 1) == "PROCESS_EVIDENCE_INVALID"
    row = act(env, iid, runtime.end_stage, po, "done", 1)
    assert (row["stage"], row["entry"], row["proposer"]) == ("requirements_review", 2, "po")
    assert row["due_at"] is not None  # the approval stage has a timeout
    assert refused(env, iid, runtime.end_stage, po, "done", 2) == "PROCESS_OUTCOME_INVALID"  # votes move it
    assert refused(env, iid, runtime.vote, po2, "approve", 2) == "PROPOSAL_REQUIRED"
    v1 = propose(env, iid, po, 2)
    assert refused(env, iid, runtime.vote, po, "approve", 2, **v1) == "SELF_APPROVAL_FORBIDDEN"
    assert refused(env, iid, runtime.vote, dev, "approve", 2, **v1) == "FORBIDDEN"
    row = act(env, iid, runtime.vote, po2, "approve", 2, **v1)
    assert (row["stage"], row["entry"], row["status"]) == ("research", 3, "active")
    with tenant_session(env.tenant) as conn:
        steps = runtime.journal(conn, iid)
        job = conn.execute(select(sync_jobs).where(sync_jobs.c.source_id == iid)).mappings().one()
    assert [(s["kind"], s["to_stage"], s["outcome"], s["actor"]) for s in steps] == [
        ("start", "requirements", None, "alice"),
        ("move", "requirements_review", "done", "po"),
        ("move", "research", "approved", "po2"),
    ]
    assert steps[1]["evidence"] == [{"kind": "document", "ref": "confluence:ENG/123"}]
    assert (job["source_kind"], job["status"], job["hints"]) == ("process", "QUEUED", {"entry": 3})
    audits = "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action LIKE :a AND outcome=:o"
    assert (
        env.q(audits, a="process.%", o="SUCCESS") == 6
    )  # started, evidence (once), proposed, 2 moves, a vote
    assert env.events("process.advanced") == 2
    assert env.q(audits, a="approval.decide", o="DENIED") == 2
    assert env.q(audits, a="process.execute", o="DENIED") == 1


def test_inputs_and_pins_are_checked_at_start(env):
    with pytest.raises(ApiError) as caught:
        start(env, inputs={"research": {}, "nope": {"x": 1}})
    assert caught.value.code == "PROCESS_INPUT_INVALID"
    assert {e["path"] for e in caught.value.extra["errors"]} == {"inputs.nope", "inputs.research.question"}
    with pytest.raises(ApiError) as caught:
        start(env, key="acme-delivery")
    assert caught.value.code == "PROCESS_NOT_PINNED"
    assert env.q("SELECT count(*) FROM process_instances WHERE tenant_id=:t") == 0


def test_votes_count_distinct_approvals_and_one_rejection_sends_it_back(env):
    assert publish(env, source()).status_code == 201  # work -> check (plan, 2 approvers) -> finished
    assert put(env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 1}).status_code == 200
    iid = start(env, key="acme-delivery", inputs={})["id"]
    dev, tl, tl2 = (
        person(env, "d", "developer"),
        person(env, "tl", "tech_lead"),
        person(env, "tl2", "tech_lead"),
    )
    act(env, iid, runtime.add_evidence, dev, "document", "doc-1", 1)
    act(env, iid, runtime.end_stage, dev, "done", 1)
    v1 = propose(env, iid, dev, 2)
    row = act(env, iid, runtime.vote, tl, "approve", 2, "fine", **v1)
    assert (row["stage"], row["entry"]) == ("check", 2)  # one of two approvals
    assert refused(env, iid, runtime.vote, tl, "approve", 2, **v1) == "PROCESS_VOTE_DUPLICATE"
    row = act(env, iid, runtime.vote, tl2, "reject", 2, **v1)
    assert (row["stage"], row["entry"]) == ("work", 3)
    act(env, iid, runtime.add_evidence, dev, "document", "doc-2", 3)
    act(env, iid, runtime.end_stage, dev, "done", 3)
    v2 = propose(env, iid, dev, 4)  # a new entry: earlier proposals and votes do not count
    act(env, iid, runtime.vote, tl, "approve", 4, **v2)
    row = act(env, iid, runtime.vote, tl2, "approve", 4, **v2)
    assert (row["stage"], row["status"], row["due_at"]) == ("finished", "completed", None)
    assert row["finished_at"] is not None
    assert refused(env, iid, runtime.end_stage, dev, "done", 5) == "PROCESS_NOT_ACTIVE"
    assert refused(env, iid, runtime.end_stage, dev, "timeout", None) == "PROCESS_NOT_ACTIVE"


def test_two_moves_on_one_entry_cannot_both_succeed(env):
    iid = start(env)["id"]
    po = person(env, "po", "product_owner")
    act(env, iid, runtime.add_evidence, po, "document", "d", 1)
    assert refused(env, iid, runtime.end_stage, po, "done", 7) == "PROCESS_STATE_CHANGED"
    results = []

    def go():
        try:
            results.append(act(env, iid, runtime.end_stage, po, "done", 1)["entry"])
        except ApiError as exc:
            results.append(exc.code)

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results, key=str) == [2, "PROCESS_STATE_CHANGED"]
    assert env.q("SELECT count(*) FROM process_steps WHERE tenant_id=:t AND kind='move'") == 1


def test_holds_stop_moves_until_resumed_and_unknown_effects_need_settling(env):
    iid = start(env)["id"]
    po, boss = person(env, "po", "product_owner"), admin(env)
    act(env, iid, runtime.add_evidence, po, "document", "d", 1)
    act(env, iid, runtime.hold, boss, runtime.HELD_BY_ADMIN, "waiting for legal")
    assert refused(env, iid, runtime.end_stage, po, "done", 1) == "PROCESS_NOT_ACTIVE"
    assert refused(env, iid, runtime.hold, boss, runtime.HELD_BY_ADMIN, "again") == "PROCESS_NOT_ACTIVE"
    row = act(env, iid, runtime.resume, boss, "legal agreed")
    assert (row["status"], row["hold"], row["entry"]) == ("active", None, 1)
    act(env, iid, runtime.hold, runtime.system_actor(env.tenant), runtime.EFFECT_UNKNOWN, "model call lost")
    assert refused(env, iid, runtime.resume, boss, "try") == runtime.EFFECT_UNKNOWN
    row = act(env, iid, runtime.cancel, boss, "not needed")
    assert (row["status"], row["hold"]) == ("cancelled", None)
    assert refused(env, iid, runtime.resume, boss, "x") == "PROCESS_NOT_HELD"
    with tenant_session(env.tenant) as conn:
        kinds = [s["kind"] for s in runtime.journal(conn, iid)]
    assert kinds == ["start", "hold", "resume", "hold", "cancel"]


def test_another_project_cannot_reach_the_instance_and_the_journal_never_changes(env):
    iid = start(env)["id"]
    with pytest.raises(ApiError) as caught, tenant_session(env.tenant) as conn:
        runtime.load(conn, uuid.uuid4(), iid)
    assert caught.value.code == "PROCESS_INSTANCE_NOT_FOUND"
    with pytest.raises(ApiError), tenant_session(uuid.uuid4()) as conn:  # another tenant: RLS hides it
        runtime.load(conn, uuid.UUID(env.pid), iid)
    act(env, iid, runtime.add_evidence, person(env, "po", "product_owner"), "document", "d", 1)
    for statement in (
        "UPDATE process_steps SET actor='x'",
        "DELETE FROM process_steps",
        "UPDATE process_evidence SET ref='x'",
        "DELETE FROM process_votes",
        "DELETE FROM process_instances",
    ):
        with pytest.raises(ProgrammingError, match="permission denied"), tenant_session(env.tenant) as conn:
            conn.execute(text(statement))
