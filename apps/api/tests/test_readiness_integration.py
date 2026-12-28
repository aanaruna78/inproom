"""INPROOM-355 (story INPROOM-52 AC 1, 2, 4, 5, 6): readiness runs over what the Jira sync stored.

A sprint run gives every story ready, clarification or review with its reasons (criteria, description,
estimate, a cycle, an open blocker planned later, a blocker withheld by its security level), counts what it
did not analyse, and never names a withheld issue. The backlog run, the cap, coalescing, idempotency, a job
resumed after a failure with nothing duplicated, a requester who lost the right, links not built yet, a job
that gave up, stories withheld after the run, paging, and a removed source.
"""

import uuid

import pytest
from sqlalchemy import text

from app.db import tenant_session
from app.readiness import run as rr
from app.sprints import sync as sprint_sync
from app.sync import queue
from tests import test_jira_sources_integration as helpers
from tests.fakes import jira as fj
from tests.sync_helpers import due, run_sync

pytestmark = pytest.mark.integration
env = helpers.env


@pytest.fixture
def rdy(env):
    e = env
    fj.readiness_project(e.jira)
    e.cid = e.connect().json()["id"]
    r = e.select("RDY")
    assert r.status_code == 200, r.text
    e.sid = r.json()["id"]
    out = run_sync({"jira": e.jira.transport()}, e.tenant)
    assert out is not None and out["source_kind"] == "jira" and out["result"]["full"] is True, out
    return e


def base(e):
    return f"/v1/projects/{e.pid}/readiness"


def sprint(e, jira_id="501"):
    return str(e.q("SELECT id FROM jira_sprints WHERE tenant_id=:t AND sprint_id=:s", s=jira_id))


def start(e, headers=None, **body):
    return e.client.post(base(e) + "/runs", json=body, headers=headers or e.h())


def work(e):
    """Run the queued readiness job; returns the worker's summary."""
    due(e.tenant)
    out = run_sync({"jira": e.jira.transport()}, e.tenant, schedule=False)
    assert out is not None and out["source_kind"] == "readiness", out
    return out


def stories(e, run_id, **params):
    r = e.client.get(f"{base(e)}/runs/{run_id}/stories", params=params, headers=e.h())
    assert r.status_code == 200, r.text
    return r.json()


def every(e, run_id, **params):
    items, cursor = [], None
    while True:
        page = stories(e, run_id, **params, **({"cursor": cursor} if cursor else {}))
        items += page["items"]
        cursor = page["next_cursor"]
        if not cursor:
            return items, page


def by_key(items):
    return {i["key"]: i for i in items}


def test_the_sync_keeps_each_issues_type_and_links(rdy):
    e = rdy
    rows = {
        r["key"]: r
        for r in helpers_rows(e, "SELECT key, kind, links FROM jira_issue_facts WHERE tenant_id=:t")
    }
    assert (
        rows["RDY-11"]["kind"] == "task"
        and rows["RDY-12"]["kind"] == "bug"
        and rows["RDY-4"]["kind"] == "story"
    )
    assert rows["RDY-4"]["links"] == [
        {"type": "Blocks", "direction": "outward", "target_id": "30405", "target_key": "RDY-5"}
    ]
    secret = e.q("SELECT links::text FROM jira_issue_facts WHERE tenant_id=:t AND issue_id='30410'")
    assert secret == "[]"  # withheld: no links kept
    assert e.q("SELECT links_full_at IS NOT NULL FROM jira_sprint_reads WHERE tenant_id=:t") is True


def helpers_rows(e, sql, **params):
    with tenant_session(e.tenant) as conn:
        return [dict(r) for r in conn.execute(text(sql), {"t": e.tenant} | params).mappings()]


