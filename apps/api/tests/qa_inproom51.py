"""Independent functional sprint-board QA, using only the local fake Jira."""

import copy
import json
import uuid

import pytest

from tests import test_sprint_board_integration as api
from tests import test_sprint_sync_integration as st
from tests.fakes import jira as fj
from tests.sync_helpers import due, run_sync

pytestmark = pytest.mark.integration
env, board = st.env, st.board


def test_a_real_rollover_changes_default_and_preserves_closed_current_status(board):
    e = board
    st.sync(e)
    for sprint in e.jira.sprints[1]:
        if sprint["id"] == 12:
            sprint |= {"state": "closed", "completeDate": "2026-12-02T17:00:00Z"}
        if sprint["id"] == 13:
            sprint |= {"state": "active", "startDate": "2026-12-03T09:00:00Z"}
    issue = next(i for i in e.jira.projects["ABC"].issues if i["key"] == "ABC-2")
    issue["fields"] |= {
        fj.SPRINT: [{"id": 11}, {"id": 12}, {"id": 13}],
        "status": fj.DONE,
        "updated": "2026-12-04T10:00:00.000+0000",
    }
    st.sync(e, full=True)
    listing = api.get(e)
    b = listing["boards"][0]
    active = api.sprint_id(e, "Sprint 13")
    assert b["default_sprint_id"] == active, listing
    current = api.get(e, f"/{active}")
    assert current["totals"]["total"]["issues"] == 1 and current["carried_over"] == 1, current
    (item,) = api.every(e, active)
    assert item["key"] == "ABC-2" and item["carried_over_from"] == ["Sprint 11", "Sprint 12"], item
    closed = api.get(e, f"/{api.sprint_id(e, 'Sprint 12')}")
    assert closed["sprint"]["state"] == "closed", closed
    assert any(s["category"] == "done" and s["issues"] == 1 for s in closed["statuses"]), closed
    assert e.jira.writes == []


@pytest.mark.parametrize("already_synced", [False, True], ids=["first_full_sync", "later_full_sync"])
@pytest.mark.xfail(strict=True, reason="INPROOM-354: fixed in its own commit")
def test_first_sprint_read_failure_recovers_without_losing_issue_facts(board, already_synced):
    e = board
    if already_synced:
        st.sync(e)
        from app.db import tenant_session
        from app.sync import queue

        with tenant_session(e.tenant) as conn:
            queue.enqueue(conn, e.tenant, uuid.UUID(e.pid), "jira", uuid.UUID(e.sid), "manual", mode="full")
        target = next(i for i in e.jira.projects["ABC"].issues if i["key"] == "ABC-3")
        target["fields"] |= {"status": fj.DONE, "updated": st.LATER}
    e.jira.agile_faults.append((r"/rest/agile/1.0/board", "403"))
    out = run_sync({"jira": e.jira.transport()}, e.tenant, schedule=not already_synced)
    facts = st.facts(e)
    listing = api.get(e)
    diagnostic = {
        "already_synced": already_synced,
        "worker": out,
        "facts_count": len(facts),
        "ABC-3_category": facts.get("20003", {}).get("category"),
        "sprint_board": listing,
    }
    print("QA_SPRINT_READ_FAILURE", json.dumps(diagnostic, default=str))
    assert out and out["status"] == "SUCCEEDED", diagnostic
    result = out["result"]
    assert result["sprints"]["sprint_read"] == "NOT_FOUND_OR_NO_ACCESS", result
    assert listing["sources"][0]["facts_ready"], listing
    if not already_synced:
        assert listing["boards"] == []
    else:
        assert facts["20003"]["category"] == "done"
    assert len(st.facts(e)) == 6
    due(e.tenant)
    st.sync(e)
    listing = api.get(e)
    assert listing["sources"][0]["sprint_read"]["error"] is None and listing["boards"], listing
    before = list(e.jira.calls)
    sid = api.sprint_id(e, "Sprint 12")
    summary = api.get(e, f"/{sid}")
    assert summary["totals"]["total"]["issues"] == 2 and len(api.every(e, sid)) == 2
    assert e.jira.calls == before and e.jira.writes == []


def test_allocation_and_status_counts_conserve_five_pages_of_visible_issues(board):
    e = board
    template = next(i for i in e.jira.projects["ABC"].issues if i["key"] == "ABC-3")
    for n in range(205):
        extra = copy.deepcopy(template)
        extra |= {"id": str(80000 + n), "key": f"ABC-{800 + n}"}
        extra["fields"] |= {
            "status": [fj.TODO, fj.DOING, fj.DONE][n % 3],
            "assignee": None if n % 2 else {"accountId": "acc-p", "displayName": "Pat"},
            fj.STORY_POINTS: None if n % 4 == 0 else n % 7,
            fj.TEAM: {"value": "Core"} if n % 3 else None,
        }
        e.jira.projects["ABC"].issues.append(extra)
    st.sync(e)
    sid = api.sprint_id(e, "Sprint 12")
    s, rows = api.get(e, f"/{sid}"), api.every(e, sid, limit=50)
    assert len(rows) == len({i["issue_id"] for i in rows}) == 207
    expected = {
        "issues": len(rows),
        "points": sum(i["points"] or 0 for i in rows),
        "unestimated": sum(i["points"] is None for i in rows),
    }
    assert s["totals"]["total"] == expected
    assert sum(t["issues"] for t in s["statuses"]) == expected["issues"]
    for collection in (s["assignees"], s["teams"]):
        assert {k: sum(r["total"][k] for r in collection) for k in expected} == expected
    assert s["hidden"] == {"withheld": 1, "outside_source": 1, "not_synced": 0}
    for category in ("todo", "in_progress", "done"):
        assert len(api.every(e, sid, category=category)) == s["totals"]["by_category"][category]["issues"]
    assert e.jira.writes == []


def test_member_not_yet_in_issue_facts_is_counted_then_full_sync_recovers(board):
    e = board
    st.sync(e)
    template = next(i for i in e.jira.projects["ABC"].issues if i["key"] == "ABC-3")
    extra = copy.deepcopy(template)
    extra |= {"id": "99991", "key": "ABC-991"}
    # A sprint membership read sees an issue not yet seen by the incremental issue search.
    extra["fields"]["updated"] = "2020-01-01T00:00:00.000+0000"
    e.jira.projects["ABC"].issues.append(extra)
    due(e.tenant)
    st.sync(e)
    sid = api.sprint_id(e, "Sprint 12")
    before = api.get(e, f"/{sid}")
    assert before["hidden"]["not_synced"] == 1 and before["totals"]["total"]["issues"] == 2, before
    st.sync(e, full=True)
    after = api.get(e, f"/{sid}")
    assert after["hidden"]["not_synced"] == 0 and after["totals"]["total"]["issues"] == 3, after
    assert e.jira.writes == []
