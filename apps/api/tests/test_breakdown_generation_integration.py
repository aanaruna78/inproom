"""INPROOM-314 (story INPROOM-47 AC 1, 3, 4, 5, 6, 10): generation runs by a model on a real socket. A run
only suggests: Epics and fully specified Stories from an approved baseline, the plan and children of a
one-line Epic or Story a person wrote, a regenerated node as a before-and-after patch. People accept or reject
each child and field; a human field is never preselected and the author's text never changes. Uncited content
is an assumption; requirements from hidden sources are left out and what was written from them is withheld.
Failures leave a recoverable run; retries never duplicate. Nothing reaches Jira."""

import json

import pytest

from app.sync import worker
from tests import test_confluence_sources_integration as conf
from tests.fakes.models import FakeOpenAI, responder
from tests.test_documents_integration import member
from tests.test_model_api_integration import configure
from tests.test_requirements_intake_integration import create, drain, put_files

pytestmark = pytest.mark.integration
env = conf.env
TYPED = "Users sign in with the company SSO.\n\nAfter 30 minutes without activity the session ends."


@pytest.fixture
def fake(monkeypatch):
    server = FakeOpenAI()
    server.script = [{"text": responder}]
    configure(monkeypatch, server)
    yield server
    server.close()


def base(e):
    return f"/v1/projects/{e.pid}/breakdown"


def approved_baseline(e, text=TYPED, files=()) -> str:
    """A draft analysed by the fake model, every requirement confirmed, approved by the project admin."""
    reqs = f"/v1/projects/{e.pid}/requirements"
    draft = create(e, text=text).json()["id"]
    if files:
        put_files(e, draft, *files)
        drain(e)
    version = e.client.get(f"{reqs}/{draft}", headers=e.h()).json()["revision"]
    queued = e.client.post(f"{reqs}/{draft}/analyses", json={"revision": version}, headers=e.h())
    assert queued.status_code == 202, queued.text
    drain(e)
    a = e.client.get(f"{reqs}/{draft}/analyses/{queued.json()['id']}", headers=e.h()).json()
    assert a["status"] == "succeeded", a
    for item in a["requirements"]:
        r = e.client.patch(
            f"{reqs}/{draft}/analyses/{a['id']}/items/{item['id']}",
            json={"review": "confirmed"},
            headers=e.h(**{"If-Match": f'"{item["version"]}"'}),
        )
        assert r.status_code == 200, r.text
    version = e.client.get(f"{reqs}/{draft}", headers=e.h()).json()["version"]
    r = e.client.post(f"{reqs}/{draft}/approve", headers=e.h(**{"If-Match": f'"{version}"'}))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def start(e, headers=None, **body):
    return e.client.post(f"{base(e)}/runs", json=body, headers=headers or e.h())


def run(e, **body) -> dict:
    r = start(e, **body)
    assert r.status_code == 202, r.text
    drain(e)
    return e.client.get(f"{base(e)}/runs/{r.json()['id']}", headers=e.h()).json()


def tree(e):
    return e.client.get(base(e), headers=e.h()).json()


def decide(e, s, headers=None, **body):
    return e.client.post(
        f"{base(e)}/suggestions/{s['id']}/decision",
        json={"action": "accept"} | body,
        headers=(headers or e.h()) | {"If-Match": f'"{s["version"]}"'},
    )


def node(e, kind, parent=None, **body):
    payload = {"kind": kind, "title": f"A {kind}"} | ({"parent_id": parent} if parent else {}) | body
    r = e.client.post(f"{base(e)}/nodes", json=payload, headers=e.h())
    assert r.status_code == 201, r.text
    return r.json()


def sent(fake, system_start: str) -> list[dict]:
    """The user JSON of every model request for one task."""
    out = []
    for _, _, body in fake.requests:
        if body and body["messages"][0]["content"].startswith(system_start):
            out.append(json.loads(body["messages"][-1]["content"]))
    return out


def audits(e, action):
    return e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action=:a", a=action)