def test_a_sprint_run_gives_every_story_a_status_with_its_reasons(rdy):
    e = rdy
    r = start(e, sprint_id=sprint(e))
    assert r.status_code == 202, r.text
    run = r.json()
    assert (run["status"], run["scope"], run["sprint"]["name"]) == ("queued", "sprint", "RDY Sprint 1")
    assert work(e)["status"] == "SUCCEEDED"
    got = e.client.get(f"{base(e)}/runs/{run['id']}", headers=e.h()).json()
    assert got["status"] == "succeeded"
    assert got["model"]["rules_only"] == {  # INPROOM-356: no model is configured here
        "code": "MODEL_NOT_CONFIGURED",
        "reason": "No model is configured for this check",
    }
    assert got["counts"] == {
        "in_scope": 10,
        "left_out": 0,
        "not_analysed": 2,  # RDY-11 (task) and RDY-12 (bug)
        "hidden": 1,  # RDY-10, withheld
        "review": 5,
        "clarification": 3,
        "ready": 2,
        "model_calls": 0,
        "findings_dropped": 0,
        "context_not_checked": 0,
    }
    items, page = every(e, run["id"])
    assert page["hidden"] == 0
    assert [i["key"] for i in items] == [
        "RDY-4",
        "RDY-5",
        "RDY-6",
        "RDY-7",
        "RDY-9",
        "RDY-14",
        "RDY-2",
        "RDY-3",
        "RDY-1",
        "RDY-13",
    ]  # review, clarification, ready; then by key
    s = by_key(items)
    status = {k: v["status"] for k, v in s.items()}
    assert status == {
        "RDY-1": "ready",
        "RDY-13": "ready",
        "RDY-2": "clarification",
        "RDY-3": "clarification",
        "RDY-14": "clarification",
        "RDY-4": "review",
        "RDY-5": "review",
        "RDY-6": "review",
        "RDY-7": "review",
        "RDY-9": "review",
    }
    assert s["RDY-1"]["findings"] == [] and s["RDY-1"]["summary"] == "Email the invoice"
    assert s["RDY-1"]["revision_sha256"]
    assert [(c["check"], c["outcome"]) for c in s["RDY-1"]["checks"]] == [
        ("criteria", "passed"),
        ("description", "passed"),
        ("estimate", "passed"),
        ("dependencies", "passed"),
        ("context", "not_checked"),
    ]
    kinds = {k: [f["kind"] for f in v["findings"]] for k, v in s.items()}
    assert kinds["RDY-2"] == ["untestable_criterion"]
    assert kinds["RDY-3"] == ["not_estimated"]
    assert kinds["RDY-14"] == ["missing_criteria", "too_little_text"]
    assert kinds["RDY-4"] == kinds["RDY-5"] == kinds["RDY-6"] == ["cycle"]
    assert "RDY-4 \u2192 RDY-5 \u2192 RDY-6 \u2192 RDY-4" in s["RDY-4"]["findings"][0]["detail"]
    assert s["RDY-4"]["dependencies"]["cycle"] == {"keys": ["RDY-4", "RDY-5", "RDY-6", "RDY-4"], "hidden": 0}
    assert (
        s["RDY-7"]["findings"][0]["detail"]
        == "Blocked by RDY-8, which is not done (planned for a later sprint)"
    )
    hidden = s["RDY-9"]["findings"][0]
    assert hidden["kind"] == "hidden_blocker" and "1 withheld by their security level" in hidden["detail"]
    assert s["RDY-9"]["dependencies"]["hidden_blockers"] == {"withheld": 1, "outside": 0}
    everything = e.client.get(f"{base(e)}/runs/{run['id']}/stories?limit=200", headers=e.h()).text
    assert "RDY-10" not in everything and "Secret work" not in everything  # withheld: never named
    assert s["RDY-13"]["status"] == "ready"  # its criteria are a section of its description
    assert e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='readiness.run.queued'") == 1
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='readiness.run.succeeded'") == 1
    )


def test_the_backlog_is_not_done_stories_in_no_planned_sprint_newest_first_capped(rdy, monkeypatch):
    e = rdy
    monkeypatch.setattr(rr, "MAX_STORIES", 3)
    r = start(e, source_id=e.sid, backlog=True)
    assert r.status_code == 202, r.text
    work(e)
    run = e.client.get(f"{base(e)}/runs/{r.json()['id']}", headers=e.h()).json()
    assert (run["scope"], run["sprint"]) == ("backlog", None)
    assert {k: run["counts"][k] for k in ("in_scope", "left_out", "not_analysed", "hidden")} == {
        "in_scope": 5,  # RDY-20..24: RDY-25 is done, RDY-8 is planned for Sprint 2
        "left_out": 2,
        "not_analysed": 0,
        "hidden": 0,
    }
    items, _ = every(e, run["id"])
    assert sorted(i["key"] for i in items) == ["RDY-22", "RDY-23", "RDY-24"]  # the most recently updated


