"""INPROOM-332 (story INPROOM-49 AC 3, 4, 5, 6, 8): every failure while publishing leaves a state that can be
recovered, with a reason. Nothing is written twice; nothing a person edited in Jira is overwritten. Against
the fake Jira with faults: a failure midway, rate limits and 5xx, unknown results (lookup, hold, settle), a
crash between send and record, a stale approval mid-run, concurrent requests, duplicate webhooks, MIGRATION
conflicts and moved or deleted issues, and the evidence of each item."""

import hashlib
import hmac
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.config import get_settings
from app.db import get_engine
from tests import test_breakdown_publish_integration as bp
from tests import test_breakdown_review_decisions_integration as d
from tests import test_breakdown_tree_integration as bt
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration
env, selected = bt.env, bt.selected


def due_now(e):
    """Test clock: waiting items and queued jobs are due now."""
    with get_engine().begin() as conn:
        conn.execute(
            text(
                "UPDATE breakdown_publish_items SET retry_at = now() WHERE tenant_id=:t AND state='waiting'"
            ),
            {"t": e.tenant},
        )
        conn.execute(
            text("UPDATE sync_jobs SET run_after = now() WHERE tenant_id=:t AND status='QUEUED'"),
            {"t": e.tenant},
        )


def started(e, **body):
    nodes, review, po = bp.accepted(e)
    r = bp.publish(e, review, po, **body)
    assert r.status_code == 202, r.text
    return nodes, review, po, r.json()["id"]


def states(e, run_id):
    return [(i["state"], i["code"]) for i in bp.run(e, run_id)["items"]]


def settle(e, run_id, ref, headers=None, key=None, **body):
    h = (headers or e.h()) | {"Idempotency-Key": key or str(uuid.uuid4())}
    return e.client.post(
        f"{bt.base(e)}/publish/{run_id}/items/{ref}/settle", json={"reason": "checked Jira"} | body, headers=h
    )


def test_a_failure_midway_resumes_at_the_failed_item_and_never_re_creates_the_rest(selected):
    e = selected
    e.jira.fault("POST", "/issue", "400", after=2)  # the third create (the first Subtask) is refused
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "finished_with_failures"
    assert [i["state"] for i in out["items"]] == ["done", "done", "failed", "done", "done", "done"]
    assert len(e.jira.created()) == 5
    failed = out["items"][2]
    assert failed["code"] == "JIRA_FIELD_INVALID" and failed["reason"]
    # the cause is fixed in Jira: resume sends only the failed item, as a new write
    r = bp.publish(e, review, po)
    assert r.status_code == 202 and r.json()["id"] == run_id, r.text
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "finished" and len(e.jira.created()) == 6
    assert out["items"][2]["state"] == "done" and out["items"][2]["attempts"] == 1
    keys = [w["key"] for w in e.jira.created()]
    assert len(set(keys)) == 6
    assert e.q("SELECT count(*) FROM process_effects WHERE tenant_id=:t AND key LIKE '%~2'") == 1


def test_rate_limits_and_5xx_wait_in_the_run_and_never_sleep_in_the_worker(selected):
    e = selected
    e.jira.fault("POST", "/issue", "429", retry_after=120, after=1)  # the first Story
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "waiting", out
    waiting = out["items"][1]
    assert waiting["state"] == "waiting" and waiting["attempts"] == 1
    retry_at = datetime.fromisoformat(waiting["retry_at"])
    assert timedelta(seconds=100) < retry_at - datetime.now(UTC) <= timedelta(seconds=121)
    # the job is queued for then, not sleeping
    assert e.q(
        "SELECT run_after > now() + interval '100 seconds' FROM sync_jobs "
        "WHERE tenant_id=:t AND source_kind='breakdown_publish' AND status='QUEUED'"
    )
    # INPROOM-336: one Jira project, one rate limit: the whole run waits, its sibling subtree too
    assert [i["state"] for i in out["items"]] == ["done", "waiting"] + ["pending"] * 4
    assert len(e.jira.created()) == 1
    due_now(e)
    bp.drain(e)
    assert bp.run(e, run_id)["status"] == "finished" and len(e.jira.created()) == 6


