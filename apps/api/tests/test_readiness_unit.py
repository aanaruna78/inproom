"""INPROOM-355 (story INPROOM-52 AC 1, 2): the readiness rules and the dependency graph, pure.

Missing, untestable and vague acceptance criteria (from the mapped field or the description), thin
descriptions, missing estimates (and no points field mapped), the status order, cycles of two and three and a
self-link, open blockers by where they are planned, and blockers the reader cannot see (only counted).
"""

from app.readiness import graph as dep
from app.readiness import rules
from app.readiness.run import assess, fingerprint
from app.sprints.sync import links as fact_links

MAPPING = {
    "fields": {
        "acceptance_criteria": {"field_id": "customfield_10050"},
        "story_points": {"field_id": "customfield_10016"},
    }
}
LONG = "Customers receive their invoice as a PDF by email after the billing run completes each month."


def record(**fields):
    base = {"summary": "Send invoice", "description": LONG, "customfield_10016": 3}
    return {"id": "1", "key": "ABC-1", "fields": base | fields}


def kinds(findings):
    return [f.kind for f in findings]


# ---------------------------------------------------------------- the story's own rules


def test_a_complete_story_passes_its_own_checks():
    story = rules.story(
        record(customfield_10050="Given an invoice, when sent, then the customer gets a PDF"), MAPPING
    )
    checks, findings = rules.check(story)
    assert findings == []
    assert [(c.check, c.outcome) for c in checks] == [
        ("criteria", "passed"),
        ("description", "passed"),
        ("estimate", "passed"),
    ]
    assert story.criteria_from == "field"


def test_no_criteria_anywhere_needs_clarification():
    checks, findings = rules.check(rules.story(record(), MAPPING))
    assert kinds(findings) == ["missing_criteria"]
    assert (
        findings[0].leads_to == "clarification" and findings[0].citations[0]["field"] == "acceptance_criteria"
    )
    assert rules.status(findings) == "clarification"


def test_criteria_are_read_from_a_description_section_when_the_field_is_empty():
    text = (
        LONG + "\nAcceptance criteria:\n- The PDF is attached within 5 minutes\n- It is fast\nNotes\nsee wiki"
    )
    story = rules.story(record(description=text), MAPPING)
    assert story.criteria_from == "description"
    assert story.criteria == ["The PDF is attached within 5 minutes", "It is fast"]
    assert "see wiki" in story.description and "attached" not in story.description
    _, findings = rules.check(story)
    assert kinds(findings) == ["untestable_criterion"]
    assert "criterion 2" in findings[0].detail and findings[0].citations[0] == {
        "type": "story",
        "key": "ABC-1",
        "field": "description",
        "item": 2,
    }


def test_vague_wording_is_fine_when_something_measurable_pins_it():
    assert rules.untestable("The export is fast: within 2 seconds for 1000 rows") is None
    assert "vague" in rules.untestable("The export should be quick and user-friendly")
    assert rules.untestable("Works") == "too short to test"


def test_a_thin_or_missing_description_needs_clarification():
    criteria = "Given a, when b, then c happens"
    _, findings = rules.check(
        rules.story(record(description="Invoice PDF", customfield_10050=criteria), MAPPING)
    )
    assert kinds(findings) == ["too_little_text"]
    _, findings = rules.check(rules.story(record(description=None, customfield_10050=criteria), MAPPING))
    assert kinds(findings) == ["missing_description"]


def test_a_missing_estimate_needs_clarification_unless_no_points_field_is_mapped():
    criteria = "Given a, when b, then c happens"
    checks, findings = rules.check(
        rules.story(record(customfield_10016=None, customfield_10050=criteria), MAPPING)
    )
    assert kinds(findings) == ["not_estimated"]
    no_points = {"fields": {"acceptance_criteria": {"field_id": "customfield_10050"}}}
    checks, findings = rules.check(rules.story(record(customfield_10050=criteria), no_points))
    assert findings == []
    assert ("estimate", "not_checked") in [(c.check, c.outcome) for c in checks]


