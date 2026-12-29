"""INPROOM-356 (story INPROOM-52 AC 1, 2, 5): the context check, with a model on a real socket.

A conflict with a project document gives review, citing the story and the document. Linked issues are
evidence. A story with no relevant document is not sent to the model. Invalid citations are dropped and
counted. The project's policy refusing the model gives a rules-only run. An outage retries, then gives a
partial run. A spent budget gives a partial run at once. A retried job never calls the model again for a
story it already stored.
"""

import json
import uuid

import pytest

from tests import test_readiness_integration as ri
from tests.fakes.models import FakeOpenAI, readiness_responder
from tests.test_document_api_integration import drain
from tests.test_documents_integration import upload
from tests.test_model_api_integration import configure, policy
from tests.test_model_budget_integration import budget
from tests.test_readiness_integration import base, by_key, every, sprint, start, work

pytestmark = pytest.mark.integration
env = ri.env
rdy = ri.rdy
REFUNDS = (
    b"# Refunds\n\nCredit notes are never issued automatically: every refund is approved by finance first."
)
LEDGER = b"# Ledger\n\nThe ledger export happens nightly and feeds the accounting system."


@pytest.fixture
def fake(monkeypatch):
    server = FakeOpenAI()
    server.script = [{"text": readiness_responder}]
    configure(monkeypatch, server)
    yield server
    server.close()


@pytest.fixture
def docs(rdy, fake):
    e = rdy
    for name, data in (("refunds.md", REFUNDS), ("ledger.md", LEDGER)):
        r = upload(e, name, data)
        assert r.status_code == 201, r.text
    drain(e)  # parsed and chunked
    return e


def evidence_of(fake, key):
    """The evidence of every readiness request about the story `key`."""
    out = []
    for _, _, body in fake.requests:
        if not body:
            continue
        user = [m for m in body["messages"] if m["role"] == "user"][-1]["content"]
        ev = json.loads(user)["evidence"]
        if ev and ev[0]["heading"].startswith(f"{key} "):
            out.append(ev)
    return out


def run_sprint(e):
    run_id = start(e, sprint_id=sprint(e)).json()["id"]
    work(e)
    run = e.client.get(f"{base(e)}/runs/{run_id}", headers=e.h()).json()
    return run, by_key(every(e, run_id)[0])


def test_a_conflict_with_a_document_needs_review_and_cites_both(docs, fake):
    e = docs
    run, s = run_sprint(e)
    assert run["status"] == "succeeded" and run["error"] is None
    assert run["model"]["task"] == "stories.readiness@1" and run["model"]["models"]
    assert "rules_only" not in run["model"] and "degraded" not in run["model"]
    assert run["counts"]["model_calls"] == 2  # RDY-13 and RDY-7: the only stories a document is about
    thirteen = s["RDY-13"]
    assert thirteen["status"] == "review"  # it was ready on the rules alone
    [conflict] = [f for f in thirteen["findings"] if f["check"] == "context"]
    assert (conflict["kind"], conflict["leads_to"]) == ("conflict", "review")
    story, document = conflict["citations"]
    assert story == {"type": "story", "key": "RDY-13", "field": "description", "criterion": 1}
    assert (document["type"], document["kind"], document["title"], document["seq"]) == (
        "document",
        "upload",
        "refunds.md",
        1,
    )
    context = next(c for c in thirteen["checks"] if c["check"] == "context")
    assert context["outcome"] == "failed" and context["reason"] == "Checked against 1 document section(s)"
    seven = s["RDY-7"]
    assert next(c for c in seven["checks"] if c["check"] == "context")["outcome"] == "passed"
    [sent] = evidence_of(fake, "RDY-7")
    assert {"source": "issue", "heading": "RDY-8 (blocks this story)", "text": "Ledger export"} in [
        {k: i[k] for k in ("source", "heading", "text")} for i in sent
    ]
    assert [i["source"] for i in sent][-1] == "document"
    ready = next(c for c in s["RDY-1"]["checks"] if c["check"] == "context")
    assert ready["outcome"] == "not_checked" and ready["reason"].startswith("No relevant project documents")
    assert evidence_of(fake, "RDY-1") == []  # never sent to the model
    assert s["RDY-1"]["status"] == "ready"