def test_generate_suggests_epics_and_specified_stories_and_people_accept_them(env, fake):
    e = env
    baseline = approved_baseline(e)
    key = e.h(**{"Idempotency-Key": "gen-1"})
    first, again = start(e, headers=key, action="generate", baseline_id=baseline), None
    again = start(e, headers=key, action="generate", baseline_id=baseline)
    assert first.status_code == again.status_code == 202 and first.json()["id"] == again.json()["id"]
    assert start(e, action="generate", baseline_id=baseline).json()["code"] == "RUN_IN_PROGRESS"
    drain(e)
    done = e.client.get(f"{base(e)}/runs/{first.json()['id']}", headers=e.h()).json()
    assert done["status"] == "succeeded" and done["progress"] | {"excluded": []} == {
        "done": 3,
        "total": 3,
        "excluded": [],
        "uncovered": [],
    }
    assert [c["task"] for c in done["calls"]] == ["breakdown.outline@1"] + ["breakdown.detail@1"] * 2
    [outline] = sent(fake, "You break approved")
    assert [r["id"] for r in outline["requirements"]] == [1, 2] and outline["mode"] == "NEW"
    t = tree(e)
    assert t["nodes"] == [] and t["coverage"]["requirements"][0]["covered"] is False  # suggestions only
    epic, *stories = t["suggestions"]
    assert (
        epic["payload"]["kind"] == "epic" and [s["parent_suggestion_id"] for s in stories] == [epic["id"]] * 2
    )
    for s in stories:  # every Story is specified, grounded in the requirement it delivers
        f = s["payload"]["fields"]
        assert f["implementation_plan"] and f["expected_results"] and f["acceptance_criteria"] and f["tests"]
        assert s["payload"]["source_refs"] == [{"baseline_id": baseline, "requirement_n": s["position"] + 1}]
        assert all(i["cites"] == [s["position"] + 1] for i in f["acceptance_criteria"])
        assert f["tests"]["negative"][0]["assumption"] is True  # uncited: an assumption, never a fact
    # accepting the Epic accepts its Stories: three AI nodes, each with a revision, parented correctly
    r = decide(e, epic)
    assert r.status_code == 200 and r.json()["state"] == "accepted"
    nodes = tree(e)["nodes"]
    assert [(n["kind"], n["origin"]) for n in nodes] == [("epic", "ai"), ("story", "ai"), ("story", "ai")]
    assert {n["parent_id"] for n in nodes[1:]} == {nodes[0]["id"]}
    assert nodes[1]["model"]["task"] == "breakdown.detail@1" and nodes[1]["original_description"] == ""
    assert all(n["field_origins"] and set(n["field_origins"].values()) == {"ai"} for n in nodes)
    assert all(c["covered"] for c in tree(e)["coverage"]["requirements"])
    assert decide(e, epic).status_code == 412  # decided meanwhile
    assert decide(e, epic | {"version": 2}).json()["code"] == "SUGGESTION_SETTLED"
    assert audits(e, "breakdown.run.queued") == 1 and audits(e, "breakdown.suggestion.decided") == 1
    assert audits(e, "breakdown.run.succeeded") == 1
    assert e.q("SELECT count(*) FROM breakdown_node_revisions WHERE tenant_id=:t AND cause='ai_accept'") == 3


def test_a_one_line_epic_and_story_are_expanded_without_touching_the_authors_text(env, fake):
    e = env
    epic = node(e, "epic", title="Add user login and access permissions", description="Login and roles")
    done = run(e, action="expand", node_id=epic["id"])
    assert done["status"] == "succeeded" and done["progress"]["total"] == 4  # the Epic, then its 3 Stories
    [first, *_] = sent(fake, "You turn one Jira work item")
    assert first["evidence"] == [{"id": 0, "text": "Add user login and access permissions Login and roles"}]
    assert first["child_kind"] == "story"
    suggestions = tree(e)["suggestions"]
    [patch] = [s for s in suggestions if s["kind"] == "patch"]
    assert patch["payload"]["human_fields"] == ["description"]  # the author's description: not preselected
    assert patch["payload"]["before"]["description"] == "Login and roles"
    assert "open_questions" in patch["payload"]["after"]  # only the author's line: questions, not inventions
    assert decide(e, patch).status_code == 200
    done_epic = tree(e)["nodes"][0]
    assert done_epic["fields"]["description"] == "Login and roles"
    assert done_epic["original_description"] == "Login and roles"
    assert done_epic["field_origins"]["description"] == "user" and done_epic["field_origins"]["goal"] == "ai"
    children = [s for s in tree(e)["suggestions"] if s["kind"] == "child"]
    assert [c["node_id"] for c in children] == [epic["id"]] * 3
    assert all(c["payload"]["kind"] == "story" and c["payload"].get("detailed") for c in children)
    assert decide(e, children[0]).status_code == 200
    story = tree(e)["nodes"][1]
    assert (story["kind"], story["parent_id"]) == ("story", epic["id"])
    # a one-line Story gets Subtasks parented to it, never sibling Tasks
    mine = node(e, "story", epic["id"], title="Build a project creation API")
    assert run(e, action="expand", node_id=mine["id"])["status"] == "succeeded"
    subs = [s for s in tree(e)["suggestions"] if s["kind"] == "child" and s["node_id"] == mine["id"]]
    assert len(subs) == 3 and {s["payload"]["kind"] for s in subs} == {"subtask"}
    assert decide(e, subs[0]).status_code == 200
    created = [n for n in tree(e)["nodes"] if n["kind"] == "subtask"]
    assert [(n["parent_id"], n["fields"]["done_criteria"][0]["text"][:5]) for n in created] == [
        (mine["id"], "Part ")
    ]
    sub = created[0]
    assert start(e, action="expand", node_id=sub["id"]).json()["code"] == "CANNOT_EXPAND"