def test_five_unavailable_answers_fail_the_item_and_a_resume_sends_it(selected):
    e = selected
    e.jira.fault("POST", "/issue", "503", times=6)
    nodes, review, po, run_id = started(e)
    for n in range(1, 6):
        bp.drain(e)
        out = bp.run(e, run_id)
        assert out["items"][0]["state"] == "waiting" and out["items"][0]["attempts"] == n, out["items"][0]
        due_now(e)
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "finished_with_failures"
    assert (out["items"][0]["state"], out["items"][0]["code"]) == ("failed", "JIRA_UNAVAILABLE")
    assert {i["state"] for i in out["items"][1:]} == {"blocked"}
    assert e.jira.created() == []
    assert bp.publish(e, review, po).status_code == 202
    bp.drain(e)  # the sixth 503: waiting again, a fresh count
    assert bp.run(e, run_id)["items"][0]["attempts"] == 1
    due_now(e)
    bp.drain(e)
    assert bp.run(e, run_id)["status"] == "finished" and len(e.jira.created()) == 6


def test_an_unknown_create_is_looked_up_and_never_duplicated(selected):
    e = selected
    e.jira.fault("POST", "/issue", "apply_then_timeout", after=1)
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "finished" and len(e.jira.created()) == 6, out
    assert (
        e.q(
            "SELECT count(*) FROM process_effects WHERE tenant_id=:t "
            "AND result->>'found_by_lookup' = 'true'"
        )
        == 1
    )


def test_an_unknown_create_not_in_jira_holds_and_settling_not_sent_creates_it_once(selected):
    e = selected
    e.jira.fault("POST", "/issue", "timeout", after=1)  # never applied: the lookup finds nothing
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "held" and out["items"][1]["state"] == "held", out
    assert len(e.jira.created()) == 1
    ref = out["items"][1]["ref"]
    # only project admins settle; a product owner may not
    assert settle(e, run_id, ref, po, outcome="not_sent").status_code == 403
    # publishing again is refused while held
    r = bp.publish(e, review, po)
    assert {c["check"]: c["ok"] for c in r.json()["checks"]}["process"] is False
    # found with a key that is not this item is refused
    wrong = settle(e, run_id, ref, outcome="found", jira_key=e.jira.created()[0]["key"])
    assert (wrong.status_code, wrong.json()["code"]) == (409, "SETTLE_KEY_MISMATCH"), wrong.text
    # the same issue type, but another item's summary: the sibling Story
    sibling = next(
        i["key"]
        for i in e.jira.projects["ABC"].issues
        if i["fields"]["issuetype"]["id"] == "10001" and i["fields"]["summary"] != "Pay an invoice"
    )
    same_type = settle(e, run_id, ref, outcome="found", jira_key=sibling)
    assert (same_type.status_code, same_type.json()["code"]) == (409, "SETTLE_KEY_MISMATCH"), same_type.text
    assert "summary" in same_type.json()["detail"]
    missing = settle(e, run_id, ref, outcome="found", jira_key="ABC-999")
    assert (missing.status_code, missing.json()["code"]) == (409, "SETTLE_KEY_MISMATCH")
    key = str(uuid.uuid4())
    ok = settle(e, run_id, ref, outcome="not_sent", key=key)
    assert ok.status_code == 200 and ok.json()["status"] == "running", ok.text
    assert settle(e, run_id, ref, outcome="not_sent", key=key).json() == ok.json()  # a retry answers the same
    again = settle(e, run_id, ref, outcome="not_sent")
    assert (again.status_code, again.json()["code"]) == (409, "PUBLISH_NOTHING_TO_SETTLE")
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "finished" and len(e.jira.created()) == 6
    assert len({w["key"] for w in e.jira.created()}) == 6
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='breakdown.publish.settled'")
        == 1
    )


