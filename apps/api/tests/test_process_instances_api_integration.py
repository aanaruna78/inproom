"""INPROOM-281 (story INPROOM-42 AC 1, 6, 7): the process instance API. The stage's roles decide who acts on
it (agreed 2026-12-05); project admins hold, resume, cancel, settle and migrate."""

import uuid

import pytest
import yaml

from app.db import tenant_session
from app.processes import runtime
from tests import test_confluence_sources_integration as conf
from tests.approval_helpers import proposed
from tests.test_documents_integration import member
from tests.test_process_definitions_integration import publish, source, v2
from tests.test_process_pins_integration import put

pytestmark = pytest.mark.integration
env = conf.env


def url(e, *parts):
    return "/".join([f"/v1/projects/{e.pid}/process-instances", *[str(p) for p in parts]])


def post(e, path, body, headers=None, key=None):
    h = (headers or e.h()) | {"Idempotency-Key": key or uuid.uuid4().hex}
    return e.client.post(path, json=body, headers=h)


@pytest.fixture
def acme(env):
    assert (
        publish(env, source()).status_code == 201
    )  # work (developer, document) -> check (plan, 2) -> finished
    assert put(env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 1}).status_code == 200
    return env


def start(e, title="Login", key=None, headers=None):
    r = post(e, url(e), {"process": "acme-delivery", "title": title}, headers, key)
    assert r.status_code == 201, r.text
    return r.json()


def test_people_run_an_instance_to_the_end_by_the_stage_roles(acme):
    e = acme
    first = start(e, key="start-1")
    again = post(e, url(e), {"process": "acme-delivery", "title": "Login"}, key="start-1")
    assert (again.status_code, again.json()) == (201, first)  # a replay: one instance
    iid = first["id"]
    assert (first["process"], first["stage"], first["entry"], first["status"]) == (
        "acme-delivery@1",
        "work",
        1,
        "active",
    )
    dev, viewer = member(e, "dev", "developer"), member(e, "v", "viewer")
    tl, tl2 = member(e, "tl", "tech_lead"), member(e, "tl2", "tech_lead")
    denied = post(e, url(e, iid, "evidence"), {"kind": "document", "ref": "d"}, viewer)
    assert (denied.status_code, denied.json()["code"]) == (403, "PROCESS_ACTOR_NOT_ALLOWED")
    assert (
        post(
            e, url(e, iid, "evidence"), {"kind": "document", "ref": "spec", "expected_entry": 1}, dev
        ).status_code
        == 200
    )
    assert post(e, url(e, iid, "events"), {"outcome": "done", "expected_entry": 1}, tl).json()["code"] == (
        "PROCESS_ACTOR_NOT_ALLOWED"
    )
    stale = post(e, url(e, iid, "events"), {"outcome": "done", "expected_entry": 9}, dev)
    assert (stale.status_code, stale.json()["code"]) == (409, "PROCESS_STATE_CHANGED")
    moved = post(e, url(e, iid, "events"), {"outcome": "done", "expected_entry": 1}, dev)
    assert (moved.status_code, moved.json()["stage"]) == (200, "check")
    v1 = proposed(e.client, url(e, iid), 2, dev)  # INPROOM-43: votes name the version they approve
    approve = {"decision": "approve", "expected_entry": 2} | v1
    assert post(e, url(e, iid, "votes"), approve, viewer).status_code == 403
    assert post(e, url(e, iid, "votes"), approve, tl).json()["entry"] == 2
    done = post(e, url(e, iid, "votes"), approve | {"comment": "ok"}, tl2)
    assert (done.json()["stage"], done.json()["status"]) == ("finished", "completed")
    detail = e.client.get(url(e, iid), headers=viewer).json()
    assert [(s["kind"], s["to_stage"]) for s in detail["steps"]] == [
        ("start", "work"),
        ("move", "check"),
        ("move", "finished"),
    ]
    assert detail["steps"][1]["evidence"] == [{"kind": "document", "ref": "spec"}]
    listed = e.client.get(url(e) + "?status=completed&process=acme-delivery", headers=viewer).json()
    assert [i["id"] for i in listed["items"]] == [iid] and listed["next_cursor"] is None
    no_key = e.client.post(url(e, iid, "events"), json={"outcome": "done", "expected_entry": 3}, headers=dev)
    assert (no_key.status_code, no_key.json()["code"]) == (400, "IDEMPOTENCY_KEY_REQUIRED")
    assert (
        post(e, url(e), {"process": "acme-delivery", "title": "x"}, viewer).status_code == 403
    )  # process.execute
    other = e.client.get(f"/v1/projects/{uuid.uuid4()}/process-instances/{iid}", headers=e.h())
    assert other.status_code == 404
    assert e.client.get(url(e, uuid.uuid4()), headers=e.h()).json()["code"] == "PROCESS_INSTANCE_NOT_FOUND"