@pytest.mark.xfail(strict=True, reason="INPROOM-359: fixed in its own commit")
def test_a_story_is_not_checked_against_a_document_it_only_meets_in_the_documents_id(rdy, fake, monkeypatch):
    """INPROOM-359: refunds.md's id splits into the word `b`, and "Cycle B" (RDY-5) must not match it."""
    from tests.test_upload_id_search_integration import SPLITS, pin

    e = rdy
    pin(monkeypatch, SPLITS, uuid.UUID("5f0c9a7e-3d21-4c88-9e6b-0a1f2d3c4b5a"))
    for name, data in (("refunds.md", REFUNDS), ("ledger.md", LEDGER)):
        assert upload(e, name, data).status_code == 201
    drain(e)
    run, s = run_sprint(e)
    assert run["counts"]["model_calls"] == 2  # RDY-13 and RDY-7 only
    assert evidence_of(fake, "RDY-5") == []
    cycle = next(c for c in s["RDY-5"]["checks"] if c["check"] == "context")
    assert cycle["outcome"] == "not_checked"


def test_findings_citing_nothing_valid_are_dropped_and_counted(docs, fake):
    e = docs
    uncited = {"text": json.dumps({"findings": [{"kind": "ambiguity", "detail": "Unclear", "cites": []}]})}
    fake.script = [uncited, uncited, {"text": readiness_responder}]  # RDY-13: first answer, then its repair
    run, s = run_sprint(e)
    assert run["counts"]["findings_dropped"] == 1
    assert [f for f in s["RDY-13"]["findings"] if f["check"] == "context"] == []
    assert s["RDY-13"]["status"] == "ready"


def test_a_policy_that_refuses_the_model_gives_a_rules_only_run(docs, fake):
    e = docs
    policy(e, "local_only")  # the only model is a cloud model
    run, s = run_sprint(e)
    assert run["status"] == "succeeded"
    assert run["model"]["rules_only"]["code"] == "MODEL_POLICY_DENIED"
    assert fake.requests == []  # nothing left INPROOM
    reasons = {c["reason"] for st in s.values() for c in st["checks"] if c["check"] == "context"}
    assert "The project's model policy does not allow a model for this check" in reasons
    assert run["counts"]["context_not_checked"] == 0


def test_an_outage_is_retried_then_the_run_is_partial(docs, fake):
    e = docs
    fake.script = [{"status": 503}]
    outcomes = [work_again(e, first=True)] + [work_again(e) for _ in range(3)]
    run = e.client.get(f"{base(e)}/runs", headers=e.h()).json()["items"][0]
    assert run["status"] == "partial", outcomes
    assert run["model"]["degraded"]["code"] == "MODEL_OVERLOADED"
    s = by_key(every(e, run["id"])[0])
    reason = next(c for c in s["RDY-13"]["checks"] if c["check"] == "context")["reason"]
    assert "MODEL_OVERLOADED" in reason and "remaining stories" in reason
    # every story from the outage on was not searched, so each counts, not only those with documents
    assert run["counts"]["context_not_checked"] == missed(s, reason) >= 2
    assert len(s) == 10  # every story still has its rules result
    assert e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='readiness.run.partial'") == 1


def missed(stories, reason):
    hit = [c for st in stories.values() for c in st["checks"] if c["check"] == "context"]
    return sum(c["reason"] == reason for c in hit)


def work_again(e, first=False):
    if first:
        start(e, sprint_id=sprint(e))
    return work(e)["result"]


def test_a_spent_budget_gives_a_partial_run_at_once(docs, fake):
    e = docs
    budget(e, 1)
    run, s = run_sprint(e)
    assert run["status"] == "partial" and run["model"]["degraded"]["code"] == "MODEL_BUDGET_EXCEEDED"
    assert fake.requests == []
    reason = next(c for c in s["RDY-13"]["checks"] if c["check"] == "context")["reason"]
    assert run["counts"]["context_not_checked"] == missed(s, reason) >= 2


def test_a_retried_job_does_not_ask_the_model_again_for_a_stored_story(docs, fake):
    e = docs
    fake.script = [{"text": readiness_responder}, {"status": 503}]  # RDY-13 answers; then an outage
    run_id = start(e, sprint_id=sprint(e)).json()["id"]
    assert work(e)["result"]["retry"] == "MODEL_OVERLOADED"
    assert e.q("SELECT count(*) FROM readiness_results WHERE run_id=:r", r=run_id) >= 1
    fake.script = [{"text": readiness_responder}]
    work(e)
    run = e.client.get(f"{base(e)}/runs/{run_id}", headers=e.h()).json()
    assert run["status"] == "succeeded" and run["counts"]["context_not_checked"] == 0
    assert len(evidence_of(fake, "RDY-13")) == 1  # asked once, kept once
    s = by_key(every(e, run_id)[0])
    assert len([f for f in s["RDY-13"]["findings"] if f["kind"] == "conflict"]) == 1
