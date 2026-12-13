"""INPROOM-306 (story INPROOM-46 AC 3, 4, 5, 7, 8): an analysis of one exact draft revision, by a model on a
real socket: only cited requirements are kept, rule checks add findings, staleness blocks approval, failures
end in an actionable state, and owners approve a reviewed analysis as an immutable baseline."""

import json
import pathlib
import re

import pytest
from sqlalchemy import text

from app.config import get_settings
from app.db import tenant_session
from tests import parsing_fixtures as fx
from tests import test_confluence_sources_integration as conf
from tests.fakes.models import FakeOpenAI
from tests.test_documents_integration import member, settings
from tests.test_model_api_integration import configure
from tests.test_requirements_intake_integration import base, create, drain, get, put_files

pytestmark = pytest.mark.integration
env = conf.env
TYPED = "Users sign in with the company SSO.\n\nAfter 30 minutes without activity the session ends."


def evidence(body) -> list[dict]:
    user = [m for m in body["messages"] if m["role"] == "user"][-1]["content"]
    return json.loads(user)["evidence"] if user.lstrip().startswith("{") else []


def answer(requirements=(), findings=()):
    return {"text": json.dumps({"requirements": list(requirements), "findings": list(findings)})}


def req(text_, cites, kind="functional", confidence="high"):
    return {"text": text_, "kind": kind, "confidence": confidence, "cites": list(cites)}


@pytest.fixture
def fake(monkeypatch):
    server = FakeOpenAI()
    configure(monkeypatch, server)
    yield server
    server.close()


def analyse(e, draft, revision=None, headers=None, **extra):
    revision = revision or get(e, draft).json()["revision"]
    return e.client.post(
        f"{base(e)}/{draft}/analyses", json={"revision": revision}, headers=(headers or e.h()) | extra
    )


def result(e, draft, analysis_id):
    return e.client.get(f"{base(e)}/{draft}/analyses/{analysis_id}", headers=e.h()).json()


def done(e, draft):
    """Queue, run every job, return the analysis."""
    r = analyse(e, draft)
    assert r.status_code == 202, r.text
    drain(e)
    return result(e, draft, r.json()["id"])


def kinds(analysis) -> list[str]:
    return [f["kind"] for f in analysis["findings"]]


def test_only_cited_requirements_are_kept_with_their_sources(env, fake):
    e = env
    draft = create(e, text=TYPED).json()["id"]
    put_files(e, draft, ("export.md", b"# Export\n\nExports are CSV files of at most 100000 rows."))
    drain(e)  # the parse
    uncited = req("Admins can see every password", [])
    fake.script = [
        answer([req("Users sign in with SSO", [1]), uncited]),  # first: uncited -> one repair
        answer(
            [
                req("Users sign in with SSO", [1], kind="non_functional"),
                req("The session ends after 30 minutes without activity", [2]),
                req("Exports are CSV of at most 100000 rows", [3]),
                uncited,
            ],
            [{"kind": "open_question", "detail": "Which SSO provider?", "cites": [1]}],
        ),
    ]
    a = done(e, draft)
    assert a["status"] == "succeeded" and a["stale"] is False, a["error"]
    assert len(fake.requests) == 2  # the repair, on the same model
    assert [r["text"] for r in a["requirements"]] == [
        "Users sign in with SSO",
        "The session ends after 30 minutes without activity",
        "Exports are CSV of at most 100000 rows",
    ]
    assert all(r["review"] == "proposed" and r["source"] == "model" for r in a["requirements"])
    typed, section = a["requirements"][0]["citations"][0], a["requirements"][2]["citations"][0]
    assert (typed["kind"], typed["paragraph"], typed["revision"]) == ("text", 1, 2)
    assert (section["kind"], section["filename"], section["seq"], section["heading"]) == (
        "section",
        "export.md",
        1,
        "Export",
    )
    assert "100000 rows" in section["quote"] and len(section["quote"]) <= 300
    assert "uncited" in kinds(a) and "open_question" in kinds(a)
    assert not any("password" in r["text"] for r in a["requirements"])  # never stored as a requirement
    assert a["model"] == "m0" and a["call_id"] and a["task"] == "requirements.analyze@1"
    summary = get(e, draft).json()
    assert summary["status"] == "analyzed"
    assert summary["latest_analysis"] | {"created_at": None, "finished_at": None} == {
        "id": a["id"],
        "revision": 2,
        "status": "succeeded",
        "stale": False,
        "error": None,
        "created_at": None,
        "finished_at": None,
        "requirements": 3,
        "unreviewed": 3,
        "rejected": 0,
        "open_findings": len(a["findings"]),
    }
    # The evidence is data inside the user message, the documents' text scrubbed like any other.
    sent = evidence(fake.requests[0][2])
    assert [i["id"] for i in sent] == [1, 2, 3] and sent[2]["heading"].startswith("export.md")
    calls = e.q("SELECT count(*) FROM model_calls WHERE tenant_id=:t AND task='requirements.analyze@1'")
    assert calls == 2
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action LIKE 'requirements.analysis.%'")
        == 2
    )