def test_an_unknown_create_that_jira_has_is_settled_as_found(selected):
    e = selected
    e.jira.fault("POST", "/issue", "apply_then_timeout", after=1)
    e.jira.fail_searches_from = 0  # the lookup cannot search: unknown, held
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "held", out
    e.jira.fail_searches_from = None
    ref, created = out["items"][1]["ref"], e.jira.created()[1]["key"]
    ok = settle(e, run_id, ref, outcome="found", jira_key=created)
    assert ok.status_code == 200, ok.text
    item = next(i for i in ok.json()["items"] if i["ref"] == ref)
    assert (item["state"], item["jira_key"]) == ("done", created)
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "finished" and len(e.jira.created()) == 6
    # its children were created under the settled key
    child = next(w for w in e.jira.created() if (w["fields"].get("parent") or {}).get("key") == created)
    assert child


def test_a_crash_between_send_and_record_never_sends_twice(selected, monkeypatch):
    from app.tools import broker

    e = selected
    real = broker._finish
    calls = {"n": 0}

    def crash_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("worker killed")
        return real(*args, **kwargs)

    monkeypatch.setattr(broker, "_finish", crash_once)
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    story = e.jira.created()[1]["key"]  # the first Story was sent; its result never recorded
    assert e.q("SELECT count(*) FROM process_effects WHERE tenant_id=:t AND status='started'") == 1

    def subtree_sent():  # the Story and its Subtasks, as Jira has them
        return [
            w for w in e.jira.created() if w["key"] == story or w["fields"].get("parent") == {"key": story}
        ]

    # restarted: the write is in flight for a while, then its sender is known to have stopped
    assert bp.publish(e, review, po).status_code == 202
    due_now(e)  # the crashed job's retry, and the resume, are due
    bp.drain(e)
    assert bp.run(e, run_id)["items"][1]["state"] == "waiting"
    with get_engine().begin() as conn:
        conn.execute(
            text("UPDATE process_effects SET sent_at = now() - interval '1 hour' WHERE tenant_id=:t"),
            {"t": e.tenant},
        )
    due_now(e)
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "held" and out["items"][1]["state"] == "held", out
    assert [w["key"] for w in subtree_sent()] == [story]  # never sent again, its children not yet
    assert settle(e, run_id, out["items"][1]["ref"], outcome="found", jira_key=story).status_code == 200
    bp.drain(e)
    assert bp.run(e, run_id)["status"] == "finished" and len(e.jira.created()) == 6
    assert len(subtree_sent()) == 3 and len({w["key"] for w in e.jira.created()}) == 6


def test_an_approval_that_goes_stale_mid_run_stops_it_and_done_items_stay_done(selected):
    e = selected
    e.jira.fault("POST", "/issue", "429", retry_after=60, after=1)
    nodes, review, _ = bp.accepted(e)
    r = bp.publish(e, review, e.h())  # the project admin publishes; the product owner approved
    run_id = r.json()["id"]
    bp.drain(e)
    assert bp.run(e, run_id)["status"] == "waiting"
    # the approver loses the product owner role: the approval no longer counts
    member(e, "paula", "viewer")
    due_now(e)
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "stopped" and out["error"]["code"] == "APPROVAL_STALE", out
    assert [i["state"] for i in out["items"]] == ["done", "waiting"] + ["pending"] * 4
    assert len(e.jira.created()) == 1  # done items stay done; the rest were never sent (the run waited)


def test_a_publisher_who_loses_the_right_stops_the_run(selected):
    e = selected
    e.jira.fault("POST", "/issue", "429", retry_after=60, after=1)
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    member(e, "paula", "developer")
    due_now(e)
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "stopped" and out["error"]["code"] == "ACCESS_REVOKED", out
    assert len(e.jira.created()) == 1


