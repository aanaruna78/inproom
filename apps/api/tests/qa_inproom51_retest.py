"""Core Jira discovery failures must remain failures after optional Agile reads are isolated."""

import json
import re

import httpx
import pytest

from tests import test_sprint_sync_integration as st
from tests.sync_helpers import run_sync

env, board = st.env, st.board
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("core", ["issue_search", "project", "permissions", "statuses"])
def test_core_jira_unavailable_is_not_swallowed_by_the_agile_fix(board, core):
    e = board
    upstream = e.jira.transport()
    intercepted = []

    def route(request):
        path = request.url.path
        matches = {
            "issue_search": path.endswith(("/search", "/search/jql")),
            "project": re.fullmatch(r"/rest/api/\d+/project/(ABC|10100)", path) is not None,
            "permissions": path.endswith("/mypermissions"),
            "statuses": path.endswith("/statuses"),
        }
        if matches[core]:
            intercepted.append(path)
            return httpx.Response(503, json={"errorMessages": ["Synthetic core read unavailable"]})
        return upstream.handle_request(request)

    out = run_sync({"jira": httpx.MockTransport(route)}, e.tenant)
    evidence = {"core": core, "intercepted": intercepted, "worker": out, "facts": len(st.facts(e))}
    print("QA_CORE_FAILURE", json.dumps(evidence, default=str))
    assert intercepted, evidence
    assert out and out["status"] != "SUCCEEDED", evidence
    assert len(st.facts(e)) == 0 and e.jira.writes == [], evidence