def test_adf_descriptions_are_read_as_text():
    adf = {
        "type": "doc",
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": LONG}]},
            {"type": "heading", "content": [{"type": "text", "text": "Acceptance criteria"}]},
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": "Given a bill, when sent, then it arrives"}],
            },
        ],
    }
    story = rules.story(record(description=adf), {"fields": {}})
    assert (
        story.criteria == ["Given a bill, when sent, then it arrives"]
        and story.criteria_from == "description"
    )


def test_review_outranks_clarification_and_nothing_is_ready():
    c = rules.Finding("criteria", "x", "clarification", "d")
    r = rules.Finding("dependencies", "y", "review", "d")
    assert rules.status([c, r]) == "review"
    assert rules.status([c]) == "clarification"
    assert rules.status([]) == "ready"


# ---------------------------------------------------------------- the graph


def fact(iid, key, category="todo", sprints=(), links=(), withheld=False):
    return {
        "issue_id": iid,
        "key": None if withheld else key,
        "category": None if withheld else category,
        "status": None if withheld else category.title(),
        "sprint_ids": list(sprints),
        "withheld": withheld,
        "links": [] if withheld else list(links),
        "parent_key": None,
    }


def blocks(target, direction="outward", name="Blocks"):
    return {"type": name, "direction": direction, "target_id": target, "target_key": None}


def test_links_are_read_from_both_ends_into_one_edge():
    g = dep.build(
        [
            fact("1", "A-1", links=[blocks("2")]),
            fact("2", "A-2", links=[blocks("1", "inward"), blocks("3", name="Relates")]),
            fact("3", "A-3"),
        ]
    )
    assert g.edges == {("1", "2")}
    assert g.related == {"2": [blocks("3", name="Relates")]}
    assert g.cyclic == {}


def test_cycles_of_two_and_three_and_a_self_link_are_found():
    two = dep.build([fact("1", "A-1", links=[blocks("2")]), fact("2", "A-2", links=[blocks("1")])])
    assert set(two.cyclic) == {"1", "2"}
    assert dep.cycle_path(two, "1") == ["1", "2", "1"]
    three = dep.build(
        [
            fact("1", "A-1", links=[blocks("2")]),
            fact("2", "A-2", links=[blocks("3")]),
            fact("3", "A-3", links=[blocks("1")]),
            fact("4", "A-4", links=[blocks("1")]),  # blocks the cycle, not in it
        ]
    )
    assert set(three.cyclic) == {"1", "2", "3"}
    assert dep.cycle_path(three, "2") == ["2", "3", "1", "2"]
    me = dep.build([fact("5", "A-5", links=[blocks("5")])])
    assert dep.cycle_path(me, "5") == ["5", "5"]
    _, findings, detail = dep.check(three, "2", "A-2", None, {})
    assert kinds(findings) == ["cycle"]  # its blocker A-1 is in the cycle: reported once, as the cycle
    cycle = findings[0]
    assert "A-2 \u2192 A-3 \u2192 A-1 \u2192 A-2" in cycle.detail and cycle.leads_to == "review"
    assert detail["cycle"] == {"keys": ["A-2", "A-3", "A-1", "A-2"], "hidden": 0}