def test_too_little_input_gets_findings_and_no_invented_requirement(env, fake):
    e = env
    draft = create(e, text="Provide an approval dashboard").json()["id"]
    fake.script = [answer([req("Provide an approval dashboard", [1])])]
    a = done(e, draft)
    assert [r["text"] for r in a["requirements"]] == ["Provide an approval dashboard"]
    found = kinds(a)
    assert {"insufficient_detail", "missing_acceptance_criteria"} <= set(found)
    assert found.count("missing_constraint") == 5


def test_drafts_with_nothing_or_an_old_revision_are_refused(env, fake):
    e = env
    empty = create(e, text="").json()["id"]
    r = analyse(e, empty)
    assert r.status_code == 422 and r.json()["code"] == "NOTHING_TO_ANALYZE"
    draft = create(e, text=TYPED).json()["id"]
    r = analyse(e, draft, revision=7)
    assert r.status_code == 409 and r.json()["code"] == "REVISION_NOT_CURRENT"
    first, again = analyse(e, draft), analyse(e, draft)
    assert first.status_code == again.status_code == 202
    assert first.json()["id"] == again.json()["id"]  # one active analysis per revision
    keyed = analyse(e, draft, **{"Idempotency-Key": "a1"})
    assert analyse(e, draft, **{"Idempotency-Key": "a1"}).json() == keyed.json()
    assert e.q("SELECT count(*) FROM requirement_analyses WHERE tenant_id=:t") == 1
    assert e.q("SELECT count(*) FROM sync_jobs WHERE tenant_id=:t AND source_kind='requirements'") == 1


@pytest.mark.parametrize(
    ("scenario", "code"),
    [
        ({"finish": "refusal"}, "MODEL_REFUSED"),
        (answer([req("x", [9])]), "MODEL_OUTPUT_INVALID"),  # cites an item it was not given, twice
        ({"status": 503}, "MODEL_OVERLOADED"),
    ],
    ids=["refusal", "invalid", "outage"],
)
def test_model_failures_fail_the_analysis_and_store_nothing(env, fake, scenario, code):
    e = env
    draft = create(e, text=TYPED).json()["id"]
    fake.script = [scenario]
    a = done(e, draft)
    assert (a["status"], a["error"]["code"]) == ("failed", code)
    assert a["requirements"] == a["findings"] == []
    assert get(e, draft).json()["status"] == "draft"
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='requirements.analysis.failed'")
        == 1
    )
    fake.script = [answer([req("Users sign in with SSO", [1])])]
    again = done(e, draft)  # a new analysis of the same revision is allowed after a failure
    assert again["status"] == "succeeded" and again["id"] != a["id"]


def test_no_model_configured_is_an_actionable_failure(env):
    e = env
    draft = create(e, text=TYPED).json()["id"]
    a = done(e, draft)
    assert (a["status"], a["error"]["code"]) == ("failed", "MODEL_NOT_CONFIGURED")


