"""INPROOM-324 (story INPROOM-48 AC 3, 5): what changed between two breakdown submissions, item by item
and field by field, and between two revisions of a requirements baseline. Pure."""

from app.breakdown import review_diff


def item(ref, action="create", title=None, **fields):
    return {
        "ref": ref,
        "node_id": "n-" + ref,
        "kind": "story",
        "action": action,
        "title": title or ref,
        "fields": {"summary": title or ref} | fields,
        "source_refs": [],
        "withheld": False,
        "withheld_reason": None,
    }


def test_nothing_approved_before_means_every_item_is_added():
    out = review_diff.items([item("S-1"), item("S-2")], None)
    assert [i["state"] for i in out["items"]] == ["added", "added"]
    assert out["counts"] == {"added": 2, "removed": 0, "changed": 0, "unchanged": 0, "withheld": 0}


def test_items_are_added_removed_changed_field_by_field_or_unchanged():
    approved = [item("S-1"), item("S-2", title="Old"), item("S-3")]
    current = [item("S-1"), item("S-2", title="New", customfield_300="Core"), item("S-4")]
    current[0]["node_id"] = "recreated"  # not a Jira change
    out = review_diff.items(current, approved)
    assert [(i["ref"], i["state"]) for i in out["items"]] == [
        ("S-1", "unchanged"),
        ("S-2", "changed"),
        ("S-4", "added"),
        ("S-3", "removed"),
    ]
    changes = out["items"][1]["changes"]
    assert changes == [
        {"field": "title", "before": "Old", "after": "New"},
        {"field": "fields.customfield_300", "before": None, "after": "Core"},
        {"field": "fields.summary", "before": "Old", "after": "New"},
    ]
    assert out["counts"] == {"added": 1, "removed": 1, "changed": 1, "unchanged": 1, "withheld": 0}


def test_an_action_change_is_a_change():
    approved = [item("S-1")]
    reused = {
        "ref": "S-1",
        "node_id": "x",
        "kind": "story",
        "action": "reuse",
        "title": "S-1",
        "key": "ABC-1",
    }
    out = review_diff.items([reused | {"withheld": False}], approved)
    fields = {c["field"]: (c["before"], c["after"]) for c in out["items"][0]["changes"]}
    assert fields["action"] == ("create", "reuse") and fields["key"] == (None, "ABC-1")
    assert fields["fields.summary"] == ("S-1", None)


def test_a_withheld_item_shows_its_state_but_not_its_content():
    hidden = item("S-1") | {
        "title": "Withheld",
        "fields": None,
        "withheld": True,
        "withheld_reason": "hidden",
    }
    out = review_diff.items([hidden], [item("S-1", title="Secret words")])
    assert out["items"] == [
        {
            "ref": "S-1",
            "state": "withheld",
            "kind": "story",
            "action": "create",
            "title": None,
            "withheld_reason": "hidden",
            "changes": [],
        }
    ]
    assert "Secret words" not in str(out)


def req(n, text, kind="functional"):
    return {"n": n, "kind": kind, "text": text}


def test_requirements_are_compared_by_number_and_hidden_ones_never_show_text():
    before = ([req(1, "Sign in"), req(2, "Sessions end"), req(3, "Audit")], {4: "gone"})
    after = (
        [req(1, "Sign in"), req(2, "Sessions end after 30 minutes"), req(5, "Export")],
        {3: "hidden now"},
    )
    out = review_diff.requirements(before, after)
    assert out["added"] == [req(5, "Export")]
    assert out["removed"] == []  # 3 is hidden now: withheld, not removed
    assert out["changed"] == [
        {"n": 2, "before": req(2, "Sessions end"), "after": req(2, "Sessions end after 30 minutes")}
    ]
    assert out["withheld"] == [{"n": 3, "reason": "hidden now"}, {"n": 4, "reason": "gone"}]
    assert out["counts"] == {"added": 1, "removed": 0, "changed": 1}
    assert "Audit" not in str(out)
    gone = review_diff.requirements(([req(1, "a"), req(2, "b")], {}), ([req(1, "a")], {}))
    assert gone["removed"] == [req(2, "b")] and gone["counts"]["removed"] == 1
