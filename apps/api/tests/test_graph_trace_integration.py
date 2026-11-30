"""INPROOM-230 (story INPROOM-36 AC 3, 4): tracing a node to the documents that support it."""

import pytest

from tests import test_confluence_sources_integration as conf
from tests import test_jira_sources_integration as jira
from tests.sync_helpers import run_sync
from tests.test_document_api_integration import drain
from tests.test_documents_integration import upload
from tests.test_graph_api_integration import get
from tests.test_graph_review_integration import post

pytestmark = pytest.mark.integration
env, selected = conf.env, conf.selected
jira_env = jira.env


def traced(e, key, **params):
    return {p["key"]: p for p in get(e, "trace", key=key, **params)["paths"]}


def test_an_issue_traces_to_its_supporting_documents(jira_env):
    e = jira_env
    for issue in e.jira.projects["ABC"].issues:  # a shared component must not connect everything
        issue["fields"]["components"] = [{"name": "Billing"}]
    e.cid = e.connect().json()["id"]
    e.sid = e.select().json()["id"]
    run_sync({"jira": e.jira.transport()}, e.tenant)
    direct = upload(e, "design.md", b"# Design\n\nImplements ABC-2.").json()["document_id"]
    far = upload(e, "other.md", b"# Other\n\nAbout ABC-5.").json()["document_id"]
    drain(e)
    paths = traced(e, "jira:ABC-2")
    hit = paths[f"doc:{direct}"]
    assert (hit["label"], hit["freshness"], len(hit["hops"])) == ("design.md", "current", 1)
    [hop] = hit["hops"]
    assert hop["edge"]["origin"] == "inferred" and hop["freshness"] == "current"
    assert "ABC-2" in hop["edge"]["evidence"][0]["excerpt"]
    # ABC-2 blocks ABC-3 relates ABC-5 <- other.md: three hops, and never through the component
    assert f"doc:{far}" not in paths
    deep = traced(e, "jira:ABC-2", depth=3)[f"doc:{far}"]
    assert [h["to"] for h in deep["hops"]] == ["jira:ABC-3", "jira:ABC-5", f"doc:{far}"]
    limited = get(e, "trace", key="jira:ABC-2", depth=3, limit=1)
    assert [p["key"] for p in limited["paths"]] == [f"doc:{direct}"] and limited["total"] == 2
    # the epic reaches the same document through its story
    assert [h["to"] for h in traced(e, "jira:ABC-1")[f"doc:{direct}"]["hops"]] == [
        "jira:ABC-2",
        f"doc:{direct}",
    ]
    # what to trace to is a choice: documents by default
    assert set(traced(e, "jira:ABC-2", types=["jira_issue"])) >= {"jira:ABC-1", "jira:ABC-3"}
    assert f"doc:{direct}" in traced(e, "jira:ABC-2", types=["jira_issue", "document"])
    assert traced(e, "jira:ABC-2", types=["confluence_page"]) == {}
    get(e, "trace", status=422, key="jira:ABC-2", types=["owner"])
    # an item's own node
    [node] = get(e, "nodes", source_id=e.pid, external_id=direct)["items"]
    assert node["key"] == f"doc:{direct}"
    assert get(e, "nodes/jira:ABC-2")["neighbours"][f"doc:{direct}"] == {
        "type": "document",
        "label": "design.md",
    }

    post(e, f"edges/{hop['edge']['id']}/review", {"action": "reject", "reason": "unrelated"})
    assert f"doc:{direct}" not in traced(e, "jira:ABC-2")  # rejected links are not followed
    for params, status in (({"key": "jira:NOPE-1"}, 404), ({"key": "jira:ABC-2", "depth": 4}, 422)):
        get(e, "trace", status=status, **params)


def test_trace_never_passes_through_or_reaches_hidden_content(selected):
    e = selected
    a = upload(e, "a.md", b"# A\n\nSee /pages/101.").json()["document_id"]
    b = upload(e, "b.md", b"# B\n\nSee also /pages/101.").json()["document_id"]
    drain(e)
    paths = traced(e, f"doc:{a}")
    assert {"confluence:101", f"doc:{b}"} <= set(paths)
    assert "confluence:102" not in traced(e, f"doc:{a}", depth=3)  # only related by the page tree
    e.conf.pages[101].groups = ["bots"]
    assert e.sync().status_code == 200
    drain(e)
    assert traced(e, f"doc:{a}") == {}  # neither the hidden page nor anything only reachable through it
    get(e, "trace", status=404, key="confluence:101")
    e.conf.pages[101].groups = []
    assert e.sync().status_code == 200
    drain(e)
    assert {"confluence:101", f"doc:{b}"} <= set(traced(e, f"doc:{a}"))


def test_a_key_ending_in_trace_is_still_a_node(selected):
    get(selected, "nodes/file:acme/api:main:src/trace", status=404)  # the node route, not the trace route
    r = selected.client.get(
        f"/v1/projects/{selected.pid}/graph/nodes/file:acme/api:main:src/trace", headers=selected.h()
    )
    assert r.json()["code"] == "GRAPH_NODE_NOT_FOUND"
