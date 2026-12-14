"""INPROOM-317..321 (QA of story INPROOM-47): hidden sources govern every read and every model input,
decisions take only finished work, regeneration reconciles children, and nested criteria are grounded."""

import json

import pytest

from app.sync import worker
from tests import test_breakdown_generation_integration as g
from tests.test_breakdown_generation_integration import env, fake  # noqa: F401
from tests.test_requirements_intake_integration import drain

pytestmark = pytest.mark.integration
PRIVATE = "QA47_PRIVATE_REQUIREMENT"


def hide_after_accepting(e):
    """A tree accepted from a document-only baseline whose document is then deleted."""
    baseline = g.approved_baseline(
        e,
        text="",
        files=[("hidden.md", f"# Private\n\n{PRIVATE} records all invoices for seven years.".encode())],
    )
    assert g.run(e, action="generate", baseline_id=baseline)["status"] == "succeeded"
    assert g.decide(e, g.tree(e)["suggestions"][0]).status_code == 200
    story = next(n for n in g.tree(e)["nodes"] if n["kind"] == "story")
    doc = e.q("SELECT external_id FROM source_objects WHERE tenant_id=:t AND source_kind='upload'")
    assert e.client.delete(f"/v1/projects/{e.pid}/documents/{doc}", headers=e.h()).status_code == 204
    return story


def test_317_the_plan_and_revisions_withhold_what_a_hidden_source_wrote(env, fake):  # noqa: F811
    e = env
    story = hide_after_accepting(e)
    p = e.client.get(f"{g.base(e)}/plan", headers=e.h())
    assert PRIVATE not in p.text
    assert p.json()["ready"] is False
    assert all("SOURCE_HIDDEN" in [b["code"] for b in i["blockers"]] for i in p.json()["items"])
    revisions = e.client.get(f"{g.base(e)}/nodes/{story['id']}/revisions", headers=e.h())
    assert revisions.status_code == 200 and PRIVATE not in revisions.text
    assert all(r["withheld"] for r in revisions.json())
    # the stored revisions are untouched
    assert PRIVATE in e.q("SELECT title FROM breakdown_node_revisions WHERE node_id=:n", n=story["id"])


def test_318_no_model_input_carries_a_hidden_title(env, fake):  # noqa: F811
    e = env
    hide_after_accepting(e)
    epic = next(n for n in g.tree(e)["nodes"] if n["kind"] == "epic")
    mine = g.node(e, "story", epic["id"], title="Public dashboard")
    fake.requests.clear()
    public = g.approved_baseline(e, text="The public dashboard lists current approval requests.")
    assert (
        g.run(e, action="generate", baseline_id=public)["status"] == "succeeded"
    )  # outline: existing titles
    assert g.run(e, action="expand", node_id=mine["id"])["status"] == "succeeded"  # detail: parent, siblings
    sent = json.dumps([b for _, _, b in fake.requests if b])
    assert sent.count("Public dashboard") >= 1 and PRIVATE not in sent


def test_319_a_suggestion_is_accepted_only_once_its_run_has_finished(env, fake):  # noqa: F811
    e = env
    queued = g.start(e, action="generate", baseline_id=g.approved_baseline(e)).json()
    assert worker.run_once("w", transports={}, schedule=False, tenant=e.tenant)  # the outline only
    epic, first, second = g.tree(e)["suggestions"]
    r = g.decide(e, epic)
    assert (r.status_code, r.json()["code"]) == (409, "RUN_NOT_FINISHED"), r.text
    assert g.decide(e, second, action="reject").status_code == 200  # rejecting needs nothing more
    drain(e)
    run = e.client.get(f"{g.base(e)}/runs/{queued['id']}", headers=e.h()).json()
    assert run["status"] == "succeeded", run
    after = {s["id"]: s for s in g.tree(e)["suggestions"]}
    assert second["id"] not in after  # settled, and its payload never changed afterwards
    assert e.q("SELECT payload->>'detailed' FROM breakdown_suggestions WHERE id=:s", s=second["id"]) is None
    assert g.decide(e, after[epic["id"]]).status_code == 200
    stories = [n for n in g.tree(e)["nodes"] if n["kind"] == "story"]
    assert len(stories) == 1 and stories[0]["fields"].get("implementation_plan"), stories