def test_pending_parses_wait_then_run_or_time_out(env, fake, owner_engine, monkeypatch):
    e = env
    draft = create(e, text=TYPED).json()["id"]
    put_files(e, draft, ("spec.md", b"# Spec\n\nOrders ship within 2 days."))
    drain(e)

    def parse(status):
        with owner_engine.begin() as conn:
            conn.execute(
                text("UPDATE derivatives SET status=:s WHERE tenant_id=:t AND producer='parse'"),
                {"s": status, "t": e.tenant},
            )

    def due():
        with owner_engine.begin() as conn:
            conn.execute(
                text("UPDATE sync_jobs SET run_after=now() WHERE tenant_id=:t AND status='QUEUED'"),
                {"t": e.tenant},
            )

    parse("PENDING")
    fake.script = [answer([req("Orders ship within 2 days", [3])])]
    queued = analyse(e, draft).json()
    drain(e)
    assert result(e, draft, queued["id"])["status"] == "waiting"
    assert fake.requests == []  # nothing sent while waiting
    parse("READY")
    due()
    drain(e)
    assert result(e, draft, queued["id"])["status"] == "succeeded"

    e.client.patch(
        f"{base(e)}/{draft}", json={"text": TYPED + "\n\nMore."}, headers=e.h(**{"If-Match": '"3"'})
    )
    parse("PENDING")
    monkeypatch.setattr(get_settings(), "requirements_parse_wait_seconds", 0)
    timed = analyse(e, draft).json()
    drain(e)
    a = result(e, draft, timed["id"])
    assert (a["status"], a["error"]["code"]) == ("failed", "PARSE_TIMEOUT")


def test_a_document_that_cannot_be_read_is_a_finding(env, fake):
    e = env
    draft = create(e, text=TYPED).json()["id"]
    put_files(e, draft, ("locked.pdf", fx.pdf(["secret"], password="pw")))
    drain(e)
    fake.script = [answer([req("Users sign in with SSO", [1])])]
    a = done(e, draft)
    assert a["status"] == "succeeded"
    [failed] = [f for f in a["findings"] if f["kind"] == "parse_failed"]
    assert "locked.pdf" in failed["detail"] and "PDF_ENCRYPTED" in failed["detail"]


def test_a_rerun_stores_nothing_twice(env, fake):
    e = env
    draft = create(e, text=TYPED).json()["id"]
    fake.script = [answer([req("Users sign in with SSO", [1])])]
    a = done(e, draft)
    with tenant_session(e.tenant) as conn:  # the same job again, as after a worker restart
        conn.execute(
            text(
                "UPDATE sync_jobs SET status='QUEUED', run_after=now(), finished_at=NULL "
                "WHERE source_kind='requirements' AND source_id=:a"
            ),
            {"a": a["id"]},
        )
    drain(e)
    assert len(fake.requests) == 1
    assert e.q("SELECT count(*) FROM extracted_requirements WHERE tenant_id=:t") == 1
    assert result(e, draft, a["id"])["status"] == "succeeded"


def test_lost_access_fails_the_analysis(env, fake):
    e = env
    dev = member(e, "dev", "developer")
    draft = create(e, text=TYPED, headers=dev).json()["id"]
    queued = analyse(e, draft, headers=dev).json()
    e.client.delete(f"/v1/projects/{e.pid}/members/dev", headers=e.h())
    drain(e)
    a = result(e, draft, queued["id"])
    assert (a["status"], a["error"]["code"]) == ("failed", "ACCESS_REVOKED")
    assert fake.requests == []