def test_regenerating_keeps_human_edits_and_shows_before_and_after(env, fake):
    e = env
    baseline = approved_baseline(e)
    run(e, action="generate", baseline_id=baseline)
    decide(e, tree(e)["suggestions"][0])
    story = tree(e)["nodes"][1]
    mine = [{"text": "Given an expired session, the user signs in again"}]
    edited = e.client.patch(
        f"{base(e)}/nodes/{story['id']}",
        json={"fields": {"acceptance_criteria": mine}},
        headers=e.h(**{"If-Match": f'"{story["version"]}"'}),
    ).json()
    assert run(e, action="regenerate", node_id=story["id"])["status"] == "succeeded"
    [patch] = tree(e)["suggestions"]
    assert patch["kind"] == "patch" and patch["payload"]["human_fields"] == ["acceptance_criteria"]
    assert list(patch["payload"]["after"]) == ["acceptance_criteria"]  # the rest came out the same
    assert patch["payload"]["before"]["acceptance_criteria"] == [mine[0] | {"cites": [], "assumption": False}]
    assert decide(e, patch).json()["code"] == "NOTHING_TO_CHANGE"  # a human field is never preselected
    kept = next(n for n in tree(e)["nodes"] if n["id"] == story["id"])
    assert kept["fields"]["acceptance_criteria"][0]["text"] == mine[0]["text"]
    # a suggestion made before a later edit is stale and cannot be applied
    e.client.patch(
        f"{base(e)}/nodes/{story['id']}",
        json={"title": "Sign in again"},
        headers=e.h(**{"If-Match": f'"{kept["version"]}"'}),
    )
    assert tree(e)["suggestions"][0]["stale"] is True
    assert decide(e, patch, fields=["acceptance_criteria"]).json()["code"] == "SUGGESTION_STALE"
    assert decide(e, patch, action="reject").json()["state"] == "rejected"
    # a person may still choose the generated value explicitly
    assert run(e, action="regenerate", node_id=story["id"])["status"] == "succeeded"
    [patch] = tree(e)["suggestions"]
    chosen = decide(e, patch, fields=["acceptance_criteria"]).json()
    assert chosen["payload"]["accepted_fields"] == ["acceptance_criteria"]
    now = next(n for n in tree(e)["nodes"] if n["id"] == story["id"])
    assert now["field_origins"]["acceptance_criteria"] == "ai" and now["title"] == "Sign in again"
    revs = e.client.get(f"{base(e)}/nodes/{story['id']}/revisions", headers=e.h()).json()
    assert [v["cause"] for v in revs] == ["ai_accept", "user_edit", "user_edit", "ai_accept"]
    assert edited["version"] == 2


@pytest.mark.parametrize(
    ("scenario", "code"),
    [
        ({"finish": "refusal"}, "MODEL_REFUSED"),
        (
            {"text": json.dumps({"epics": [], "uncovered": [{"id": 9, "reason": "x"}]})},
            "MODEL_OUTPUT_INVALID",
        ),
        ({"status": 503}, "MODEL_OVERLOADED"),
    ],
    ids=["refusal", "invalid", "outage"],
)
def test_failures_end_the_run_with_an_actionable_code_and_a_new_run_recovers(env, fake, scenario, code):
    e = env
    baseline = approved_baseline(e)
    fake.script = [scenario]
    failed = run(e, action="generate", baseline_id=baseline)
    assert (failed["status"], failed["error"]["code"], failed["error"]["step"]) == ("failed", code, "outline")
    assert tree(e)["suggestions"] == [] and tree(e)["nodes"] == []
    assert audits(e, "breakdown.run.failed") == 1
    fake.script = [{"text": responder}]
    assert run(e, action="generate", baseline_id=baseline)["status"] == "succeeded"


