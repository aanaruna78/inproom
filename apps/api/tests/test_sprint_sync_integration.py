"""INPROOM-351 (story INPROOM-51 AC 1-7): every Jira sync keeps the project's sprints and the sprint board's
issue facts. Rollovers, more than one page of sprints and of sprint issues, deleted sprints and issues, a
sprint read Jira refuses (the issue sync still succeeds), withheld issues, re-runs without duplicates, and a
removed source.
"""

import copy
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from app.content import retention
from app.content import store as blobs
from app.db import tenant_session
from app.sync import queue
from tests import test_jira_sources_integration as helpers
from tests.fakes import jira as fj
from tests.sync_helpers import due, run_sync

pytestmark = pytest.mark.integration
env = helpers.env
LATER = "2026-12-01T10:00:00.000+0000"


@pytest.fixture
def board(env):
    """ABC with a rollover (ABC-2 was in closed Sprint 11 and is in active Sprint 12), a Team, assignees, a
    withheld issue in Sprint 12, a NOEP issue in Sprint 12 (outside this source), and a future Sprint 13."""
    e = env
    abc = e.jira.projects["ABC"]
    by_key = {i["key"]: i for i in abc.issues}
    by_key["ABC-2"]["fields"][fj.SPRINT] = [{"id": 11, "state": "closed"}, {"id": 12, "state": "active"}]
    by_key["ABC-2"]["fields"] |= {
        "assignee": {"accountId": "acc-ada", "displayName": "Ada"},
        fj.TEAM: {"value": "Payments"},
    }
    secret = fj._issue("20006", "ABC-6", {"id": "10001", "name": "Story"}, fj.TODO, "Pay rise", sprints=[12])
    secret["fields"]["security"] = {"id": "10", "name": "Staff"}
    abc.issues.append(secret)
    e.jira.projects["NOEP"].issues[0]["fields"][fj.SPRINT] = [{"id": 12, "state": "active"}]
    e.jira.sprints[1].append(
        {"id": 13, "name": "Sprint 13", "state": "future", "goal": "Reminders", "originBoardId": 1}
    )
    e.jira.sprints[1][0] |= {"completeDate": "2026-11-14T17:00:00.000+0000", "goal": "Invoices"}
    e.cid = e.connect().json()["id"]
    e.sid = e.select().json()["id"]
    return e


def sync(e, full=False):
    if full:
        with tenant_session(e.tenant) as conn:
            queue.enqueue(conn, e.tenant, uuid.UUID(e.pid), "jira", uuid.UUID(e.sid), "manual", mode="full")
    out = run_sync({"jira": e.jira.transport()}, e.tenant, schedule=not full)
    assert out is not None and out["source_kind"] == "jira", out
    return out["result"]


def owner_rows(e, sql, **params):
    """Read as the application does: through the tenant's row-level security."""
    with tenant_session(e.tenant) as conn:
        return [dict(r) for r in conn.execute(text(sql), {"t": e.tenant} | params).mappings()]


def sprints(e):
    return {
        r["sprint_id"]: r
        for r in owner_rows(e, "SELECT * FROM jira_sprints WHERE tenant_id=:t ORDER BY sprint_id")
    }


def facts(e):
    return {
        r["issue_id"]: r
        for r in owner_rows(e, "SELECT * FROM jira_issue_facts WHERE tenant_id=:t ORDER BY issue_id")
    }


