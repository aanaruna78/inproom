"""Independent INPROOM-47 acceptance checks on local synthetic fixtures."""

import json

import pytest

from app.sync import worker
from tests import test_breakdown_generation_integration as g
from tests.test_breakdown_generation_integration import env, fake  # noqa: F401
from tests.test_requirements_intake_integration import drain

pytestmark = pytest.mark.integration


def hidden_tree(e):
    baseline = g.approved_baseline(
        e,
        text="",
        files=[("hidden.md", b"# Private\n\nQA47_PRIVATE_REQUIREMENT records all invoices for seven years.")],
    )
    assert g.run(e, action="generate", baseline_id=baseline)["status"] == "succeeded"
    assert g.decide(e, g.tree(e)["suggestions"][0]).status_code == 200
    before = g.tree(e)["nodes"]
    story = next(n for n in before if n["kind"] == "story")
    assert "QA47_PRIVATE_REQUIREMENT" in story["title"]
    doc = e.q("SELECT external_id FROM source_objects WHERE tenant_id=:t AND source_kind='upload'")
    assert e.client.delete(f"/v1/projects/{e.pid}/documents/{doc}", headers=e.h()).status_code == 204
    assert all(n["withheld"] for n in g.tree(e)["nodes"])
    return story


@pytest.mark.parametrize("view", ["plan", "revisions"])
def test_hidden_content_is_withheld_on_every_read(env, fake, view):  # noqa: F811
    story = hidden_tree(env)
    suffix = "/plan" if view == "plan" else f"/nodes/{story['id']}/revisions"
    r = env.client.get(g.base(env) + suffix, headers=env.h())
    assert r.status_code == 200, r.text
    assert "QA47_PRIVATE_REQUIREMENT" not in r.text, r.text


def test_hidden_titles_are_not_outline_context(env, fake):  # noqa: F811
    hidden_tree(env)
    baseline = g.approved_baseline(env, text="The public dashboard lists current approval requests.")
    fake.requests.clear()
    assert g.run(env, action="generate", baseline_id=baseline)["status"] == "succeeded"
    calls = g.sent(fake, "You break approved")
    assert calls
    assert "QA47_PRIVATE_REQUIREMENT" not in json.dumps(calls), calls


def test_accepting_an_outline_does_not_lose_later_details(env, fake):  # noqa: F811
    e = env
    baseline = g.approved_baseline(e)
    queued = g.start(e, action="generate", baseline_id=baseline)
    assert queued.status_code == 202, queued.text
    assert worker.run_once("qa47", transports={}, schedule=False, tenant=e.tenant)
    suggestions = g.tree(e)["suggestions"]
    assert len(suggestions) == 3
    accepted = g.decide(e, suggestions[0])
    if accepted.status_code == 409:
        return  # explicit not-ready refusal is a valid fix
    assert accepted.status_code == 200, accepted.text
    drain(e)
    finished = e.client.get(f"{g.base(e)}/runs/{queued.json()['id']}", headers=e.h()).json()
    assert finished["status"] == "succeeded", finished
    stories = [n for n in g.tree(e)["nodes"] if n["kind"] == "story"]
    assert stories and all(n["fields"].get("implementation_plan") for n in stories), stories


def test_regenerating_children_preserves_existing_child_identity(env, fake):  # noqa: F811
    e = env
    baseline = g.approved_baseline(e)
    assert g.run(e, action="generate", baseline_id=baseline, include_subtasks=True)["status"] == "succeeded"
    assert g.decide(e, g.tree(e)["suggestions"][0]).status_code == 200
    story = next(n for n in g.tree(e)["nodes"] if n["kind"] == "story")
    before = [n for n in g.tree(e)["nodes"] if n["parent_id"] == story["id"]]
    assert len(before) == 3
    assert g.run(e, action="regenerate", node_id=story["id"], include_children=True)["status"] == "succeeded"
    children = [s for s in g.tree(e)["suggestions"] if s["kind"] == "child" and s["node_id"] == story["id"]]
    for suggestion in children:
        assert g.decide(e, suggestion).status_code == 200
    after = [n for n in g.tree(e)["nodes"] if n["parent_id"] == story["id"]]
    assert {n["id"] for n in after} == {n["id"] for n in before}, {
        "before": [(n["id"], n["ref"], n["title"]) for n in before],
        "after": [(n["id"], n["ref"], n["title"]) for n in after],
    }


def test_subtask_done_criteria_have_valid_grounding(env, fake):  # noqa: F811
    e = env
    epic = g.node(e, "epic", title="Approval tools")
    story = g.node(e, "story", epic["id"], title="Approve a request")
    response = {
        "fields": {},
        "children": [
            {
                "title": "Approval implementation",
                "summary": "Implement the approval action",
                "cites": [0],
                "done_criteria": [
                    {"text": "QA47_UNSUPPORTED_FACT is guaranteed", "cites": [999], "assumption": False}
                ],
            }
        ],
    }
    fake.script = [{"text": json.dumps(response)}] * 2
    completed = g.run(e, action="expand", node_id=story["id"])
    if completed["status"] == "failed":
        assert completed["error"]["code"] == "MODEL_OUTPUT_INVALID", completed
        return
    children = [s for s in g.tree(e)["suggestions"] if s["kind"] == "child"]
    assert children
    for s in children:
        for item in s["payload"]["fields"].get("done_criteria", []):
            assert set(item["cites"]) <= {0}, item
            assert item["cites"] or item["assumption"], item