def test_concurrent_publish_requests_make_one_run_and_a_retry_answers_the_same(selected):
    e = selected
    nodes, review, po = bp.accepted(e)
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda _: bp.publish(e, review, po), range(4)))
    assert all(a.status_code in (202, 409) for a in answers), [a.text for a in answers]
    assert len({a.json()["id"] for a in answers if a.status_code == 202}) == 1
    assert e.q("SELECT count(*) FROM breakdown_publish_runs WHERE tenant_id=:t") == 1
    key = str(uuid.uuid4())
    first = bp.publish(e, review, po, key=key)
    assert bp.publish(e, review, po, key=key).json() == first.json()
    bp.drain(e)
    assert len(e.jira.created()) == 6


def test_a_submission_while_publishing_is_refused(selected):
    e = selected
    e.jira.fault("POST", "/issue", "429", retry_after=60)
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    r = e.client.post(f"{bt.base(e)}/reviews", headers=member(e, "dave", "developer"))
    assert (r.status_code, r.json()["code"]) == (409, "PUBLISH_IN_PROGRESS"), r.text


def test_duplicate_webhooks_for_published_issues_ingest_each_once(selected, monkeypatch):
    e = selected
    monkeypatch.setenv("INPROOM_PUBLIC_URL", "https://inproom.example.com")
    get_settings.cache_clear()
    hook = e.client.post(f"/v1/connections/{e.cid}/webhook-secret", headers=e.h()).json()
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    before = bp.run(e, run_id)
    key = e.jira.created()[0]["key"]
    _, issue = e.jira.find(key)
    payload = {
        "webhookEvent": "jira:issue_created",
        "issue": {"id": issue["id"], "key": key, "fields": {"project": {"id": "10100"}}},
    }
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(hook["secret"].encode(), body, hashlib.sha256).hexdigest()
    for delivery in ("d-1", "d-1", "d-2"):
        r = e.client.post(
            hook["path"],
            content=body,
            headers={
                "content-type": "application/json",
                "x-hub-signature": sig,
                "x-atlassian-webhook-identifier": delivery,
            },
        )
        assert r.status_code in (200, 202), r.text
    bp.drain(e)
    jira_objects = "FROM source_objects WHERE tenant_id=:t AND source_kind='jira'"
    assert e.q(f"SELECT count(*) {jira_objects} AND external_id IN (:i, :k)", i=str(issue["id"]), k=key) == 1
    assert e.q(f"SELECT count(*) - count(DISTINCT external_id) {jira_objects}") == 0
    assert e.q("SELECT count(*) FROM webhook_deliveries WHERE tenant_id=:t") == 2  # d-1 once, d-2
    after = bp.run(e, run_id)
    assert after["items"] == before["items"] and after["version"] == before["version"]
    assert len(e.jira.created()) == 6


def test_every_item_has_one_evidence_chain_that_verifies(selected):
    e = selected
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    chains = e.client.get(f"/v1/projects/{e.pid}/evidence", headers=e.h()).json()["items"]
    writes = [c for c in chains if c["tool"] == "jira.write"]
    assert len(writes) == 6
    for c in writes:
        chain = e.client.get(f"/v1/projects/{e.pid}/evidence/{c['chain']}", headers=e.h()).json()
        assert chain["integrity"]["ok"] is True, chain["integrity"]
        kinds = [r["kind"] for r in chain["records"]]
        assert kinds[-1] == "result" and len(kinds) >= 2, kinds