def test_320_regenerating_children_twice_keeps_their_identity(env, fake):  # noqa: F811
    e = env
    assert g.run(e, action="generate", baseline_id=g.approved_baseline(e), include_subtasks=True)[
        "status"
    ] == ("succeeded")
    assert g.decide(e, g.tree(e)["suggestions"][0]).status_code == 200
    story = next(n for n in g.tree(e)["nodes"] if n["kind"] == "story")
    before = {n["id"]: n["ref"] for n in g.tree(e)["nodes"] if n["parent_id"] == story["id"]}
    assert len(before) == 3
    for _ in range(2):
        assert (
            g.run(e, action="regenerate", node_id=story["id"], include_children=True)["status"] == "succeeded"
        )
        for s in g.tree(e)["suggestions"]:
            assert g.decide(e, s).status_code == 200, s
        after = {n["id"]: n["ref"] for n in g.tree(e)["nodes"] if n["parent_id"] == story["id"]}
        assert after == before


def test_320_a_changed_child_is_a_patch_on_it_and_a_new_one_a_proposal(env, fake):  # noqa: F811
    e = env
    epic = g.node(e, "epic", title="Approval tools")
    story = g.node(e, "story", epic["id"], title="Approve a request")
    kept = g.node(e, "subtask", story["id"], title="Approval endpoint")
    answer = {
        "fields": {},
        "children": [
            {"title": "approval endpoint", "summary": "Add the approve endpoint", "cites": [0]},
            {"title": "Audit the approval", "summary": "Record who approved", "cites": [0]},
        ],
    }
    fake.script = [{"text": json.dumps(answer)}]
    assert g.run(e, action="regenerate", node_id=story["id"], include_children=True)["status"] == "succeeded"
    t = g.tree(e)["suggestions"]
    patches = [s for s in t if s["kind"] == "patch" and s["node_id"] == kept["id"]]
    children = [s for s in t if s["kind"] == "child"]
    assert len(patches) == 1 and patches[0]["payload"]["after"]["description"] == "Add the approve endpoint"
    assert [s["payload"]["title"] for s in children] == ["Audit the approval"]


@pytest.mark.parametrize("cites", [[999], []])
def test_321_subtask_done_criteria_are_grounded(env, fake, cites):  # noqa: F811
    e = env
    epic = g.node(e, "epic", title="Approval tools")
    story = g.node(e, "story", epic["id"], title="Approve a request")
    answer = {
        "fields": {},
        "children": [
            {
                "title": "Approval implementation",
                "summary": "Implement the approval action",
                "cites": [0],
                "done_criteria": [
                    {"text": "QA47_UNSUPPORTED_FACT is guaranteed", "cites": cites, "assumption": False}
                ],
            }
        ],
    }
    fake.script = [{"text": json.dumps(answer)}] * 3
    done = g.run(e, action="expand", node_id=story["id"])
    if cites:  # an id not in the evidence fails safely: nothing stored
        assert (done["status"], done["error"]["code"]) == ("failed", "MODEL_OUTPUT_INVALID"), done
        assert g.tree(e)["suggestions"] == []
        return
    # uncited: the repair is asked for; still uncited, it is stored as an assumption, never a fact
    assert done["status"] == "succeeded", done
    (child,) = [s for s in g.tree(e)["suggestions"] if s["kind"] == "child"]
    assert child["payload"]["fields"]["done_criteria"][0]["assumption"] is True


def test_319_a_suggestion_rejected_while_the_model_answers_is_left_as_it_was(
    env,  # noqa: F811
    fake,  # noqa: F811
    owner_engine,
    monkeypatch,
):
    e = env
    queued = g.start(e, action="generate", baseline_id=g.approved_baseline(e)).json()
    assert worker.run_once("w", transports={}, schedule=False, tenant=e.tenant)  # the outline only
    from sqlalchemy import text

    from app.modules import models as model_runs

    real = model_runs.run_typed

    def answered_then_rejected(*args, **kwargs):
        out = real(*args, **kwargs)
        with owner_engine.begin() as conn:  # someone rejects the Stories meanwhile
            conn.execute(
                text(
                    "UPDATE breakdown_suggestions SET state='rejected' "
                    "WHERE run_id=:r AND payload->>'kind'='story'"
                ),
                {"r": queued["id"]},
            )
        return out

    monkeypatch.setattr(model_runs, "run_typed", answered_then_rejected)
    drain(e)
    run = e.client.get(f"{g.base(e)}/runs/{queued['id']}", headers=e.h()).json()
    assert run["status"] == "succeeded", run
    stories = "SELECT count(*) FROM breakdown_suggestions WHERE run_id=:r AND payload->>'kind'='story'"
    assert e.q(stories, r=queued["id"]) == 2
    assert e.q(stories + " AND payload ? 'detailed'", r=queued["id"]) == 0
