"""INPROOM-306 (story INPROOM-46): the rule checks, the task's output check and what is kept of a model
answer."""

import pytest

from app.models import tasks
from app.requirements import analysis as an
from app.requirements import rules


def r(n, text, kind="functional", confidence="high", anchors=None):
    return {
        "n": n,
        "kind": kind,
        "text": text,
        "confidence": confidence,
        "anchors": anchors or [{"kind": "text"}],
    }


@pytest.mark.parametrize(
    ("text", "testable"),
    [
        ("Users are signed out after 30 minutes", True),
        ("Search answers within 2 seconds", True),
        ("At least 3 approvers sign off", True),
        ("Given a user, when they log in, then they see the dashboard", True),
        ("Provide an approval dashboard", False),
        ("The system shows orders", False),
    ],
)
def test_testable_criteria(text, testable):
    assert rules.testable(text, []) is testable


def test_an_acceptance_section_makes_a_requirement_testable():
    assert rules.testable("Show orders", ["Acceptance criteria"])


def test_vague_words_are_quoted_once_each():
    assert rules.vague_words("Fast, fast and user-friendly, etc. TBD") == [
        "fast",
        "user-friendly",
        "etc",
        "tbd",
    ]
    assert rules.vague_words("breakfast is steadfast") == []


def test_short_input_without_documents_is_insufficient_but_still_checked():
    out = rules.check(
        [r(1, "Provide an approval dashboard")], typed_text="Provide an approval dashboard", documents=0
    )
    kinds = [f.kind for f in out]
    assert kinds[:2] == ["insufficient_detail", "missing_acceptance_criteria"]
    assert kinds.count("missing_constraint") == 5
    assert out[1].requirements == [1] and out[1].anchors == [{"kind": "text"}]
    assert "insufficient_detail" not in [f.kind for f in rules.check([], typed_text="x", documents=1)]


def test_duplicates_low_confidence_and_covered_categories():
    reqs = [
        r(1, "Users sign in with SSO within 2 seconds", anchors=[{"a": 1}]),
        r(2, "users sign in with SSO, within 2 seconds!", anchors=[{"a": 2}]),
        r(3, "Keep audit records for 7 years for compliance and privacy", "constraint", "low"),
        r(4, "The service has 99.9% uptime", "non_functional"),
    ]
    out = rules.check(reqs, typed_text="", documents=1)
    dup = [f for f in out if f.kind == "duplicate"]
    assert len(dup) == 1 and dup[0].requirements == [1, 2] and dup[0].anchors == [{"a": 1}, {"a": 2}]
    assert [f.requirements for f in out if f.kind == "low_confidence"] == [[3]]
    assert [f.kind for f in out if f.kind == "missing_constraint"] == []  # every category is mentioned


def test_near_duplicates_need_high_overlap():
    assert rules.overlap("export orders as csv", "export orders as csv files") >= 0.8
    assert rules.overlap("export orders as csv", "import users from ldap") == 0.0


def test_the_first_answer_must_cite_everything_the_repair_may_not():
    check = tasks.analyze_check(3)
    uncited = tasks.AnalyzeOutput(
        requirements=[tasks.AnalyzedRequirement(text="x", kind="functional", confidence="high", cites=[])],
        findings=[],
    )
    with pytest.raises(ValueError, match="at least one citation"):
        check(uncited)
    check(uncited)  # the repair: accepted, the caller drops it
    for bad in (
        tasks.AnalyzeOutput(
            requirements=[
                tasks.AnalyzedRequirement(text="x", kind="functional", confidence="high", cites=[4])
            ],
            findings=[],
        ),
        tasks.AnalyzeOutput(
            requirements=[
                tasks.AnalyzedRequirement(text=" ", kind="functional", confidence="high", cites=[1])
            ],
            findings=[],
        ),
        tasks.AnalyzeOutput(
            requirements=[],
            findings=[tasks.AnalyzedFinding(kind="ambiguity", detail="a\x00b", cites=[1])],
        ),
    ):
        with pytest.raises(ValueError):
            tasks.analyze_check(3)(bad)
    one_sided = tasks.AnalyzeOutput(
        requirements=[], findings=[tasks.AnalyzedFinding(kind="conflict", detail="x", cites=[1, 1])]
    )
    with pytest.raises(ValueError, match="both items"):
        tasks.analyze_check(3)(one_sided)


def test_cites_become_the_items_anchors_and_uncited_output_is_flagged():
    items = [{"anchor": {"kind": "text", "paragraph": i}} for i in range(1, 6)]
    out = tasks.AnalyzeOutput(
        requirements=[
            tasks.AnalyzedRequirement(text=" A ", kind="functional", confidence="high", cites=[1, 1, 2]),
            tasks.AnalyzedRequirement(text="B", kind="constraint", confidence="low", cites=[]),
        ],
        findings=[
            tasks.AnalyzedFinding(kind="open_question", detail="Q", cites=[2]),
            tasks.AnalyzedFinding(kind="ambiguity", detail="R", cites=[]),
        ],
    )
    reqs, found = an.accept(out, 2, items)  # the second batch: its id 1 is item 3
    assert reqs == [
        {
            "kind": "functional",
            "text": "A",
            "confidence": "high",
            "anchors": [{"kind": "text", "paragraph": 3}, {"kind": "text", "paragraph": 4}],
        }
    ]
    assert [f.kind for f in found] == ["uncited", "open_question", "uncited"]
    assert found[1].anchors == [{"kind": "text", "paragraph": 4}]


def test_paragraphs_and_batches():
    assert an.paragraphs("a\n\n\n b \n\n  \n\nc\nd") == ["a", "b", "c\nd"]
    items = [{"i": i} for i in range(tasks.ANALYZE_BATCH * 2 + 1)]
    assert [(o, len(b)) for o, b in an.batches(items)] == [(0, 80), (80, 80), (160, 1)]
