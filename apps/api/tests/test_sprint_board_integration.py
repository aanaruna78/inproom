"""INPROOM-352 (story INPROOM-51 AC 1-7): the sprint board API.

Boards and sprints with each board's default; one sprint's summary (custom statuses, allocation per assignee
and team, Unassigned, not estimated, carry-over, hidden counts with a reason); paged and filtered issues;
freshness when the sync is stale or the sprint read was refused; 404 for anything outside the project."""

import copy
import uuid

import pytest

from tests import test_sprint_sync_integration as sync_tests
from tests.fakes import jira as fj
from tests.sync_helpers import due
from tests.test_breakdown_browse_integration import Queries

pytestmark = pytest.mark.integration
env, board = sync_tests.env, sync_tests.board
sync = sync_tests.sync


def base(e):
    return f"/v1/projects/{e.pid}/sprints"


def get(e, path="", **params):
    r = e.client.get(base(e) + path, params=params, headers=e.h())
    assert r.status_code == 200, r.text
    return r.json()


def sprint_id(e, name):
    return next(s["id"] for b in get(e)["boards"] for s in b["sprints"] if s["name"] == name)


def every(e, sid, **params):
    out, cursor = [], None
    while True:
        page = get(e, f"/{sid}/issues", **params, **({"cursor": cursor} if cursor else {}))
        out += page["items"]
        if not (cursor := page["next_cursor"]):
            return out


def execute(e, sql):
    from sqlalchemy import text

    from app.db import get_engine

    with get_engine().begin() as conn:
        conn.execute(text(sql), {"t": e.tenant})


@pytest.fixture
def synced(board):
    sync(board)
    return board


def test_boards_list_their_sprints_active_first_with_each_boards_default(synced):
    e = synced
    listing = get(e)
    assert [(b["name"], [s["name"] for s in b["sprints"]]) for b in listing["boards"]] == [
        ("ABC board", ["Sprint 12", "Sprint 13", "Sprint 11"])  # the kanban board has no sprints
    ]
    board = listing["boards"][0]
    assert (
        board["default_sprint_id"] == board["sprints"][0]["id"] and board["sprints"][0]["state"] == "active"
    )
    assert board["sprints"][2]["goal"] == "Invoices" and board["sprints"][2]["complete_at"].startswith(
        "2026-11-14"
    )
    (source,) = listing["sources"]
    assert (source["jira_key"], source["health"], source["facts_ready"]) == ("ABC", "fresh", True)
    assert source["sprint_read"]["error"] is None and source["sprint_read"]["read_at"]


def test_a_sprint_summary_with_allocation_carry_over_and_hidden_counts(synced):
    e = synced
    s = get(e, f"/{sprint_id(e, 'Sprint 12')}")
    assert (s["sprint"]["name"], s["board_name"], s["source"]["health"]) == (
        "Sprint 12",
        "ABC board",
        "fresh",
    )
    assert s["totals"]["total"] == {"issues": 2, "points": 8.0, "unestimated": 0}
    assert s["totals"]["by_category"]["todo"] == {"issues": 1, "points": 3.0, "unestimated": 0}
    assert s["statuses"] == [
        {"category": "todo", "name": "To Do", "issues": 1},
        {"category": "in_progress", "name": "In Progress", "issues": 1},
    ]
    assert [(a["name"], a["assignee_id"], a["total"]["points"]) for a in s["assignees"]] == [
        ("Ada", "acc-ada", 5.0),
        ("Unassigned", None, 3.0),
    ]
    assert [(t["name"], t["team"], t["total"]["issues"]) for t in s["teams"]] == [
        ("Payments", "Payments", 1),
        ("No team", None, 1),
    ]
    assert s["carried_over"] == 1  # ABC-2 was in Sprint 11
    # the withheld ABC-6 and NOEP-1 (another Jira project) are counted, never shown
    assert s["hidden"] == {"withheld": 1, "outside_source": 1, "not_synced": 0}
    assert "ABC-6" not in str(s) and "NOEP" not in str(s) and "Pay rise" not in str(s)
    closed = get(e, f"/{sprint_id(e, 'Sprint 11')}")  # a closed sprint: status as of the last sync
    assert closed["statuses"] == [
        {"category": "in_progress", "name": "In Progress", "issues": 1},
        {"category": "done", "name": "Verified", "issues": 1},  # a custom status, in its category
    ]
    assert closed["hidden"] == {"withheld": 0, "outside_source": None, "not_synced": None}  # never read
    assert closed["carried_over"] == 0
    future = get(e, f"/{sprint_id(e, 'Sprint 13')}")
    assert future["totals"]["total"]["issues"] == 0 and future["assignees"] == []


def test_unestimated_issues_and_no_team_mapping(synced):
    e = synced
    abc3 = next(i for i in e.jira.projects["ABC"].issues if i["key"] == "ABC-3")
    abc3["fields"] |= {fj.STORY_POINTS: None, "updated": sync_tests.LATER}
    due(e.tenant)
    sync(e)
    s = get(e, f"/{sprint_id(e, 'Sprint 12')}")
    assert s["totals"]["total"] == {"issues": 2, "points": 5.0, "unestimated": 1}
    assert s["assignees"][1]["total"] == {"issues": 1, "points": 0.0, "unestimated": 1}
    version = e.client.get(f"/v1/projects/{e.pid}/sources/jira", headers=e.h()).json()[0]["mapping_version"]
    etag = f'"{version}"'
    r = e.client.put(e.src("/mapping"), json={"fields": {"team": None}}, headers=e.h(**{"If-Match": etag}))
    assert r.status_code == 200, r.text
    assert get(e, f"/{sprint_id(e, 'Sprint 12')}")["teams"] is None  # no Team field: no team view