def test_a_full_sync_keeps_sprints_and_facts_with_rollover_outside_issues_and_withheld_ones(board):
    e = board
    result = sync(e)
    assert result["full"] is True
    assert result["sprints"] | {"sprint_read_seconds": 0} == {
        "facts": 6,
        "facts_deleted": 0,
        "sprints": 3,
        "sprints_deleted": 0,
        "sprint_read": "ok",
        "sprint_read_seconds": 0,
    }
    s = sprints(e)
    assert {k: (v["name"], v["state"], v["board_name"]) for k, v in s.items()} == {
        "11": ("Sprint 11", "closed", "ABC board"),
        "12": ("Sprint 12", "active", "ABC board"),
        "13": ("Sprint 13", "future", "ABC board"),
    }
    assert s["11"]["complete_at"] == datetime(2026, 11, 14, 17, tzinfo=UTC) and s["11"]["goal"] == "Invoices"
    assert s["12"]["start_at"] == datetime(2026, 11, 15, tzinfo=UTC)
    # the active and future sprints' issues: this project's ids, and a count of the others (never their ids)
    assert (s["12"]["issue_ids"], s["12"]["outside_count"]) == (["20002", "20003", "20006"], 1)
    assert (s["13"]["issue_ids"], s["13"]["outside_count"]) == ([], 0)
    assert s["11"]["issue_ids"] is None and s["11"]["issues_read_at"] is None  # closed: not read
    f = facts(e)
    assert sorted(f) == ["20001", "20002", "20003", "20004", "20005", "20006"]
    ada = f["20002"]
    assert (ada["key"], ada["status"], ada["category"], ada["assignee_name"], ada["points"], ada["team"]) == (
        "ABC-2",
        "In Progress",
        "in_progress",
        "Ada",
        5.0,
        "Payments",
    )
    assert ada["sprint_ids"] == ["11", "12"]  # the rollover
    assert (f["20003"]["assignee_id"], f["20003"]["category"]) == (None, "todo")  # unassigned
    assert (f["20005"]["status"], f["20005"]["category"]) == ("Verified", "done")  # a custom status
    secret = f["20006"]
    assert secret["withheld"] is True and secret["sprint_ids"] == ["12"]
    assert all(secret[k] is None for k in ("key", "status", "assignee_name", "points", "team", "issue_type"))
    read = owner_rows(e, "SELECT * FROM jira_sprint_reads WHERE tenant_id=:t")
    assert len(read) == 1 and read[0]["error_code"] is None and read[0]["facts_full_at"] is not None
    assert [b["name"] for b in read[0]["boards"]] == ["ABC board", "ABC kanban"]


def test_a_sprint_another_board_shows_first_is_kept_once_under_its_own_board(board):
    """INPROOM-353 break round: a board listed before the sprint's own board also shows it (Jira lets a
    board's filter include another board's sprint): the sprint is kept once, under the board that owns it."""
    e = board
    e.jira.projects["ABC"].boards.insert(0, {"id": 0, "name": "ABC team view", "type": "scrum"})
    shown = next(x for x in e.jira.sprints[1] if x["id"] == 12)
    e.jira.sprints[0] = [shown | {"originBoardId": 1}]
    result = sync(e)
    assert result["sprints"]["sprints"] == 3
    assert {k: (v["board_id"], v["board_name"]) for k, v in sprints(e).items()} == {
        "11": ("1", "ABC board"),
        "12": ("1", "ABC board"),
        "13": ("1", "ABC board"),
    }


def test_more_than_one_page_of_sprints_and_of_sprint_issues(board):
    e = board
    e.jira.sprints[1] += [
        {"id": 100 + n, "name": f"Old {n}", "state": "closed", "startDate": "2025-01-01"} for n in range(60)
    ]
    template = e.jira.projects["ABC"].issues[1]
    for n in range(55):
        extra = copy.deepcopy(template)
        extra |= {"id": str(40000 + n), "key": f"ABC-{100 + n}"}
        extra["fields"][fj.SPRINT] = [{"id": 12, "state": "active"}]
        e.jira.projects["ABC"].issues.append(extra)
    result = sync(e)
    assert result["sprints"]["sprints"] == 63 and len(sprints(e)) == 63
    assert len(sprints(e)["12"]["issue_ids"]) == 3 + 55
    assert result["sprints"]["facts"] == 6 + 55
    calls = [p for m, p in e.jira.calls if p == "/rest/agile/1.0/sprint/12/issue"]
    assert len(calls) == 2  # 58 issues: two pages