def test_an_identical_run_in_flight_is_returned_and_a_changed_one_is_not(rdy):
    e = rdy
    sid = sprint(e)
    first = start(e, sprint_id=sid).json()
    assert start(e, sprint_id=sid).json()["id"] == first["id"]  # queued: the same run
    assert start(e, source_id=e.sid, backlog=True).json()["id"] != first["id"]  # another scope
    with tenant_session(e.tenant) as conn:
        stories_, _ = rr.scope_rows(conn, uuid.UUID(e.sid), rr.load_sprint(conn, uuid.UUID(sid)))
        current = rr.fingerprint(rr.pin(conn, uuid.UUID(e.pid), uuid.UUID(e.sid), stories_))
    execute(
        e, "UPDATE readiness_runs SET status='running', fingerprint=:f WHERE id=:r", f=current, r=first["id"]
    )
    assert start(e, sprint_id=sid).json()["id"] == first["id"]  # running on the same story revisions
    execute(e, "UPDATE readiness_runs SET fingerprint='older' WHERE id=:r", r=first["id"])
    assert start(e, sprint_id=sid).json()["id"] != first["id"]  # a story changed since it pinned them


def execute(e, sql, **params):
    from app.db import get_engine

    with get_engine().begin() as conn:
        conn.execute(text(sql), params)


def test_an_idempotent_retry_replays_the_same_run(rdy):
    e = rdy
    h = e.h() | {"Idempotency-Key": "readiness-1"}
    a = start(e, headers=h, sprint_id=sprint(e))
    b = start(e, headers=h, sprint_id=sprint(e))
    assert a.status_code == b.status_code == 202 and a.json() == b.json()
    assert e.q("SELECT count(*) FROM readiness_runs WHERE tenant_id=:t") == 1


def test_a_failed_job_resumes_where_it_stopped_and_duplicates_nothing(rdy, monkeypatch):
    e = rdy
    monkeypatch.setattr(rr, "CHUNK", 2)
    calls = {"n": 0}
    real = rr.assess

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 5:
            raise RuntimeError("worker died mid-run")
        return real(*args, **kwargs)

    monkeypatch.setattr(rr, "assess", flaky)
    run_id = start(e, sprint_id=sprint(e)).json()["id"]
    assert work(e)["status"] == "QUEUED"  # retried later
    assert e.q("SELECT count(*) FROM readiness_results WHERE run_id=:r", r=run_id) == 4  # two whole chunks
    assert e.q("SELECT status FROM readiness_runs WHERE id=:r", r=run_id) == "running"
    monkeypatch.setattr(rr, "assess", real)
    assert work(e)["status"] == "SUCCEEDED"
    assert e.q("SELECT count(*) FROM readiness_results WHERE run_id=:r", r=run_id) == 10
    findings = e.q(
        "SELECT count(*) FROM readiness_findings f JOIN readiness_results r ON r.id = f.result_id "
        "WHERE r.run_id=:r",
        r=run_id,
    )
    with tenant_session(e.tenant) as conn:  # the same job delivered again: already settled
        queue.enqueue(conn, e.tenant, uuid.UUID(e.pid), "readiness", uuid.UUID(run_id), "manual")
    assert work(e)["result"] == {"skipped": "already settled"}
    assert e.q("SELECT count(*) FROM readiness_results WHERE run_id=:r", r=run_id) == 10
    assert (
        e.q(
            "SELECT count(*) FROM readiness_findings f JOIN readiness_results r ON r.id = f.result_id "
            "WHERE r.run_id=:r",
            r=run_id,
        )
        == findings
    )


def member(e, user, role):
    assert e.client.get("/v1/me", headers=e.h(user, roles=())).status_code == 200
    r = e.client.put(f"/v1/projects/{e.pid}/members/{user}", json={"roles": [role]}, headers=e.h())
    assert r.status_code == 200, r.text


def test_a_requester_who_lost_the_right_gets_a_failed_run(rdy):
    e = rdy
    member(e, "dev", "developer")
    r = start(e, headers=e.h("dev", roles=()), sprint_id=sprint(e))
    assert r.status_code == 202, r.text
    member(e, "dev", "viewer")
    work(e)
    run = e.client.get(f"{base(e)}/runs/{r.json()['id']}", headers=e.h()).json()
    assert run["status"] == "failed" and run["error"]["code"] == "ACCESS_REVOKED"
    assert e.q("SELECT count(*) FROM readiness_results WHERE tenant_id=:t") == 0
    viewer = start(e, headers=e.h("dev", roles=()), sprint_id=sprint(e))
    assert viewer.status_code == 403 and viewer.json()["required_permission"] == "project.requirements.edit"


