"""INPROOM-356 (story INPROOM-52 AC 3): the context check's pure parts.

The evidence a story gives (summary, description paragraphs, criteria, linked issues, documents) with its
citations; what is sent is scrubbed of secrets; the check refuses uncited findings and a conflict that does
not cite both sides on the first answer; `accept` drops what still cites nothing valid, deduplicates and
scrubs; how model errors stop a run; the linked issues a reader may see; the golden runner and scorer.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.api_errors import ApiError
from app.models import evaluation
from app.readiness import context as rc
from app.readiness import model as rm
from app.readiness.rules import Story

TOKEN = "ghp_" + "a" * 36


def story(**kw):
    base = {
        "issue_id": "1",
        "key": "ABC-1",
        "summary": "Refund an order",
        "description": "Finance approves refunds.\n\nThe customer gets a credit note.",
        "criteria": ["A refund over 100 EUR waits for approval", "The customer is emailed"],
        "criteria_from": "field",
        "points": 3.0,
        "points_mapped": True,
    }
    return Story(**(base | kw))


def hit(text="Credit notes are never issued automatically."):
    citation = SimpleNamespace(
        kind="upload", source_id="s-1", external_id="refunds.md", seq=0, anchor="refunds"
    )
    return SimpleNamespace(citation=citation, title="Refunds", path=["Policy"], text=text)


def evidence(**kw):
    ev = rm.Evidence()
    rm.story_items(ev, story(**kw))
    rm.issue_items(ev, [("ABC-2", "blocks this story", "Ledger export")])
    rm.document_items(ev, [hit()])
    return ev


def out(*findings):
    return rm.ReadinessOutput.model_validate({"findings": list(findings)})


def test_the_evidence_numbers_the_story_its_issues_and_documents_with_their_citations():
    ev = evidence()
    assert [i["source"] for i in ev.items] == ["story"] * 5 + ["issue", "document"]
    assert ev.items[3]["heading"] == "ABC-1 acceptance criterion 1"
    assert ev.citations[3] == {
        "type": "story",
        "key": "ABC-1",
        "field": "acceptance_criteria",
        "criterion": 1,
    }
    assert ev.citations[1] == {"type": "story", "key": "ABC-1", "field": "description", "item": 1}
    assert ev.citations[5] == {"type": "issue", "key": "ABC-2", "relation": "blocks this story"}
    assert ev.items[6]["heading"] == "Refunds > Policy" and ev.citations[6]["external_id"] == "refunds.md"
    assert ev.documents == 1
    # criteria taken from the description cite the description
    assert evidence(criteria_from="description").citations[3]["field"] == "description"


def test_blank_text_is_not_evidence_and_long_text_is_cut():
    ev = rm.Evidence()
    rm.story_items(ev, story(description="   \n\n  ", criteria=[]))
    assert len(ev.items) == 1
    ev.add("document", "x", "word " * 1000, {})
    assert len(ev.items[1]["text"]) == rm.MAX_TEXT


def test_what_is_sent_is_scrubbed_and_counted():
    ev = evidence(description=f"Use the token {TOKEN} to call the ledger.")
    request, redactions = rm.request(ev)
    body = request.messages[1].text
    assert TOKEN not in body and "[REDACTED:GITHUB_TOKEN]" in body
    assert redactions == {"GITHUB_TOKEN": 1}
    items = json.loads(body)["evidence"]
    assert [i["id"] for i in items] == list(range(1, len(ev.items) + 1))
    assert request.messages[0].text.startswith("You check whether one Jira story is ready")


def test_the_query_is_the_summary_and_criteria_without_search_syntax():
    q = rm.query(story(summary='Refund "fast" -order'))
    assert '"' not in q and "-" not in q and "approval" in q


def test_the_first_answer_must_cite_and_a_conflict_must_cite_both_sides():
    ev = evidence()
    check = rm.check(ev)
    with pytest.raises(ValueError, match="cite at least one"):
        check(out({"kind": "ambiguity", "detail": "x", "cites": []}))
    check = rm.check(ev)
    with pytest.raises(ValueError, match="story and the document"):
        check(out({"kind": "conflict", "detail": "x", "cites": [1, 6]}))  # story and issue only
    check = rm.check(ev)
    check(out({"kind": "conflict", "detail": "x", "cites": [1, 7]}))
    for bad in ({"cites": [99]}, {"detail": "  "}, {"detail": "a\x00b"}):
        with pytest.raises(ValueError):
            rm.check(ev)(out({"kind": "ambiguity", "detail": "x", "cites": [1]} | bad))


def test_the_repair_may_still_miss_a_citation_and_accept_drops_it():
    ev = evidence()
    check = rm.check(ev)
    with pytest.raises(ValueError):
        check(out({"kind": "ambiguity", "detail": "x", "cites": []}))
    check(out({"kind": "ambiguity", "detail": "x", "cites": []}))  # the second answer is let through
    findings, dropped = rm.accept(
        ev,
        out(
            {"kind": "ambiguity", "detail": "x", "cites": []},
            {"kind": "conflict", "detail": "only the story", "cites": [1]},
            {"kind": "missing_context", "detail": f"Ask  finance {TOKEN}", "cites": [4, 4, 2]},
            {"kind": "missing_context", "detail": f"Ask finance {TOKEN}", "cites": [3]},
            {"kind": "possible_dependency", "detail": "The ledger migration", "cites": [6]},
        ),
    )
    assert dropped == 2
    assert [(f.kind, f.leads_to) for f in findings] == [
        ("missing_context", "clarification"),
        ("possible_dependency", "review"),
    ]
    assert findings[0].detail == "Ask finance [REDACTED:GITHUB_TOKEN]"
    assert findings[0].citations == [ev.citations[1], ev.citations[3]]
    assert all(f.check == "context" for f in findings)


@pytest.mark.parametrize(
    ("status", "code", "extra", "mode"),
    [
        (400, "MODEL_NOT_CONFIGURED", {}, "rules_only"),
        (403, "MODEL_POLICY_DENIED", {}, "rules_only"),
        (409, "MODEL_KEY_UNAVAILABLE", {}, "rules_only"),
        (403, "FORBIDDEN", {}, "revoked"),
        (404, "NOT_FOUND", {}, "revoked"),
        (409, "PROJECT_ARCHIVED", {}, "revoked"),
        (429, "MODEL_BUDGET_EXCEEDED", {}, "partial"),
        (503, "MODEL_OVERLOADED", {"retryable": True}, "retry"),
        (503, "MODEL_UNAVAILABLE", {"retryable": True}, "retry"),
        (422, "MODEL_OUTPUT_INVALID", {}, "story"),
        (422, "MODEL_REFUSED", {}, "story"),
    ],
)
def test_model_errors_are_classified_for_the_run(status, code, extra, mode):
    exc = ApiError(status, code, code)
    exc.extra.update(extra)
    assert rc.classify(exc) == mode


def test_linked_issues_are_those_the_reader_may_see_with_their_titles():
    known = {
        "2": {"key": "ABC-2"},
        "3": {"key": "ABC-3", "withheld": True},
        "4": {"key": "ABC-4"},
        "5": {"key": "ABC-5"},
    }
    titles = {"2": "Ledger export", "4": "Credit notes", "5": "Epic: refunds"}
    deps = {
        "blockers": [{"issue_id": "2", "key": "ABC-2"}, {"issue_id": "3", "key": "ABC-3"}],
        "blocking": [],
        "related": [{"key": "ABC-4", "type": "Relates"}, {"key": "ABC-3", "type": "Relates"}],
        "parent_key": "ABC-5",
    }
    assert rc.linked(deps, known, titles) == [
        ("ABC-2", "blocks this story", "Ledger export"),
        ("ABC-4", "Relates", "Credit notes"),
        ("ABC-5", "parent", "Epic: refunds"),
    ]


def test_the_golden_runner_and_scorer():
    case = {
        "evidence": [
            {"source": "story", "heading": "S summary", "text": "Store refunds in MongoDB"},
            {"source": "document", "heading": "Architecture", "text": "All data lives in PostgreSQL."},
        ]
    }
    request, output, check, score = evaluation._runner("stories.readiness@1", case)
    assert output is rm.ReadinessOutput and score is evaluation.score_readiness
    assert json.loads(request.messages[1].text)["evidence"][1]["id"] == 2
    conflict = out({"kind": "conflict", "detail": "MongoDB against PostgreSQL", "cites": [1, 2]})
    check(conflict)
    assert score({"findings": ["conflict"], "cites": [1, 2]}, conflict) is None
    assert score({"findings": ["ambiguity"]}, conflict) == "no ambiguity finding"
    assert score({"not_findings": ["conflict"]}, conflict).startswith("a conflict finding")
    assert score({"clean": True}, conflict).startswith("1 finding")
    assert score({"cites": [3]}, conflict) == "does not cite [3]"
    assert "'MongoDB'" in score({"not_contains": ["MongoDB"]}, conflict)
    assert score({"clean": True}, out()) is None


def test_the_task_is_registered_with_its_prompt_hash():
    from app.models.tasks import TASKS

    assert TASKS["stories.readiness@1"] is rm.STORIES_READINESS
    lock = json.loads((Path(__file__).parents[1] / "evals" / "prompts.lock.json").read_text())
    assert lock["stories.readiness@1"]["prompt_sha256"] == rm.STORIES_READINESS.prompt_sha256