def test_issues_are_paged_filtered_and_carry_their_earlier_sprints(board):
    e = board
    template = e.jira.projects["ABC"].issues[2]  # ABC-3, To Do
    for n in range(55):
        extra = copy.deepcopy(template)
        extra |= {"id": str(40000 + n), "key": f"ABC-{100 + n}"}
        extra["fields"] |= {"assignee": {"accountId": "acc-g", "displayName": "Grace"}} if n % 2 else {}
        e.jira.projects["ABC"].issues.append(extra)
    sync(e)
    sid = sprint_id(e, "Sprint 12")
    first = get(e, f"/{sid}/issues")
    assert len(first["items"]) == 50 and first["next_cursor"]
    items = every(e, sid)
    assert len(items) == 57 and len({i["key"] for i in items}) == 57  # each once, the withheld one never
    assert [i["category"] for i in items] == ["todo"] * 56 + ["in_progress"]  # by category, then creation
    assert items[-1]["key"] == "ABC-2" and items[-1]["carried_over_from"] == ["Sprint 11"]
    assert items[0]["carried_over_from"] == []
    assert len(every(e, sid, assignee="acc-g")) == 27
    assert len(every(e, sid, unassigned="true")) == 29  # ABC-3 and 28 of the extras
    assert [i["key"] for i in every(e, sid, category="in_progress")] == ["ABC-2"]
    assert [i["key"] for i in every(e, sid, team="Payments")] == ["ABC-2"]
    assert len(every(e, sid, limit=7)) == 57
    for params, status, code in (
        ({"cursor": "not-ours"}, 400, "INVALID_CURSOR"),
        ({"assignee": "acc-g", "unassigned": "true"}, 422, "INVALID_QUERY"),
        ({"limit": 201}, 422, None),
    ):
        r = e.client.get(f"{base(e)}/{sid}/issues", params=params, headers=e.h())
        assert r.status_code == status and (code is None or r.json()["code"] == code), r.text


def test_stale_data_and_a_refused_sprint_read_are_flagged_and_the_board_still_opens(synced):
    e = synced
    sid = sprint_id(e, "Sprint 12")
    e.jira.agile_faults.append((r"/rest/agile/1.0/board", "403"))
    due(e.tenant)
    sync(e)
    s = get(e, f"/{sid}")
    error = s["source"]["sprint_read"]["error"]
    assert error["code"] == "NOT_FOUND_OR_NO_ACCESS" and error["message"]
    assert s["totals"]["total"]["issues"] == 2  # the last good data stays readable
    execute(e, "UPDATE source_sync_state SET last_success_at = now() - interval '30 days' WHERE tenant_id=:t")
    stale = get(e, f"/{sid}")
    assert stale["source"]["health"] == "stale" and stale["source"]["data_as_of"]
    e.jira.failures += ["500"] * 20  # Jira is down: reads never call it
    assert get(e, f"/{sid}")["totals"]["total"]["issues"] == 2
    e.jira.failures.clear()
    execute(e, "UPDATE jira_sprint_reads SET facts_full_at = NULL WHERE tenant_id=:t")
    assert get(e)["sources"][0]["facts_ready"] is False


def test_anything_outside_the_project_is_not_found(synced, make_tenant):
    e = synced
    sid = sprint_id(e, "Sprint 13")
    for wrong in (str(uuid.uuid4()), e.pid):
        r = e.client.get(f"{base(e)}/{wrong}", headers=e.h())
        assert (r.status_code, r.json()["code"]) == (404, "SPRINT_NOT_FOUND")
    e.jira.sprints[1] = [s for s in e.jira.sprints[1] if s["id"] != 13]  # deleted in Jira
    due(e.tenant)
    sync(e)
    assert e.client.get(f"{base(e)}/{sid}", headers=e.h()).status_code == 404
    assert "Sprint 13" not in str(get(e))
    live = sprint_id(e, "Sprint 12")
    r = e.client.delete(f"/v1/projects/{e.pid}/sources/jira/{e.cid}:ABC", headers=e.h())
    assert r.status_code in (200, 204), r.text
    assert e.client.get(f"{base(e)}/{live}", headers=e.h()).status_code == 404  # its source was removed
    assert get(e) == {"sources": [], "boards": []}


def test_reads_use_a_fixed_number_of_queries(board):
    e = board
    sync(e)
    sid = sprint_id(e, "Sprint 12")
    with Queries() as small:
        get(e, f"/{sid}")
    with Queries() as small_page:
        get(e, f"/{sid}/issues")
    template = e.jira.projects["ABC"].issues[2]
    for n in range(120):
        extra = copy.deepcopy(template)
        extra |= {"id": str(50000 + n), "key": f"ABC-{300 + n}"}
        extra["fields"] |= {"assignee": {"accountId": f"acc-{n}", "displayName": f"P{n}"}}
        e.jira.projects["ABC"].issues.append(extra)
    due(e.tenant)
    sync(e, full=True)
    with Queries() as big:
        get(e, f"/{sid}")
    with Queries() as big_page:
        get(e, f"/{sid}/issues")
    assert (big.n, big_page.n) == (small.n, small_page.n)