def test_project_admins_hold_resume_cancel_and_settle(acme):
    e = acme
    iid = start(e)["id"]
    dev = member(e, "dev", "developer")
    assert post(e, url(e, iid, "hold"), {"reason": "x"}, dev).status_code == 403
    held = post(e, url(e, iid, "hold"), {"reason": "legal review"})
    assert (held.json()["status"], held.json()["hold"]["code"]) == ("held", runtime.HELD_BY_ADMIN)
    nothing = post(e, url(e, iid, "settle"), {"decision": "fail", "reason": "x"})
    assert (nothing.status_code, nothing.json()["code"]) == (409, "PROCESS_NOTHING_TO_SETTLE")
    assert post(e, url(e, iid, "resume"), {"reason": "done"}).json()["status"] == "active"
    assert post(e, url(e, iid, "cancel"), {"reason": "not needed"}).json()["status"] == "cancelled"
    final = post(e, url(e, iid, "resume"), {"reason": "again"})
    assert (final.status_code, final.json()["code"]) == (409, "PROCESS_NOT_HELD")
    actions = "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action = ANY(:a)"
    assert e.q(actions, a=["process.held", "process.resumed", "process.cancelled"]) == 3


def test_running_instances_move_to_a_new_version_only_when_an_admin_migrates_them(acme):
    e = acme
    at_work, at_check, unknown = (start(e, t)["id"] for t in ("work", "check", "unknown"))
    dev, tl = member(e, "dev", "developer"), member(e, "tl", "tech_lead")
    post(e, url(e, at_check, "evidence"), {"kind": "document", "ref": "d"}, dev)
    post(e, url(e, at_check, "events"), {"outcome": "done", "expected_entry": 1}, dev)
    with tenant_session(e.tenant) as conn:
        row = runtime.load(conn, uuid.UUID(e.pid), unknown, lock=True)
        runtime.hold(conn, runtime.system_actor(e.tenant), row, runtime.EFFECT_UNKNOWN, "lost")
    newer = yaml.safe_load(v2({"work": "draft"}))
    newer["start"] = "draft"
    newer["stages"][0]["id"] = "draft"
    for t in newer["transitions"]:
        t.update({k: "draft" for k in ("from", "to") if t[k] == "work"})
    assert publish(e, yaml.safe_dump(newer)).status_code == 201
    assert put(e, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 2}).status_code == 200
    assert (
        e.client.get(url(e, at_work), headers=e.h()).json()["process"] == "acme-delivery@1"
    )  # not on its own
    ghost = uuid.uuid4()
    assert post(e, url(e, "migrate"), {"process": "acme-delivery", "all": True}, tl).status_code == 403
    r = post(
        e,
        url(e, "migrate"),
        {"process": "acme-delivery", "instance_ids": [at_work, at_check, unknown, str(ghost)]},
    )
    assert r.status_code == 200, r.text
    results = {x["id"]: (x["result"], x["stage"]) for x in r.json()}
    assert results == {
        at_work: ("migrated", "draft"),
        at_check: ("migrated", "check"),
        unknown: ("refused", None),
        str(ghost): ("not_found", None),
    }
    moved = e.client.get(url(e, at_work), headers=e.h()).json()
    assert (moved["process"], moved["stage"], moved["entry"]) == ("acme-delivery@2", "draft", 2)
    assert moved["steps"][-1]["kind"] == "migrate" and moved["steps"][-1]["detail"]["from_stage"] == "work"
    again = post(e, url(e, "migrate"), {"process": "acme-delivery", "all": True}).json()
    assert {x["id"]: x["result"] for x in again} == {
        at_work: "unchanged",
        at_check: "unchanged",
        unknown: "refused",
    }
    assert post(e, url(e, "migrate"), {"process": "nope", "all": True}).json()["code"] == "PROCESS_NOT_PINNED"
    assert post(e, url(e, "migrate"), {"process": "acme-delivery"}).status_code == 422  # ids or all