def test_changes_make_an_analysis_stale_and_block_approval(env, fake):
    e = env
    draft = create(e, text=TYPED).json()["id"]
    doc = put_files(e, draft, ("rules.md", b"# Rules\n\nRefunds within 14 days.")).json()["files"][0]
    drain(e)
    fake.script = [answer([req("Refunds within 14 days", [3])])]
    a = done(e, draft)
    item = a["requirements"][0]
    url = f"{base(e)}/{draft}/analyses/{a['id']}/items/{item['id']}"
    assert (
        e.client.patch(url, json={"review": "confirmed"}, headers=e.h(**{"If-Match": '"1"'})).status_code
        == 200
    )
    # The project document gets a new revision outside the draft: the analysis read the old one.
    r = e.client.put(
        f"/v1/projects/{e.pid}/documents/{doc['document_id']}",
        files={"file": ("rules.md", b"# Rules\n\nRefunds within 30 days.")},
        headers=e.h(**{"If-Match": '"1"'}),
    )
    assert r.status_code == 200, r.text
    assert result(e, draft, a["id"])["stale"] is True
    version = get(e, draft).json()["version"]
    r = e.client.post(f"{base(e)}/{draft}/approve", headers=e.h(**{"If-Match": f'"{version}"'}))
    assert r.status_code == 409 and r.json()["code"] == "BASELINE_NOT_READY"
    assert "stale" in r.json()["detail"]
    stale_review = e.client.patch(url, json={"review": "rejected"}, headers=e.h(**{"If-Match": '"2"'}))
    assert stale_review.status_code == 409 and stale_review.json()["code"] == "ANALYSIS_STALE"


def test_review_notes_and_an_owner_approved_baseline(env, fake):
    e = env
    owner, dev = member(e, "po", "product_owner"), member(e, "dev", "developer")
    draft = create(e, text=TYPED).json()["id"]
    fake.script = [
        answer(
            [req("Users sign in with SSO", [1]), req("Sessions end after 30 minutes", [2]), req("Dup", [2])],
            [{"kind": "ambiguity", "detail": "Which SSO?", "cites": [1]}],
        )
    ]
    a = done(e, draft)
    one, two, three = a["requirements"]
    items = f"{base(e)}/{draft}/analyses/{a['id']}/items"
    assert (
        e.client.patch(f"{items}/{one['id']}", json={"review": "confirmed"}, headers=dev).status_code == 428
    )
    r = e.client.patch(f"{items}/{one['id']}", json={"review": "edited"}, headers=dev | {"If-Match": '"1"'})
    assert r.status_code == 422 and r.json()["code"] == "TEXT_REQUIRED"
    r = e.client.patch(
        f"{items}/{one['id']}",
        json={"review": "edited", "text": "Users sign in with Okta SSO"},
        headers=dev | {"If-Match": '"1"'},
    )
    assert r.status_code == 200 and r.headers["ETag"] == '"2"'
    assert (r.json()["text"], r.json()["original_text"]) == (
        "Users sign in with Okta SSO",
        "Users sign in with SSO",
    )
    stale = e.client.patch(
        f"{items}/{two['id']}", json={"review": "confirmed"}, headers=dev | {"If-Match": '"5"'}
    )
    assert stale.status_code == 412

    version = get(e, draft).json()["version"]
    early = e.client.post(f"{base(e)}/{draft}/approve", headers=owner | {"If-Match": f'"{version}"'})
    assert early.status_code == 409 and early.json()["missing"] == ["2 requirement(s) not reviewed"]
    e.client.patch(f"{items}/{two['id']}", json={"review": "confirmed"}, headers=dev | {"If-Match": '"1"'})
    e.client.patch(f"{items}/{three['id']}", json={"review": "rejected"}, headers=dev | {"If-Match": '"1"'})
    added = e.client.post(items, json={"text": "Audit every sign-in", "kind": "non_functional"}, headers=dev)
    assert added.status_code == 201 and (added.json()["source"], added.json()["review"]) == (
        "user",
        "confirmed",
    )
    finding = next(f for f in a["findings"] if f["kind"] == "ambiguity")
    r = e.client.patch(
        f"{base(e)}/{draft}/analyses/{a['id']}/findings/{finding['id']}",
        json={"resolved": True, "note": "Okta"},
        headers=dev | {"If-Match": '"1"'},
    )
    assert r.status_code == 200 and r.json()["resolved"] and r.json()["resolution"] == "Okta"
    note = e.client.post(f"{base(e)}/{draft}/notes", json={"text": "Checked with security"}, headers=dev)
    assert note.status_code == 201
    assert [n["text"] for n in e.client.get(f"{base(e)}/{draft}/notes", headers=dev).json()] == [
        "Checked with security"
    ]

    denied = e.client.post(f"{base(e)}/{draft}/approve", headers=dev | {"If-Match": f'"{version}"'})
    assert (
        denied.status_code == 403 and denied.json()["required_permission"] == "project.requirements.approve"
    )
    assert (
        e.client.post(f"{base(e)}/{draft}/approve", headers=owner | {"If-Match": '"99"'}).status_code == 412
    )
    r = e.client.post(f"{base(e)}/{draft}/approve", headers=owner | {"If-Match": f'"{version}"'})
    assert r.status_code == 201, r.text
    baseline = r.json()
    assert [x["text"] for x in baseline["requirements"]] == [
        "Users sign in with Okta SSO",
        "Sessions end after 30 minutes",
        "Audit every sign-in",
    ]
    assert "ambiguity" not in [q["kind"] for q in baseline["open_questions"]]  # resolved: not carried
    whole_draft = ("missing_constraint", "insufficient_detail")  # rule findings about the draft as a whole
    assert all(q["anchors"] or q["kind"] in whole_draft for q in baseline["open_questions"])
    assert re.fullmatch(r"[0-9a-f]{64}", baseline["sha256"]) and baseline["approved_by"] == "po"
    assert get(e, draft).json()["status"] == "approved"
    assert e.client.get(f"{base(e)}/{draft}/baseline", headers=dev).json() == baseline
    again = e.client.post(f"{base(e)}/{draft}/approve", headers=owner | {"If-Match": f'"{version}"'})
    assert again.status_code == 409 and "already approved" in again.json()["detail"]
    with pytest.raises(Exception, match="permission denied"), tenant_session(e.tenant) as conn:
        conn.execute(text("UPDATE requirement_baselines SET sha256=repeat('0', 64)"))  # immutable for the app
    assert (
        e.q(
            "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='requirements.baseline.approved'"
        )
        == 1
    )


