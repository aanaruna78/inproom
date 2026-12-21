"""Independent trace synchronization decisions against local fake Jira only."""

import json

import pytest

from tests import test_breakdown_link_decisions_integration as ld
from tests import test_breakdown_tree_integration as bt
from tests.test_breakdown_link_decisions_integration import env, selected  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.mark.xfail(strict=True, reason="INPROOM-343: a decision is checked against the cached link only")
@pytest.mark.parametrize("choice", ["take", "keep"])
def test_a_decision_rechecks_jira_since_the_last_link_check(selected, choice):  # noqa: F811
    e = selected
    _, key = ld.edited(e, summary="The first Jira edit")
    node = ld.node(e, "Pay an invoice")
    seen = ld.live_sha(e, key, "summary")
    # Another person changes Jira after Check now, before the decision arrives.
    # Do not run a sync: the decision is required to notice the intervening edit.
    e.jira.edit(key, summary="A newer Jira edit before deciding")
    response = ld.decide(e, node, choice, summary=seen)
    assert response.status_code == 409 and response.json().get("code") == "REMOTE_CHANGED_AGAIN", json.dumps(
        {
            "choice": choice,
            "decision_http_status": response.status_code,
            "decision_result": response.json(),
            "actual_jira_summary": e.jira.find(key)[1]["fields"]["summary"],
            "node_titles_after": [n["title"] for n in bt.tree(e)["nodes"]],
            "decision_rows": e.q("SELECT count(*) FROM breakdown_link_decisions WHERE tenant_id=:t"),
        }
    )