def test_a_later_approval_never_creates_again_what_an_earlier_run_published(selected):
    """INPROOM-334: a later review reuses the published issues, updates an edited one with only its changed
    fields, and creates only what is new, under the real parent keys."""
    e = selected
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    first = bp.run(e, run_id)
    assert first["status"] == "finished" and len(e.jira.created()) == 6
    keys = {i["ref"]: i["jira_key"] for i in first["items"]}
    epic = nodes[0]
    assert bt.add(e, "story", epic["id"], title="Refund an invoice").status_code == 201
    story = next(n for n in bt.tree(e)["nodes"] if n["ref"] == first["items"][1]["ref"])
    assert bt.edit(e, story["id"], story["version"], title=story["title"] + " (v2)").status_code == 200
    dev = member(e, "dave", "developer")
    sub = e.client.post(f"{bt.base(e)}/reviews", headers=dev)
    assert sub.status_code == 201, sub.text
    actions = {i["ref"]: i["action"] for i in sub.json()["items"]}
    assert actions[story["ref"]] == "update" and actions[epic["ref"]] == "reuse"
    assert sorted(actions.values()).count("create") == 1 and sorted(actions.values()).count("reuse") == 5
    update = next(i for i in sub.json()["items"] if i["action"] == "update")
    assert update["key"] == keys[story["ref"]] and set(update["fields"]) == {"summary"}
    assert update["fields"]["summary"]["current"] == story["title"]  # the published value
    new = next(i for i in sub.json()["items"] if i["action"] == "create")
    assert new["fields"]["parent"] == {"key": keys[epic["ref"]]}
    ok = d.decide(e, sub.json(), "accept", po)
    assert ok.status_code == 200, ok.text
    r = bp.publish(e, ok.json(), po)
    assert r.status_code == 202, r.text
    bp.drain(e)
    out = bp.run(e, r.json()["id"])
    assert out["status"] == "finished", out
    created = e.jira.created()
    assert len(created) == 7 and created[-1]["fields"]["parent"] == {"key": keys[epic["ref"]]}
    puts = [w for w in e.jira.writes if w["method"] == "PUT"]
    assert len(puts) == 1 and puts[0]["key"] == keys[story["ref"]]
    assert puts[0]["fields"] == {"summary": story["title"] + " (v2)"}
    # the first approval was not made stale by its own publishing, only by the newer review
    assert bp.run(e, run_id)["status"] == "finished"


def test_a_published_issue_edited_in_jira_is_not_overwritten_by_a_later_review(selected):
    """INPROOM-334 with INPROOM-330: the published value is the current one, so a human edit conflicts."""
    e = selected
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    first = bp.run(e, run_id)
    story_ref, story_key = first["items"][1]["ref"], first["items"][1]["jira_key"]
    e.jira.edit(story_key, summary="Renamed by a person in Jira")
    story = next(n for n in bt.tree(e)["nodes"] if n["ref"] == story_ref)
    assert bt.edit(e, story["id"], story["version"], title=story["title"] + " (v2)").status_code == 200
    sub = e.client.post(f"{bt.base(e)}/reviews", headers=member(e, "dave", "developer"))
    assert sub.status_code == 201, sub.text
    ok = d.decide(e, sub.json(), "accept", po)
    r = bp.publish(e, ok.json(), po)
    assert r.status_code == 202, r.text
    bp.drain(e)
    item = next(i for i in bp.run(e, r.json()["id"])["items"] if i["ref"] == story_ref)
    assert item["state"] == "failed" and item["code"] == "JIRA_CONFLICT", item
    assert not [w for w in e.jira.writes if w["method"] == "PUT"]
    assert e.jira.find(story_key)[1]["fields"]["summary"] == "Renamed by a person in Jira"