def test_citations_of_documents_the_reader_cannot_see_are_withheld(env, fake):
    e = env
    draft = create(e, text=TYPED).json()["id"]
    doc = put_files(e, draft, ("gone.md", b"# Gone\n\nKeep data 7 years.")).json()["files"][0]["document_id"]
    drain(e)
    fake.script = [answer([req("Keep data 7 years", [3], kind="constraint")])]
    a = done(e, draft)
    assert a["requirements"][0]["citations"][0]["quote"]
    settings(e, allowed_kinds=["git", "jira", "confluence"])
    hidden = result(e, draft, a["id"])["requirements"][0]
    assert hidden["withheld"] is True
    assert hidden["citations"] == [
        {k: None for k in hidden["citations"][0]}
        | {"kind": "section", "withheld": True, "reason": "SOURCE_DISABLED"}
    ]
    settings(e, allowed_kinds=["git", "jira", "confluence", "upload"])
    e.client.delete(f"/v1/projects/{e.pid}/documents/{doc}", headers=e.h())
    assert result(e, draft, a["id"])["requirements"][0]["citations"][0]["reason"] == "DELETED"


def test_the_analysis_task_is_not_a_direct_task_and_nothing_reaches_jira(env, fake):
    e = env
    r = e.client.post(
        f"/v1/projects/{e.pid}/models/tasks/requirements.analyze@1",
        json={"question": "x"},
        headers=e.h(**{"Idempotency-Key": "k"}),
    )
    assert r.status_code == 404 and r.json()["code"] == "MODEL_TASK_NOT_FOUND"
    root = pathlib.Path(__file__).resolve().parents[1] / "app"
    sources = [root / "modules" / "requirements.py", root / "modules" / "requirement_analysis.py"]
    sources += sorted((root / "requirements").glob("*.py"))
    for path in sources:
        imports = re.findall(r"^\s*(?:from|import)\s+([\w.]+)", path.read_text(), re.MULTILINE)
        assert not [i for i in imports if "jira" in i or i.startswith(("app.tools", "app.connectors"))], path
