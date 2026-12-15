"""Independent breakdown review lifecycle/freshness checks on local synthetic fixtures."""

import json

import pytest

from app.api_errors import ApiError
from tests import test_breakdown_review_decisions_integration as d
from tests import test_breakdown_review_integration as rv
from tests import test_breakdown_review_reads_integration as rr
from tests.test_breakdown_generation_integration import fake  # noqa: F401
from tests.test_breakdown_review_integration import env, selected  # noqa: F401
from tests.test_documents_integration import member
from tests.test_requirements_intake_integration import drain

pytestmark = pytest.mark.integration


@pytest.mark.xfail(strict=True, reason="INPROOM-327: an old decision approves a later submission")
def test_an_old_decision_cannot_accept_a_new_submission(selected):  # noqa: F811
    e = selected
    _, _, dev, po, first = d.submitted(e)
    changes = d.decide(e, first, "request_changes", po, note="Please review this again")
    assert changes.status_code == 200, changes.text
    second = rv.submit(e, dev)
    assert second.status_code == 201, second.text
    second = second.json()
    assert second["id"] == first["id"] and second["submission"] == first["submission"] + 1
    stale = d.decide(e, first, "accept", po)
    assert stale.status_code == 409, json.dumps(
        {
            "first": {
                k: first[k] for k in ("submission", "proposal_entry", "proposal_version", "proposal_sha256")
            },
            "second": {
                k: second[k] for k in ("submission", "proposal_entry", "proposal_version", "proposal_sha256")
            },
            "decision_http_status": stale.status_code,
            "result_status": stale.json().get("status"),
        }
    )


@pytest.mark.xfail(strict=True, reason="INPROOM-328: an older approval survives a newer open review")
def test_an_older_approval_cannot_survive_a_new_open_review(selected):  # noqa: F811
    e = selected
    _, _, dev, po, first = d.submitted(e)
    accepted = d.decide(e, first, "accept", po)
    assert accepted.status_code == 200, accepted.text
    assert d.approved(e)["review"]["id"]
    second = rv.submit(e, dev)
    assert second.status_code in (200, 201), second.text
    second = second.json()
    if second["id"] == first["id"]:
        return  # unchanged content may be replayed as the already approved review
    assert second["status"] == "in_review"
    try:
        usable = d.approved(e)
    except ApiError as exc:
        assert exc.code == "APPROVAL_STALE"
        return
    pytest.fail(
        f"New pending review {second['id']} does not supersede older approved review "
        f"{usable['review']['id']}; current pending={second['proposal_sha256']}"
    )


@pytest.mark.xfail(strict=True, reason="INPROOM-329: source pins use the latest revision, not the cited one")
def test_a_changed_cited_document_cannot_be_freshly_approved(selected, fake):  # noqa: F811
    e = selected
    rr.generated(e, [("spec.md", b"# Spec\n\nQA48_RETENTION is seven years.")])
    baseline = e.q("SELECT id FROM requirement_baselines WHERE tenant_id=:t")
    cited = e.q(
        "SELECT requirements->0->'anchors'->0->>'seq' FROM requirement_baselines WHERE id=:b", b=baseline
    )
    doc = e.q("SELECT external_id FROM source_objects WHERE tenant_id=:t AND source_kind='upload'")
    replaced = e.client.put(
        f"/v1/projects/{e.pid}/documents/{doc}",
        files={"file": ("spec.md", b"# Spec\n\nQA48_RETENTION is thirty days now.")},
        headers=e.h(**{"If-Match": '"1"'}),
    )
    assert replaced.status_code == 200, replaced.text
    drain(e)
    dev = member(e, "dave", "developer")
    po = member(e, "paula", "product_owner")
    submitted = rv.submit(e, dev)
    if submitted.status_code == 409:
        return  # refusing stale source evidence at submission is also valid
    assert submitted.status_code == 201, submitted.text
    review = submitted.json()
    pinned = e.q(
        "SELECT r.seq FROM process_proposals p JOIN source_revisions r "
        "ON r.id=(p.sources->0->>'revision_id')::uuid WHERE p.instance_id=:i",
        i=review["instance_id"],
    )
    accepted = d.decide(e, review, "accept", po)
    usable = d.approved(e) if accepted.status_code == 200 else None
    assert accepted.status_code == 409, json.dumps(
        {
            "baseline_cites_document_seq": cited,
            "proposal_pins_document_seq": pinned,
            "decision_http_status": accepted.status_code,
            "result_status": accepted.json().get("status"),
            "fresh_at_use_review": str(usable["review"]["id"]) if usable else None,
        }
    )