def test_open_blockers_say_where_they_are_planned_and_done_ones_pass():
    states = {"12": "active", "13": "future", "14": "active"}
    g = dep.build(
        [
            fact("1", "A-1", sprints=["12"]),
            fact("2", "A-2", sprints=["12"], links=[blocks("1", "inward")]),
            fact("3", "A-3", sprints=["13"], links=[blocks("9")]),
            fact("4", "A-4", sprints=["14"], links=[blocks("9")]),
            fact("5", "A-5", links=[blocks("9")]),
            fact("6", "A-6", category="done", links=[blocks("9")]),
            fact("9", "A-9", sprints=["12"]),
        ]
    )
    check, findings, detail = dep.check(g, "9", "A-9", "12", states)
    assert check.outcome == "failed"
    assert [f.detail for f in findings] == [
        "Blocked by A-3, which is not done (planned for a later sprint)",
        "Blocked by A-4, which is not done (in another active sprint)",
        "Blocked by A-5, which is not done (in no sprint)",
    ]
    assert [(b["key"], b["where"]) for b in detail["blockers"]] == [
        ("A-3", "later_sprint"),
        ("A-4", "other_sprint"),
        ("A-5", "no_sprint"),
        ("A-6", "done"),
    ]
    _, same, _ = dep.check(g, "2", "A-2", "12", states)
    assert [f.detail for f in same] == ["Blocked by A-1, which is not done (in the same sprint)"]
    assert dep.check(g, "6", "A-6", "12", states)[0].outcome == "passed"


def test_blockers_the_reader_cannot_see_are_only_counted():
    g = dep.build(
        [
            fact("1", "A-1", links=[blocks("7", "inward"), blocks("8", "inward")]),
            fact("7", "A-7", withheld=True),
        ]
    )
    _, findings, detail = dep.check(g, "1", "A-1", None, {})
    assert kinds(findings) == ["hidden_blocker"]
    assert findings[0].detail.startswith(
        "Blocked by 2 issue(s) you cannot see here (1 withheld by their security"
    )
    assert "A-7" not in findings[0].detail and findings[0].citations == []
    assert detail["hidden_blockers"] == {"withheld": 1, "outside": 1} and detail["blockers"] == []


def test_a_cycle_through_a_hidden_issue_counts_it_without_its_key():
    g = dep.build(
        [fact("1", "A-1", links=[blocks("7"), blocks("7", "inward")]), fact("7", "A-7", withheld=True)]
    )
    _, findings, detail = dep.check(g, "1", "A-1", None, {})
    cycle = next(f for f in findings if f.kind == "cycle")
    assert "(an issue you cannot see)" in cycle.detail and "A-7" not in cycle.detail
    assert detail["cycle"] == {"keys": ["A-1", "A-1"], "hidden": 1}


# ---------------------------------------------------------------- facts and a whole story


def test_fact_links_keep_type_direction_and_target():
    raw = [
        {"id": "1", "type": {"name": "Blocks"}, "outwardIssue": {"id": "20003", "key": "ABC-3"}},
        {"id": "2", "type": {"name": "Relates"}, "inwardIssue": {"id": "20005", "key": "ABC-5"}},
        {"id": "3", "type": {"name": "Blocks"}},  # malformed: no side
        "junk",
    ]
    assert fact_links(raw) == [
        {"type": "Blocks", "direction": "outward", "target_id": "20003", "target_key": "ABC-3"},
        {"type": "Relates", "direction": "inward", "target_id": "20005", "target_key": "ABC-5"},
    ]


def test_a_story_without_a_stored_record_needs_review_and_says_why():
    g = dep.build([fact("1", "A-1")])
    out = assess(None, {"issue_id": "1", "key": "A-1"}, MAPPING, g, None, {})
    assert out["status"] == "review"
    assert [f.kind for f in out["findings"]] == ["content_unavailable"]
    assert [(c["check"], c["outcome"]) for c in out["checks"]] == [
        ("criteria", "not_checked"),
        ("description", "not_checked"),
        ("estimate", "not_checked"),
        ("dependencies", "passed"),
        ("context", "not_checked"),
    ]


def test_the_fingerprint_depends_on_the_pinned_revisions_only():
    a = [{"issue_id": "1", "sha256": "x"}, {"issue_id": "2", "sha256": "y"}]
    assert fingerprint(a) == fingerprint(list(reversed(a)))
    assert fingerprint(a) != fingerprint([{"issue_id": "1", "sha256": "x"}, {"issue_id": "2", "sha256": "z"}])
