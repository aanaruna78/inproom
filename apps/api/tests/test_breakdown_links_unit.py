"""INPROOM-339 (story INPROOM-50 AC 2, 4, 5): when a Jira issue counts as changed since it was published."""

from app.breakdown import links


def adf(text):
    return {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
    }


SOURCE = {"jira_key": "ABC", "security": {}}
LINK = {"jira_key": "ABC-1", "baseline": {}}
KNOWN = {
    "content": {"summary": "Pay", "description": adf("Pay an invoice"), "cf": "Core"},
    "parent": "ABC-9",
    "type": "10001",
}


def issue(key="ABC-1", **fields):
    base = {
        "project": {"key": "ABC"},
        "summary": "Pay",
        "description": adf("Pay  an invoice"),
        "cf": {"id": "7", "value": "Core"},
        "parent": {"key": "ABC-9"},
        "issuetype": {"id": "10001", "name": "Story"},
        "status": {"name": "To Do"},
        "updated": "2026-12-20T10:00:00.000+0000",
    }
    return {"id": "30001", "key": key, "fields": base | fields}


def test_text_matches_an_option_or_a_number_and_empty_is_empty():
    assert links.same("Core", {"id": "7", "value": "Core"}) and links.same("7", {"id": "7", "value": "Core"})
    assert not links.same("Core", {"id": "8", "value": "Edge"})
    assert links.same("5", 5.0) and not links.same("5", 6) and not links.same("five", 5)
    assert links.same(None, "") and links.same(adf(""), None) and not links.same("x", None)


def test_the_same_issue_is_in_sync_and_its_status_never_matters():
    out = links.judge(LINK, KNOWN, SOURCE, issue(status={"name": "Done"}))
    assert (out["state"], out["differences"], out["live_status"]) == ("in_sync", [], "Done")


def test_every_tracked_difference_is_named():
    out = links.judge(
        LINK,
        KNOWN,
        SOURCE,
        issue(summary="Paid", cf=None, parent={"key": "ABC-8"}, issuetype={"id": "10003", "name": "Task"}),
    )
    assert out["state"] == "changed" and out["differences"] == ["cf", "summary", "parent", "issuetype"]
    assert out["live"]["summary"] == "Paid" and out["live"]["parent"] == "ABC-8"


def test_where_inproom_did_not_write_the_parent_or_type_the_first_check_is_the_baseline():
    reused = {"content": {}}
    first = links.judge(LINK, reused, SOURCE, issue())
    assert first["state"] == "in_sync" and first["baseline"] == {"parent": "ABC-9", "issuetype": "10001"}
    later = links.judge(
        LINK | {"baseline": first["baseline"]}, reused, SOURCE, issue(summary="Any", parent=None)
    )
    assert later["differences"] == ["parent"]  # its summary is not INPROOM's


def test_gone_moved_and_secured_issues_keep_no_value():
    gone = links.judge(LINK, KNOWN, SOURCE, None)
    moved = links.judge(LINK, KNOWN, SOURCE, issue("XYZ-4", project={"key": "XYZ"}))
    secured = links.judge(LINK, KNOWN, SOURCE, issue("XYZ-4", security={"name": "Board only"}))
    assert (gone["state"], moved["state"], secured["state"]) == ("missing", "moved", "withheld")
    assert moved["moved_to"] == "XYZ-4" and secured["moved_to"] is None and "XYZ" not in secured["reason"]
    assert all(x["live"] is None and x["differences"] == [] for x in (gone, moved, secured))