def test_requests_name_exactly_one_scope_of_this_project(rdy):
    e = rdy
    assert start(e).status_code == 422
    assert start(e, sprint_id=sprint(e), backlog=True).status_code == 422
    assert start(e, sprint_id=sprint(e), source_id=e.sid).status_code == 422
    assert start(e, source_id=e.sid).status_code == 422  # a source alone is not a scope
    assert start(e, sprint_id=str(uuid.uuid4())).json()["code"] == "SPRINT_NOT_FOUND"
    assert start(e, source_id=str(uuid.uuid4()), backlog=True).json()["code"] == "SOURCE_NOT_FOUND"
    execute(e, "UPDATE jira_sprint_reads SET links_full_at = NULL WHERE tenant_id=:t", t=e.tenant)
    r = start(e, sprint_id=sprint(e))
    assert r.status_code == 409 and r.json()["code"] == "FACTS_NOT_BUILT"
    assert "full sync" in r.json()["detail"]


def test_a_run_whose_job_gave_up_reads_as_failed_and_a_new_one_can_start(rdy):
    e = rdy
    sid = sprint(e)
    first = start(e, sprint_id=sid).json()
    execute(
        e,
        "UPDATE sync_jobs SET status='DEAD', last_error='{\"code\": \"INTERNAL_ERROR\"}' WHERE source_id=:r",
        r=first["id"],
    )
    got = e.client.get(f"{base(e)}/runs/{first['id']}", headers=e.h()).json()
    assert got["status"] == "failed" and got["error"]["code"] == "INTERNAL_ERROR"
    second = start(e, sprint_id=sid).json()
    assert second["id"] != first["id"] and second["status"] == "queued"
    assert e.q("SELECT status FROM readiness_runs WHERE id=:r", r=first["id"]) == "failed"


def test_stories_and_runs_page_and_filter_and_a_story_withheld_since_is_only_counted(rdy):
    e = rdy
    run_id = start(e, sprint_id=sprint(e)).json()["id"]
    work(e)
    items, _ = every(e, run_id, limit=3)
    assert len(items) == 10 and len({i["key"] for i in items}) == 10
    review, _ = every(e, run_id, status="review", limit=2)
    assert [i["key"] for i in review] == ["RDY-4", "RDY-5", "RDY-6", "RDY-7", "RDY-9"]
    assert e.client.get(f"{base(e)}/runs/{run_id}/stories?cursor=bad", headers=e.h()).status_code == 400
    execute(
        e,
        "UPDATE jira_issue_facts SET withheld = true, key = NULL, issue_type = NULL, parent_key = NULL, "
        "status = NULL, category = NULL, assignee_id = NULL, assignee_name = NULL, points = NULL, "
        "team = NULL, kind = NULL, links = '[]' WHERE issue_id = '30401'",
    )
    page = stories(e, run_id, limit=200)
    assert page["hidden"] == 1 and "RDY-1" not in {i["key"] for i in page["items"]}
    for _ in range(2):  # two more runs (the backlog's), for a second page of runs
        start(e, source_id=e.sid, backlog=True)
        work(e)
    runs = e.client.get(f"{base(e)}/runs?limit=1", headers=e.h()).json()
    seen = [runs["items"][0]["id"]]
    while runs["next_cursor"]:
        runs = e.client.get(f"{base(e)}/runs?limit=1&cursor={runs['next_cursor']}", headers=e.h()).json()
        seen += [x["id"] for x in runs["items"]]
    assert len(seen) == 3 and seen[-1] == run_id  # newest first: two backlog runs, then the sprint run

    def only(**q):
        return [x["id"] for x in e.client.get(f"{base(e)}/runs", params=q, headers=e.h()).json()["items"]]

    assert only(scope="sprint") == only(sprint_id=sprint(e)) == [run_id]
    assert len(only(scope="backlog", source_id=e.sid)) == 2 and only(sprint_id=sprint(e, "502")) == []


def test_a_source_removed_from_the_project_takes_its_readiness_rows_with_it(rdy):
    e = rdy
    run_id = start(e, sprint_id=sprint(e)).json()["id"]
    work(e)
    assert e.q("SELECT count(*) FROM readiness_findings WHERE tenant_id=:t") > 0
    with tenant_session(e.tenant) as conn:
        removed = sprint_sync.forget(conn, uuid.UUID(e.pid), [uuid.uuid4()])  # no live source left
    assert removed > 0
    for table in ("readiness_runs", "readiness_results", "readiness_findings", "readiness_overrides"):
        assert e.q(f"SELECT count(*) FROM {table} WHERE tenant_id=:t") == 0, table
    assert e.client.get(f"{base(e)}/runs/{run_id}", headers=e.h()).status_code == 404
