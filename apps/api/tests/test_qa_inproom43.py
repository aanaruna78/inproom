"""Independent INPROOM-43 QA: durable hashes, historical reads, and JSON boundaries."""

import pytest

from app.processes import proposals
from tests.test_confluence_sources_integration import env  # noqa: F401
from tests.test_model_api_integration import e  # noqa: F401
from tests.test_process_approvals_integration import leads, vote
from tests.test_process_proposals_integration import at_check, propose  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("field", ["body", "target"])
def test_qa_valid_json_exponent_numbers_keep_their_hash_after_storage(at_check, field):  # noqa: F811
    x = at_check
    result = propose(x, **{field: {"amount": 1e20}})
    assert result.status_code == 201, result.text
    p = result.json()
    computed = proposals.digest(p["summary"], p["body"], p["target"], p["sources"])
    tl, tl2 = leads(x)
    first = vote(x, tl, p)
    assert p["sha256"] == computed, (
        f"Unmodified proposal is corrupt immediately: field={field}, "
        f"stored={p['sha256']}, recomputed={computed}, approval={p['approval']}; "
        f"first vote={first.status_code} {first.json()}"
    )
    assert first.status_code == 200, first.text
    last = vote(x, tl2, p)
    assert last.status_code == 200 and last.json()["stage"] == "finished", last.text


def test_qa_an_approved_proposal_remains_readable_after_the_stage_moves(at_check):  # noqa: F811
    x = at_check
    p = propose(x).json()
    tl, tl2 = leads(x)
    assert vote(x, tl, p).status_code == 200
    assert vote(x, tl2, p).json()["stage"] == "finished"
    detail = x.client.get(f"{x.base}/proposals/{p['version']}", params={"entry": p["entry"]}, headers=x.h())
    listing = x.client.get(x.base + "/proposals", params={"entry": p["entry"]}, headers=x.h())
    assert detail.status_code == 200, (
        f"Approved proposal cannot be inspected: GET={detail.status_code} {detail.json()}; "
        f"list={listing.status_code} {listing.json()}; approved entry={p['entry']} version={p['version']}"
    )
    assert detail.json()["approval"]["status"] == "approved"


@pytest.mark.parametrize("field", ["body", "target", "summary"])
def test_qa_unstorable_json_string_is_refused_without_a_server_error(at_check, monkeypatch, field):  # noqa: F811
    x = at_check
    monkeypatch.setattr(x.client._transport, "raise_server_exceptions", False)
    value = "before\x00after" if field == "summary" else {"draft": "before\x00after"}
    response = propose(x, **{field: value})
    assert response.status_code == 422, f"field={field}; HTTP {response.status_code} {response.text}"
    assert response.json()["code"] == "PROPOSAL_INVALID"
    assert x.q("SELECT count(*) FROM process_proposals WHERE tenant_id=:t") == 0
