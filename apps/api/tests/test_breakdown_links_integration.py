"""INPROOM-339 (story INPROOM-50 AC 2, 4, 5, 7): after a Jira sync or a publish run, each published node's
link says how its issue compares with what was published. Checking writes neither to Jira nor to a node, a
failed read never looks like a deletion, and INPROOM's own publish never comes back as a difference."""

import json
import uuid

import pytest
from sqlalchemy import text

from app.db import get_engine, tenant_session
from app.sync import queue, worker
from tests import test_breakdown_publish_integration as bp
from tests import test_breakdown_publish_migration_integration as pm
from tests import test_breakdown_tree_integration as bt
from tests.fakes import jira as fj
from tests.test_breakdown_publish_migration_integration import fake, migrated, scan_helpers_mig  # noqa: F401

pytestmark = pytest.mark.integration
env, selected = bt.env, bt.selected


def published(e):
    """The six-item tree in Jira. Returns {title: key}."""
    _, review, po = bp.accepted(e)
    r = bp.publish(e, review, po)
    assert r.status_code == 202, r.text
    bp.drain(e)
    out = bp.run(e, r.json()["id"])
    assert out["status"] == "finished", out
    return {i["title"]: i["jira_key"] for i in out["items"]}


def audited(e):
    return e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='breakdown.link.checked'")


def links(e):
    with get_engine().connect() as conn:
        rows = conn.execute(
            text("SELECT * FROM breakdown_links WHERE tenant_id=:t ORDER BY jira_key"), {"t": e.tenant}
        )
        return {r["jira_key"]: dict(r) for r in rows.mappings()}


def jobs(e, kind="breakdown_links"):
    return e.q("SELECT count(*) FROM sync_jobs WHERE tenant_id=:t AND source_kind=:k", k=kind)


def sync(e, mode="incremental"):
    """What a Jira webhook or the schedule does: sync the project, then whatever that queued."""
    with tenant_session(e.tenant) as conn:
        queue.enqueue(conn, e.tenant, uuid.UUID(str(e.pid)), "jira", uuid.UUID(str(e.sid)), "webhook", mode)
    bp.drain(e)


def nodes_hash(e):
    """Every node as it is read, but for what its link says about Jira."""
    return json.dumps([n | {"link_state": None} for n in bt.tree(e)["nodes"]], sort_keys=True)


def test_publishing_links_every_node_in_sync_and_its_own_webhook_ends_there(selected):
    e = selected
    keys = published(e)
    got = links(e)
    assert set(got) == set(keys.values()) and {x["state"] for x in got.values()} == {"in_sync"}
    assert got[keys["Pay an invoice"]]["live"]["parent"] == keys["Billing portal"]
    assert {n["link_state"] for n in bt.tree(e)["nodes"]} == {"in_sync"}  # what the Breakdown page marks
    sync(e, "full")
    before = jobs(e)
    writes = len(e.jira.writes)
    for _ in range(3):  # repeated webhooks with nothing new in Jira
        sync(e)
    assert jobs(e) == before and len(e.jira.writes) == writes
    assert {x["state"] for x in links(e).values()} == {"in_sync"}


def test_a_human_edit_is_shown_with_both_sides_untouched(selected):
    e = selected
    keys = published(e)
    sync(e, "full")
    before, writes, events = nodes_hash(e), len(e.jira.writes), audited(e)
    key = keys["Pay an invoice"]
    e.jira.edit(key, summary="Pay by card", status={"name": "In Progress"})
    sync(e)
    got = links(e)
    assert got[key]["state"] == "changed" and got[key]["differences"] == ["summary"]
    assert got[key]["live"]["summary"] == "Pay by card" and got[key]["live_status"] == "In Progress"
    assert {x["state"] for k, x in got.items() if k != key} == {"in_sync"}
    assert nodes_hash(e) == before and len(e.jira.writes) == writes
    assert audited(e) == events + 1  # the one issue whose state changed
    e.jira.edit(key, summary="Pay an invoice")  # put back by hand
    sync(e)
    assert links(e)[key]["state"] == "in_sync"


def test_deleted_and_moved_issues_are_flagged_and_never_followed(selected):
    e = selected
    keys = published(e)
    sync(e, "full")
    e.jira.delete(keys["PDF layout"])
    other = next(k for k in e.jira.projects if k != "ABC")
    e.jira.users[fj.VALID_TOKEN].access[other] = {"BROWSE_PROJECTS"}  # so Jira reveals the new key
    new_key = e.jira.move(keys["Card form"], other)
    sync(e, "full")
    got = links(e)
    assert got[keys["PDF layout"]]["state"] == "missing" and got[keys["PDF layout"]]["live"] is None
    moved = got[keys["Card form"]]
    assert moved["jira_key"] == keys["Card form"]  # never followed
    assert moved["state"] == "moved" and moved["moved_to"] == new_key
    e.jira.revoke(fj.VALID_TOKEN, other)  # a project the account cannot see: Jira only says "no such issue"
    sync(e, "full")
    got = links(e)[keys["Card form"]]
    assert got["state"] == "missing" and got["moved_to"] is None