def test_re_runs_never_duplicate_and_deletions_reach_sprints_and_facts(board):
    e = board
    sync(e)
    before = (len(sprints(e)), len(facts(e)))
    due(e.tenant)
    sync(e)
    sync(e, full=True)
    assert (len(sprints(e)), len(facts(e))) == before
    # Jira: Sprint 13 deleted, ABC-5 deleted, ABC-3 done and assigned (an incremental run sees the change)
    e.jira.sprints[1] = [s for s in e.jira.sprints[1] if s["id"] != 13]
    abc3 = next(i for i in e.jira.projects["ABC"].issues if i["key"] == "ABC-3")
    abc3["fields"] |= {
        "status": fj.DONE,
        "assignee": {"accountId": "acc-g", "displayName": "Grace"},
        "updated": LATER,
    }
    due(e.tenant)
    sync(e)
    assert sprints(e)["13"]["deleted_at"] is not None and sprints(e)["12"]["deleted_at"] is None
    assert (facts(e)["20003"]["category"], facts(e)["20003"]["assignee_name"]) == ("done", "Grace")
    e.jira.projects["ABC"].issues = [i for i in e.jira.projects["ABC"].issues if i["key"] != "ABC-5"]
    result = sync(e, full=True)
    assert result["sprints"]["facts_deleted"] == 1 and "20005" not in facts(e)
    e.jira.sprints[1].append({"id": 13, "name": "Sprint 13", "state": "future"})  # back again
    due(e.tenant)
    sync(e)
    assert sprints(e)["13"]["deleted_at"] is None and len(sprints(e)) == 3


@pytest.mark.parametrize("fault", ["403", "timeout"])
def test_a_refused_or_failed_sprint_read_never_fails_the_issue_sync(board, fault):
    e = board
    sync(e)
    kept = sprints(e)
    e.jira.projects["ABC"].issues[2]["fields"] |= {"status": fj.DONE, "updated": LATER}
    e.jira.agile_faults += [(r"/rest/agile/1.0/board", fault)] * (1 if fault == "403" else 3)
    due(e.tenant)
    result = sync(e)
    code = "NOT_FOUND_OR_NO_ACCESS" if fault == "403" else "PROVIDER_UNAVAILABLE"
    assert result["changed"] == 1 and result["sprints"]["sprint_read"] == code  # the issues still synced
    assert facts(e)["20003"]["category"] == "done"
    read = owner_rows(e, "SELECT * FROM jira_sprint_reads WHERE tenant_id=:t")[0]
    assert read["error_code"] == code and read["error_message"]
    assert {k: v["deleted_at"] for k, v in sprints(e).items()} == {k: None for k in kept}  # nothing lost
    assert [b["name"] for b in read["boards"]] == ["ABC board", "ABC kanban"]  # the last good read stays
    due(e.tenant)
    assert sync(e)["sprints"]["sprint_read"] == "ok"
    assert (
        owner_rows(e, "SELECT error_code FROM jira_sprint_reads WHERE tenant_id=:t")[0]["error_code"] is None
    )


LATEST_SNAPSHOT = "SELECT {} FROM jira_schema_snapshots WHERE tenant_id=:t ORDER BY version DESC LIMIT 1"


def test_a_full_sync_with_boards_refused_imports_issues_and_keeps_the_schema(board):
    """INPROOM-354: a full sync reads the boards once, in the sprint read; refused, the issues and facts still
    sync and the schema keeps its last boards and sprints (no schema change)."""
    e = board
    sync(e)
    version = e.q("SELECT snapshot_version FROM project_jira_sources WHERE tenant_id=:t")
    e.jira.projects["ABC"].issues[2]["fields"] |= {"status": fj.DONE, "updated": LATER}
    e.jira.agile_faults.append((r"/rest/agile/1.0/board", "403"))
    calls = len(e.jira.calls)
    result = sync(e, full=True)
    assert result["full"] is True and result["sprints"]["sprint_read"] == "NOT_FOUND_OR_NO_ACCESS"
    assert facts(e)["20003"]["category"] == "done"
    assert [p for _, p in e.jira.calls[calls:]].count("/rest/agile/1.0/board") == 1  # read once
    assert e.q("SELECT snapshot_version FROM project_jira_sources WHERE tenant_id=:t") == version
    assert [b["name"] for b in e.q(LATEST_SNAPSHOT.format("schema->'boards'"))] == ["ABC board", "ABC kanban"]
    assert {x["id"] for x in e.q(LATEST_SNAPSHOT.format("schema->'sprints'"))} == {"11", "12", "13"}


