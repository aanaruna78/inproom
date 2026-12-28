"""INPROOM-351 (story INPROOM-51 AC 1, 4, 6, 7): what the sprint board keeps of an issue, and a sprint read
that Jira refuses."""

from datetime import UTC, datetime

from app.connectors.base import NotFoundOrNoAccess, ProviderUnavailable
from app.connectors.jira import Board, Sprint
from app.sprints import sync as ss

MAPPING = {
    "fields": {
        "sprint": {"field_id": "cf_sprint"},
        "story_points": {"field_id": "cf_points"},
        "team": {"field_id": "cf_team"},
    },
    "statuses": {"10500": "done"},  # a custom status the project admin mapped
}


def issue(**fields):
    return {"id": "1", "key": "ABC-1", "fields": {"updated": "2026-12-01T10:00:00.000+0000", **fields}}


def test_cloud_issue_with_custom_status_team_and_points():
    row = ss.facts(
        issue(
            issuetype={"name": "Story"},
            parent={"key": "ABC-0"},
            status={"id": "10400", "name": "Ready for QA", "statusCategory": {"key": "indeterminate"}},
            assignee={"accountId": "acc-1", "displayName": "Ada"},
            cf_sprint=[{"id": 11, "name": "Sprint 11", "state": "closed"}, {"id": 12, "state": "active"}],
            cf_points=5,
            cf_team={"id": "t-1", "name": "Payments"},
        ),
        MAPPING,
        withheld=False,
    )
    assert row == {
        "issue_id": "1",
        "key": "ABC-1",
        "issue_type": "Story",
        "parent_key": "ABC-0",
        "status": "Ready for QA",
        "category": "in_progress",
        "assignee_id": "acc-1",
        "assignee_name": "Ada",
        "points": 5.0,
        "team": "Payments",
        "sprint_ids": ["11", "12"],
        "withheld": False,
        "updated": "2026-12-01T10:00:00.000+0000",
        "kind": "other",  # INPROOM-355: the mapping names no type for an issue type without an id
        "links": [],
    }


def test_mapped_status_data_center_sprints_and_missing_values():
    row = ss.facts(
        issue(
            status={"id": "10500", "name": "Shipped", "statusCategory": {"key": "indeterminate"}},
            cf_sprint=["com.atlassian.greenhopper.service.sprint.Sprint@1a[id=7,rapidViewId=1,state=CLOSED]"],
            cf_points=True,  # not a number
            cf_team=[{"value": "Core"}, {"value": "Ops"}],
        ),
        MAPPING,
        withheld=False,
    )
    assert (row["category"], row["status"]) == ("done", "Shipped")  # the admin's mapping wins
    assert row["sprint_ids"] == ["7"]
    assert (row["points"], row["assignee_id"], row["assignee_name"], row["team"]) == (
        None,
        None,
        None,
        "Core",
    )
    unknown = ss.facts(issue(status={"id": "9", "name": "Odd"}), {}, withheld=False)
    assert unknown["category"] == "in_progress" and unknown["sprint_ids"] == [] and unknown["team"] is None
    assert ss.facts(issue(cf_team="  Mobile "), MAPPING, withheld=False)["team"] == "Mobile"
    assert ss.facts(issue(cf_team={"title": "Web"}), MAPPING, withheld=False)["team"] == "Web"


def test_a_withheld_issue_keeps_only_its_id_and_sprints():
    row = ss.facts(
        issue(
            summary="Secret",
            status={"id": "1", "name": "To Do"},
            assignee={"accountId": "acc-1", "displayName": "Ada"},
            cf_sprint=[{"id": 12}],
            cf_points=8,
            cf_team={"name": "Payments"},
        ),
        MAPPING,
        withheld=True,
    )
    shown = {k: v for k, v in row.items() if v is not None}
    assert shown == {
        "issue_id": "1",
        "sprint_ids": ["12"],
        "withheld": True,
        "updated": "2026-12-01T10:00:00.000+0000",
        "links": [],  # INPROOM-355: no links kept either
    }


def test_jira_dates():
    assert ss._when("2026-11-15T09:30:00.000+0100") == datetime(2026, 11, 15, 8, 30, tzinfo=UTC)
    assert ss._when("2026-11-15T09:30:00Z") == datetime(2026, 11, 15, 9, 30, tzinfo=UTC)
    assert ss._when("2026-11-15") == datetime(2026, 11, 15, tzinfo=UTC)
    assert ss._when(None) is None and ss._when("soon") is None


class Provider:
    def __init__(self, fail_at=None, error=None):
        self.fail_at, self.error, self.calls = fail_at, error, []

    def _call(self, name):
        self.calls.append(name)
        if name == self.fail_at:
            raise self.error

    def boards(self, key):
        self._call("boards")
        return [Board("1", "Team board", "scrum"), Board("2", "Other", "scrum")]

    def sprints(self, board):
        self._call(f"sprints:{board.id}")
        if board.id == "1":
            return [Sprint("11", "S11", "closed", "1"), Sprint("12", "S12", "active", "1")]
        # board 2 also shows board 1's sprint 12: it stays with its own board
        return [Sprint("12", "S12", "active", "2", origin_board_id="1"), Sprint("21", "S21", "future", "2")]

    def sprint_issues(self, sprint_id):
        self._call(f"issues:{sprint_id}")
        return [("100", "10100")]


def test_read_keeps_each_sprint_once_and_reads_issues_of_active_and_future_sprints():
    p = Provider()
    got = ss.read(p, {"id": "s", "jira_key": "ABC"})
    assert [(s.id, s.board_id) for s in got.sprints] == [("11", "1"), ("12", "1"), ("21", "2")]
    assert sorted(got.members) == ["12", "21"] and got.error_code is None
    assert "issues:11" not in p.calls  # a closed sprint's issues are not re-read


def test_a_refused_or_failed_read_is_kept_not_raised():
    refused = ss.read(
        Provider("sprints:2", NotFoundOrNoAccess("no board access")), {"id": "s", "jira_key": "ABC"}
    )
    assert (refused.error_code, refused.error_message) == ("NOT_FOUND_OR_NO_ACCESS", "no board access")
    down = ss.read(
        Provider("issues:12", ProviderUnavailable("Jira is unavailable")), {"id": "s", "jira_key": "ABC"}
    )
    assert down.error_code == "PROVIDER_UNAVAILABLE"
