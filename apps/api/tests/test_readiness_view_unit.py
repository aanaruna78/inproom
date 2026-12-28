"""INPROOM-357 (story INPROOM-52 AC 3, 5, 6): what a reader sees of a stored result, pure.

Findings citing an issue or document the reader can no longer see are hidden and counted; dependencies,
the parent and cycle members likewise; staleness of the story and of cited documents; an override in force,
lapsed, or absent.
"""

from app.readiness import view

KEYS = {"ABC-1", "ABC-2", "ABC-4"}
IDS = {"1", "2", "4"}
DOCS = {"obj-1": "rev-1"}


def finding(*citations):
    return {
        "n": 1,
        "check": "x",
        "kind": "k",
        "leads_to": "review",
        "detail": "d",
        "citations": list(citations),
    }


def doc(object_id="obj-1", revision_id="rev-1"):
    return {
        "type": "document",
        "object_id": object_id,
        "revision_id": revision_id,
        "source_id": "s",
        "external_id": "e",
    }


def test_findings_citing_what_the_reader_cannot_see_are_hidden_and_counted():
    keep = [
        finding({"type": "story", "key": "ABC-1"}),
        finding({"type": "issue", "key": "ABC-2"}, doc()),
        finding(),  # cites nothing (a hidden blocker's count)
        # cited before revisions were pinned
        finding({"type": "document", "source_id": "s", "external_id": "e"}),
    ]
    drop = [
        finding({"type": "issue", "key": "ABC-3"}),
        finding({"type": "story", "key": "ABC-1"}, doc("obj-9")),
    ]
    shown, hidden = view.shown(keep + drop, KEYS, DOCS)
    assert shown == keep and hidden == 2


def test_dependencies_on_issues_withheld_since_are_removed_and_counted():
    deps = {
        "blockers": [{"issue_id": "2", "key": "ABC-2"}, {"issue_id": "3", "key": "ABC-3"}],
        "blocking": [{"issue_id": "5", "key": "ABC-5"}],
        "related": [{"type": "Relates", "key": "ABC-4"}, {"type": "Relates", "key": "ABC-6"}],
        "parent_key": "ABC-7",
        "cycle": {"keys": ["ABC-1", "ABC-3", "ABC-1"], "hidden": 1},
        "hidden_blockers": {"withheld": 1, "outside": 0},
    }
    out, removed = view.dependencies(deps, IDS, KEYS)
    assert [b["key"] for b in out["blockers"]] == ["ABC-2"] and out["blocking"] == []
    assert [r["key"] for r in out["related"]] == ["ABC-4"] and out["parent_key"] is None
    assert out["cycle"] == {"keys": ["ABC-1", "ABC-1"], "hidden": 2}
    assert removed == 4 and out["hidden_blockers"] == deps["hidden_blockers"]
    assert deps["blockers"][1]["key"] == "ABC-3"  # the stored detail is not changed
    assert view.dependencies({}, IDS, KEYS)[1] == 0


def test_stale_when_the_story_or_a_cited_document_changed():
    result = {"revision_sha256": "a"}
    fresh = [finding(doc())]
    assert view.stale(result, "a", fresh, DOCS) == {"story": False, "documents": 0, "any": False}
    assert view.stale(result, "b", fresh, DOCS) == {"story": True, "documents": 0, "any": True}
    assert view.stale(result, None, [], {})["story"] is True  # the record is gone
    # never stored: nothing to compare
    assert view.stale({"revision_sha256": None}, None, [], {})["story"] is False
    changed = [finding(doc()), finding(doc(revision_id="rev-0")), finding(doc("obj-2"))]
    assert view.stale(result, "a", changed, DOCS)["documents"] == 2  # replaced since, and gone
    assert view.stale(result, "a", [finding(doc()), finding(doc("obj-2"))], DOCS)["documents"] == 1  # gone


def test_an_override_holds_for_its_revision_only():
    held = {"revision_sha256": "a"}
    assert view.effective("review", None, "a") == ("review", False)
    assert view.effective("review", held, "a") == ("ready", False)
    assert view.effective("clarification", held, "b") == ("clarification", True)
    assert view.effective("review", held, None) == ("review", True)