def test_a_secured_issue_keeps_no_value(selected):
    e = selected
    keys = published(e)
    sync(e, "full")
    key = keys["Pay an invoice"]
    e.jira.edit(key, summary="Secret plan", security={"id": "1", "name": "Board only"})
    sync(e)
    got = links(e)[key]
    assert got["state"] == "withheld" and got["live"] is None and "Secret" not in json.dumps(got, default=str)


def test_an_outage_a_rate_limit_and_lost_access_keep_the_last_state(selected):
    e = selected
    keys = published(e)
    sync(e, "full")
    key = keys["Pay an invoice"]
    before = links(e)
    e.jira.edit(key, summary="Pay by card")
    e.jira.fault("GET", f"/issue/{key}", "429", retry_after=120)
    sync(e)
    assert links(e)[key]["checked_at"] == before[key]["checked_at"]
    assert e.q(
        "SELECT run_after > now() + interval '100 seconds' FROM sync_jobs "
        "WHERE tenant_id=:t AND source_kind='breakdown_links' AND status='QUEUED'"
    )
    with get_engine().begin() as conn:
        conn.execute(text("UPDATE sync_jobs SET run_after=now() WHERE tenant_id=:t"), {"t": e.tenant})
    bp.drain(e)
    assert links(e)[key]["state"] == "changed"  # the hint outlived the wait
    # the account loses the whole project: that is not six deletions
    e.jira.revoke(fj.VALID_TOKEN, "ABC")
    state = {k: v["state"] for k, v in links(e).items()}
    with tenant_session(e.tenant) as conn:
        from app.breakdown import links as ln

        assert ln.enqueue_all(conn, e.tenant, uuid.UUID(str(e.pid)))
    bp.drain(e)
    assert {k: v["state"] for k, v in links(e).items()} == state


def test_a_rate_limit_midway_resumes_with_the_issues_not_yet_read(selected):
    e = selected
    keys = sorted(published(e).values())
    sync(e, "full")
    e.jira.fault("GET", f"/issue/{keys[3]}", "429", retry_after=60)
    e.jira.calls.clear()
    sync(e, "full")
    first = [c[1].rsplit("/", 1)[1] for c in e.jira.calls if c[0] == "GET" and "/issue/ABC" in c[1]]
    with get_engine().begin() as conn:
        conn.execute(text("UPDATE sync_jobs SET run_after=now() WHERE tenant_id=:t"), {"t": e.tenant})
    e.jira.calls.clear()
    assert worker.run_once("w", transports={"jira": e.jira.transport()}, schedule=False, tenant=e.tenant)
    rest = [c[1].rsplit("/", 1)[1] for c in e.jira.calls if c[0] == "GET" and "/issue/ABC" in c[1]]
    assert first == keys[:4] and rest == keys[3:]  # the three already read are not read again


def test_a_reused_issue_is_tracked_by_parent_type_and_existence_only(migrated):  # noqa: F811
    e = migrated
    review, po, epic_key, story_key = pm.migration_accepted(e)
    r = bp.publish(e, review, po)
    assert r.status_code == 202, r.text
    bp.drain(e)
    got = links(e)
    assert got[epic_key]["state"] == got[story_key]["state"] == "in_sync"
    e.jira.edit(epic_key, summary="Not INPROOM's field")
    e.jira.edit(story_key, summary="Edited after the update")
    with tenant_session(e.tenant) as conn:
        from app.breakdown import links as ln

        ln.enqueue_all(conn, e.tenant, uuid.UUID(str(e.pid)))
    bp.drain(e)
    got = links(e)
    assert got[epic_key]["state"] == "in_sync" and got[story_key]["differences"] == ["summary"]


def test_decisions_are_append_only_and_both_tables_are_tenant_isolated(selected):
    e = selected
    published(e)
    with tenant_session(uuid.uuid4()) as conn:
        assert conn.execute(text("SELECT count(*) FROM breakdown_links")).scalar() == 0
    for sql in ("UPDATE breakdown_link_decisions SET reason='x'", "DELETE FROM breakdown_link_decisions"):
        with pytest.raises(Exception, match="permission denied"), tenant_session(e.tenant) as conn:
            conn.execute(text(sql))