def test_a_source_selected_while_boards_are_refused_gets_them_at_the_next_full_sync(env):
    """INPROOM-354: boards are optional at selection too; the next full sync that reads them records them."""
    e = env
    e.cid = e.connect().json()["id"]
    e.jira.agile_faults.append((r"/rest/agile/1.0/board", "403"))
    r = e.select()
    assert r.status_code == 200, r.text
    e.sid = r.json()["id"]
    assert e.q(LATEST_SNAPSHOT.format("schema->'boards'")) == []
    result = sync(e)
    assert result["full"] is True and result["sprints"]["sprint_read"] == "ok"
    assert [b["name"] for b in e.q(LATEST_SNAPSHOT.format("schema->'boards'"))] == ["ABC board", "ABC kanban"]
    assert set(sprints(e)) == {"11", "12"}


def test_a_stricter_security_policy_withholds_facts_at_once(board):
    e = board
    sync(e)
    staff = next(i for i in e.jira.projects["ABC"].issues if i["key"] == "ABC-2")
    staff["fields"] |= {"security": {"id": "10", "name": "Staff"}, "updated": LATER}
    source = e.client.get(f"/v1/projects/{e.pid}/sources/jira", headers=e.h()).json()[0]
    opened = e.client.put(
        f"/v1/projects/{e.pid}/sources/jira/{e.sid}/security",
        json={"reason": "staff may be read", "include_secured": True},
        headers=e.h(**{"If-Match": f'"{source["version"]}"'}),
    )
    assert opened.status_code == 200, opened.text
    sync(e, full=True)
    assert facts(e)["20002"]["withheld"] is False and facts(e)["20002"]["assignee_name"] == "Ada"
    closed = e.client.put(
        f"/v1/projects/{e.pid}/sources/jira/{e.sid}/security",
        json={"reason": "staff issues are private again", "include_secured": False},
        headers=e.h(**{"If-Match": f'"{opened.json()["version"]}"'}),
    )
    assert closed.status_code == 200, closed.text
    hidden = facts(e)["20002"]  # before any sync runs
    assert (
        hidden["withheld"] is True
        and hidden["assignee_name"] is None
        and hidden["sprint_ids"] == ["11", "12"]
    )


def test_the_purge_forgets_a_removed_sources_sprints_and_facts(board):
    e = board
    sync(e)
    other = e.select("NOEP").json()["id"]  # a second source stays
    assert other
    r = e.client.delete(f"/v1/projects/{e.pid}/sources/jira/{e.cid}:ABC", headers=e.h())
    assert r.status_code in (200, 204), r.text
    counts = retention.purge_project(e.tenant, uuid.UUID(e.pid), blobs.get_store(), datetime.now(UTC))
    assert counts["sprint_rows_deleted"] == 3 + 6 + 1
    assert sprints(e) == {} and facts(e) == {}
    again = retention.purge_project(e.tenant, uuid.UUID(e.pid), blobs.get_store(), datetime.now(UTC))
    assert again["sprint_rows_deleted"] == 0


def test_tenant_isolation_of_the_sprint_tables(board):
    e = board
    sync(e)
    with tenant_session(uuid.uuid4()) as conn:
        for table in ("jira_sprints", "jira_issue_facts", "jira_sprint_reads"):
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0
    assert len(owner_rows(e, "SELECT * FROM jira_sprints")) == 3