def test_a_newer_review_stops_the_run_even_if_it_got_past_the_lock(selected):
    """The route refuses a submission while publishing; the job checks again (a review written otherwise)."""
    e = selected
    e.jira.fault("POST", "/issue", "429", retry_after=60, after=1)
    nodes, review, po, run_id = started(e)
    bp.drain(e)
    from sqlalchemy import insert, select

    from app.auth import Principal
    from app.db import tenant_session
    from app.db_schema import breakdown_reviews, projects
    from app.processes import runtime

    with tenant_session(e.tenant) as conn:
        old = (
            conn.execute(select(breakdown_reviews).where(breakdown_reviews.c.id == review["id"]))
            .mappings()
            .one()
        )
        project = dict(
            conn.execute(select(projects).where(projects.c.id == old["project_id"])).mappings().one()
        )
        actor = runtime.Actor(
            Principal(user_id="owner", tenant_id=e.tenant, roles=frozenset({"tenant_admin"})),
            frozenset({"product_owner"}),
        )
        row = runtime.start_reserved(conn, actor, project, "breakdown-review", "Written another way")
        conn.execute(
            insert(breakdown_reviews).values(
                tenant_id=e.tenant,
                project_id=old["project_id"],
                tree_id=old["tree_id"],
                instance_id=row["id"],
                status="in_review",
                proposal_entry=1,
                proposal_version=1,
                submitted_by="dave",
            )
        )
    due_now(e)
    bp.drain(e)
    out = bp.run(e, run_id)
    assert out["status"] == "stopped" and out["error"]["code"] == "APPROVAL_STALE", out
    assert len(e.jira.created()) == 1


def test_many_review_cycles_send_only_each_cycles_changes_and_keep_human_edits(selected):
    """INPROOM-338: what is in Jira is every earlier publishing in order, not only the newest update."""
    e = selected
    nodes, _, po = bp.accepted(e)
    epic_id = nodes[0]["id"]
    dev = member(e, "dave", "developer")

    def cycle(**body):
        node = next(n for n in bt.tree(e)["nodes"] if n["id"] == epic_id)
        r = bt.edit(e, epic_id, node["version"], **body)
        assert r.status_code == 200, r.text
        sub = e.client.post(f"{bt.base(e)}/reviews", headers=dev)
        assert sub.status_code == 201, sub.text
        ok = d.decide(e, sub.json(), "accept", po)
        assert ok.status_code == 200, ok.text
        r = bp.publish(e, ok.json(), po)
        assert r.status_code == 202, r.text
        bp.drain(e)
        out = bp.run(e, r.json()["id"])
        return out, next(i for i in out["items"] if i["node_id"] == epic_id)

    def puts():
        return [w["fields"] for w in e.jira.writes if w["method"] == "PUT"]

    fields = next(n for n in bt.tree(e)["nodes"] if n["id"] == epic_id)["fields"]
    extra = {"customfield_901": "Core", "customfield_902": "Gold"}
    run1, epic = cycle(title="Billing v1", fields=fields | {"jira_fields": extra})
    assert run1["status"] == "finished" and puts() == [], run1
    key = epic["jira_key"]
    run2, _ = cycle(title="Billing v2")
    assert run2["status"] == "finished" and puts() == [{"summary": "Billing v2"}], run2
    # a person edits fields the later reviews do not change: they are never sent, so they are kept
    e.jira.edit(key, description="By a person", customfield_901="By a person")
    run3, _ = cycle(title="Billing v3")
    assert run3["status"] == "finished" and puts()[1:] == [{"summary": "Billing v3"}], run3
    # a field taken out of the node is cleared, and stays cleared in the state the next cycle starts from
    run4, _ = cycle(fields=fields | {"jira_fields": {"customfield_901": "Core"}})
    assert run4["status"] == "finished" and puts()[2:] == [{"customfield_902": None}], run4
    # a field never published that a person filled in Jira: the update is refused
    e.jira.edit(key, customfield_903="By a person")
    late = {"customfield_901": "Core", "customfield_903": "Ours"}
    _, item = cycle(fields=fields | {"jira_fields": late})
    assert item["state"] == "failed" and item["code"] == "JIRA_CONFLICT", item
    assert set(item["details"]["conflicts"]) == {"customfield_903"} and len(puts()) == 3
    live = e.jira.find(key)[1]["fields"]
    assert live["description"] == live["customfield_901"] == live["customfield_903"] == "By a person"