def test_a_failure_midway_keeps_the_outline_and_a_retried_step_adds_nothing_twice(env, fake, owner_engine):
    e = env
    baseline = approved_baseline(e)
    fake.script = [
        {"text": responder},
        {"status": 503},
    ]  # the outline answers, the first Story's detail fails
    failed = run(e, action="generate", baseline_id=baseline)
    assert (failed["status"], failed["error"]["step"][:9]) == ("failed", "detail:s:")
    assert failed["error"].get("retryable") is True and len(tree(e)["suggestions"]) == 3
    # a worker that dies after storing a step and runs it again supersedes its own output
    fake.script = [{"text": responder}]
    ok = run(e, action="generate", baseline_id=baseline)
    with owner_engine.begin() as conn:
        from sqlalchemy import text

        conn.execute(
            text(
                "UPDATE breakdown_runs SET status='running', steps=jsonb_set(steps, '{1,state}', '\"todo\"') "
                "WHERE id=:r"
            ),
            {"r": ok["id"]},
        )
        conn.execute(
            text(
                "INSERT INTO sync_jobs (tenant_id, project_id, source_kind, source_id, reason) "
                "VALUES (:t, :p, 'breakdown', :r, 'manual')"
            ),
            {"t": e.tenant, "p": e.pid, "r": ok["id"]},
        )
    drain(e)
    pending = [s for s in tree(e)["suggestions"] if s["run_id"] == ok["id"]]
    assert len(pending) == 3  # one Epic and two Stories, not a second copy of the first Story's detail
    assert (
        e.q("SELECT count(*) FROM breakdown_suggestions WHERE run_id=:r AND state='superseded'", r=ok["id"])
        == 0
    )


def test_hidden_sources_are_left_out_and_what_was_written_from_them_is_withheld(env, fake):
    e = env
    spec = ("spec.md", b"# Spec\n\nOrders ship within 2 days.\n")
    baseline = approved_baseline(e, text="", files=[spec])
    run(e, action="generate", baseline_id=baseline)
    decide(e, tree(e)["suggestions"][0])
    assert {n["withheld"] for n in tree(e)["nodes"]} == {False}
    doc = e.q("SELECT external_id FROM source_objects WHERE tenant_id=:t AND source_kind='upload'")
    assert e.client.delete(f"/v1/projects/{e.pid}/documents/{doc}", headers=e.h()).status_code == 204
    t = tree(e)
    assert {(n["withheld"], n["fields"] == {}) for n in t["nodes"]} == {(True, True)}
    assert "Orders" not in json.dumps(t["nodes"]) and t["coverage"]["requirements"] == []
    assert t["coverage"]["excluded"][0]["n"] == 1
    assert start(e, action="generate", baseline_id=baseline).json()["code"] == "NOTHING_TO_BREAK_DOWN"


def test_suggest_missing_outlines_only_what_no_node_covers(env, fake):
    e = env
    baseline = approved_baseline(e)
    run(e, action="generate", baseline_id=baseline)
    epic, one, two = tree(e)["suggestions"]
    decide(e, epic, include_children=False)
    decide(e, one)
    decide(e, two, action="reject")
    run(e, action="suggest_missing", baseline_id=baseline)
    last = sent(fake, "You break approved")[-1]
    assert [r["id"] for r in last["requirements"]] == [2]
    assert "Core capability" in last["existing"]


def test_contributors_run_readers_do_not_and_lost_access_ends_the_run(env, fake):
    e = env
    baseline = approved_baseline(e)
    dev, tester = member(e, "dev", "developer"), member(e, "tess", "tester")
    assert start(e, headers=tester, action="generate", baseline_id=baseline).status_code == 403
    assert start(e, action="regenerate").json()["code"] == "NODE_REQUIRED"
    assert start(e, action="generate").json()["code"] == "BASELINE_NOT_FOUND"
    queued = start(e, headers=dev, action="generate", baseline_id=baseline).json()
    e.client.delete(f"/v1/projects/{e.pid}/members/dev", headers=e.h())
    drain(e)
    r = e.client.get(f"{base(e)}/runs/{queued['id']}", headers=e.h()).json()
    assert (r["status"], r["error"]["code"]) == ("failed", "ACCESS_REVOKED")
    assert sent(fake, "You break approved") == []
    assert worker.run_once("w", transports={}, schedule=False, tenant=e.tenant) is None
