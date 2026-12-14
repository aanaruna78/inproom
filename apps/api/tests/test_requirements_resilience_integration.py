"""INPROOM-308 (story INPROOM-46 AC 2, 6, 7): requirement intake recovers from every failure without
duplicates - parsing, the worker, the model, retries, races, revoked access, archiving and hostile files."""

import json
import threading
from dataclasses import replace

import pytest
from sqlalchemy import text

from app.config import get_settings
from app.sync import worker
from tests import parsing_fixtures as fx
from tests import test_confluence_sources_integration as conf
from tests import test_requirements_analysis_integration as analysis
from tests.test_documents_integration import member
from tests.test_requirements_analysis_integration import TYPED, analyse, answer, done, req, result
from tests.test_requirements_intake_integration import base, create, drain, get, put_files

pytestmark = pytest.mark.integration
env = conf.env
fake = analysis.fake


def rows(e, table):
    return e.q(f"SELECT count(*) FROM {table} WHERE tenant_id=:t")


def test_a_failed_parse_leaves_the_other_files_analysed(env, fake):
    e = env
    draft = create(e, text=TYPED).json()["id"]
    r = put_files(
        e,
        draft,
        ("bomb.docx", fx.zip_bomb(200 * 1024 * 1024)),
        ("good.md", b"# Good\n\nOrders ship within 2 days."),
        ("scan.pdf", fx.pdf([None])),
    )
    assert [f["outcome"] for f in r.json()["files"]] == ["added", "added", "added"]
    drain(e)
    fake.script = [answer([req("Orders ship within 2 days", [3])])]
    a = done(e, draft)
    assert a["status"] == "succeeded"
    failed = {f["detail"].split(" ")[0]: f["detail"] for f in a["findings"] if f["kind"] == "parse_failed"}
    assert set(failed) == {"bomb.docx", "scan.pdf"}
    assert "PARSE_LIMIT_EXCEEDED" in failed["bomb.docx"] and "NO_TEXT_LAYER" in failed["scan.pdf"]
    assert [x["filename"] for x in json.loads(json.dumps(get(e, draft).json()["documents"]))] == [
        "bomb.docx",
        "good.md",
        "scan.pdf",
    ]


def test_a_worker_that_stops_mid_analysis_is_rerun_and_stores_once(env, fake, owner_engine, monkeypatch):
    e = env
    draft = create(e, text=TYPED).json()["id"]
    queued = analyse(e, draft).json()
    from app.modules import models as model_runs

    real = model_runs.run_typed

    def crash(*args, **kwargs):
        raise SystemExit("the worker stopped")  # not an ApiError: nothing is settled

    monkeypatch.setattr(model_runs, "run_typed", crash)
    with pytest.raises(SystemExit):
        worker.run_once("w1", transports={}, schedule=False, tenant=e.tenant)
    assert result(e, draft, queued["id"])["status"] == "running"
    monkeypatch.setattr(model_runs, "run_typed", real)
    with owner_engine.begin() as conn:  # the lease runs out
        conn.execute(
            text("UPDATE sync_jobs SET locked_until=now() - interval '1 second' WHERE tenant_id=:t"),
            {"t": e.tenant},
        )
    fake.script = [answer([req("Users sign in with SSO", [1])])]
    while worker.run_once("w2", transports={}, schedule=True, tenant=e.tenant) is not None:
        pass
    a = result(e, draft, queued["id"])
    assert a["status"] == "succeeded" and len(a["requirements"]) == 1
    assert rows(e, "extracted_requirements") == 1 and rows(e, "requirement_analyses") == 1


@pytest.mark.parametrize(
    ("script", "outcome"),
    [
        ([{"sleep": 5, "text": "{}"}], "MODEL_TIMEOUT"),
        ([{"finish": "refusal"}], "MODEL_REFUSED"),
        ([{"text": "not json"}], "MODEL_OUTPUT_INVALID"),
        ([answer([req("x", [])]), answer([req("y", [])])], "uncited"),
    ],
    ids=["timeout", "refusal", "malformed", "uncited-after-repair"],
)
def test_model_trouble_ends_in_an_actionable_state(env, fake, monkeypatch, script, outcome):
    e = env
    from app.models import tasks

    monkeypatch.setattr(
        tasks, "REQUIREMENTS_ANALYZE", replace(tasks.REQUIREMENTS_ANALYZE, timeout_seconds=3.0)
    )
    draft = create(e, text=TYPED).json()["id"]
    fake.script = script
    a = done(e, draft)
    if outcome == "uncited":
        assert a["status"] == "succeeded" and a["requirements"] == []
        assert [f["kind"] for f in a["findings"]].count("uncited") == 1
    else:
        assert (a["status"], a["error"]["code"]) == ("failed", outcome)
        assert rows(e, "extracted_requirements") == rows(e, "requirement_findings") == 0


def test_every_post_replays_under_its_idempotency_key(env, fake):
    e = env
    k = {"Idempotency-Key": "same"}
    first = create(e, headers=e.h(**k))
    assert create(e, headers=e.h(**k)).json() == first.json()
    draft = first.json()["id"]
    files = [("files", ("a.md", b"# A"))]
    up = e.client.post(f"{base(e)}/{draft}/documents", files=files, headers=e.h(**{"Idempotency-Key": "up"}))
    again = e.client.post(
        f"{base(e)}/{draft}/documents", files=files, headers=e.h(**{"Idempotency-Key": "up"})
    )
    assert up.json() == again.json() and rows(e, "source_objects") == 1
    q = analyse(e, draft, **{"Idempotency-Key": "an"})
    assert analyse(e, draft, **{"Idempotency-Key": "an"}).json() == q.json()
    assert rows(e, "requirement_revisions") == 2 and rows(e, "requirement_analyses") == 1


def test_two_analyses_of_one_revision_at_once_give_one(env, fake):
    e = env
    draft = create(e, text=TYPED).json()["id"]
    out: list = []
    threads = [threading.Thread(target=lambda: out.append(analyse(e, draft))) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert {r.status_code for r in out} <= {202, 409}
    assert len({r.json()["id"] for r in out if r.status_code == 202}) == 1
    assert rows(e, "requirement_analyses") == 1


def test_racing_saves_and_an_approval_racing_an_edit(env, fake):
    e = env
    draft = create(e, text=TYPED).json()["id"]
    url = f"{base(e)}/{draft}"
    one = e.client.patch(url, json={"text": "one"}, headers=e.h(**{"If-Match": '"1"'}))
    two = e.client.patch(url, json={"text": "two"}, headers=e.h(**{"If-Match": '"1"'}))
    assert (one.status_code, two.status_code) == (200, 412)
    assert get(e, draft).json()["text"] == "one"
    fake.script = [answer([req("one", [1])])]
    a = done(e, draft)
    item = a["requirements"][0]
    items = f"{url}/analyses/{a['id']}/items/{item['id']}"
    e.client.patch(items, json={"review": "confirmed"}, headers=e.h(**{"If-Match": '"1"'}))
    version = get(e, draft).json()["version"]
    e.client.patch(url, json={"text": "three"}, headers=e.h(**{"If-Match": f'"{version}"'}))  # the edit wins
    late = e.client.post(f"{url}/approve", headers=e.h(**{"If-Match": f'"{version}"'}))
    assert late.status_code == 412
    now = get(e, draft).json()["version"]
    stale = e.client.post(f"{url}/approve", headers=e.h(**{"If-Match": f'"{now}"'}))
    assert stale.status_code == 409 and stale.json()["code"] == "BASELINE_NOT_READY"
    assert rows(e, "requirement_baselines") == 0


def test_losing_access_while_queued_and_archiving_mid_draft(env, fake):
    e = env
    dev = member(e, "dev", "developer")
    draft = create(e, text=TYPED, headers=dev).json()["id"]
    queued = analyse(e, draft, headers=dev).json()
    r = e.client.put(f"/v1/projects/{e.pid}/members/dev", json={"roles": ["viewer"]}, headers=e.h())
    assert r.status_code == 200
    drain(e)
    assert result(e, draft, queued["id"])["error"]["code"] == "ACCESS_REVOKED"
    assert (
        e.client.patch(
            f"{base(e)}/{draft}", json={"text": "x"}, headers=dev | {"If-Match": '"1"'}
        ).status_code
        == 403
    )

    other = create(e, text=TYPED).json()["id"]
    pending = analyse(e, other).json()
    life = e.client.post(
        f"/v1/projects/{e.pid}/lifecycle", json={"action": "archive", "reason": "x"}, headers=e.h()
    )
    assert life.status_code == 200
    drain(e)
    assert result(e, other, pending["id"])["error"]["code"] == "PROJECT_ARCHIVED"
    assert fake.requests == []
    for r in (
        e.client.patch(f"{base(e)}/{other}", json={"text": "x"}, headers=e.h(**{"If-Match": '"1"'})),
        analyse(e, other),
        e.client.post(f"{base(e)}/{other}/notes", json={"text": "x"}, headers=e.h()),
    ):
        assert r.status_code == 409 and r.json()["code"] == "PROJECT_ARCHIVED"


@pytest.mark.parametrize(
    ("name", "data", "outcome", "code"),
    [
        ("empty.txt", b"", "rejected", "EMPTY_UPLOAD"),
        ("fake.pdf", b"MZ\x90\x00 not a pdf", "rejected", "UNSUPPORTED_MEDIA_TYPE"),
        ("locked.pdf", fx.pdf(["x"], password="pw"), "added", None),  # parse decides: PDF_ENCRYPTED
        ("ünïcode – 名前.md", "# Überblick\n\nالنص من اليمين إلى اليسار. é".encode(), "added", None),
    ],
    ids=["zero-bytes", "renamed-binary", "encrypted", "unicode-rtl-combining"],
)
def test_hostile_and_unusual_files(env, name, data, outcome, code):
    e = env
    draft = create(e).json()["id"]
    f = put_files(e, draft, (name, data)).json()["files"][0]
    assert f["outcome"] == outcome
    if code:
        assert f["error"]["code"] == code
    else:
        assert get(e, draft).json()["documents"][0]["filename"] == name.replace("/", "")


def test_the_size_limit_and_the_same_name_with_other_bytes(env, monkeypatch):
    e = env
    monkeypatch.setattr(get_settings(), "content_max_bytes", 1024)
    draft = create(e).json()["id"]
    files = put_files(e, draft, ("max.txt", b"x" * 1024), ("over.txt", b"x" * 1025)).json()["files"]
    assert [f["outcome"] for f in files] == ["added", "rejected"]
    assert files[1]["error"]["status"] == 413 and files[1]["error"]["code"] == "DOCUMENT_TOO_LARGE"
    twins = put_files(e, draft, ("notes.md", b"# One"), ("notes.md", b"# Two")).json()["files"]
    assert [f["outcome"] for f in twins] == ["added", "added"]  # same name, other content: two documents
    assert twins[0]["document_id"] != twins[1]["document_id"]
    assert rows(e, "source_objects") == 3


def replace_outside_the_draft(e, draft, data):
    """The ordinary project documents route, not the draft's (INPROOM-311)."""
    [linked] = get(e, draft).json()["documents"]
    doc, seq = linked["document_id"], linked["seq"]
    r = e.client.put(
        f"/v1/projects/{e.pid}/documents/{doc}",
        files={"file": ("spec.md", data)},
        headers=e.h(**{"If-Match": f'"{seq}"'}),
    )
    assert r.status_code == 200, r.text


def test_a_document_replaced_outside_the_draft_is_repinned_when_analysed_again(env, fake):
    """INPROOM-311: analysing again pins the current document revisions in a new immutable draft revision."""
    e = env
    draft = create(e, text="").json()["id"]
    put_files(e, draft, ("spec.md", b"# Spec\n\nOrders ship within two days."))
    drain(e)
    fake.script = [answer([req("Orders ship within two days", [1])])]
    first = done(e, draft)
    before = get(e, draft).json()
    replace_outside_the_draft(e, draft, b"# Spec\n\nOrders ship the same day.")
    drain(e)
    assert result(e, draft, first["id"])["stale"]
    fake.script = [answer([req("Orders ship the same day", [1])])]
    second = done(e, draft)
    assert (second["status"], second["stale"], second["revision"]) == (
        "succeeded",
        False,
        before["revision"] + 1,
    )
    assert [r["text"] for r in second["requirements"]] == ["Orders ship the same day"]
    revs = {r["n"]: r for r in get(e, draft, "/revisions").json()}
    assert revs[before["revision"]]["documents"][0]["seq"] == 1  # history is immutable
    assert revs[before["revision"] + 1]["documents"][0]["seq"] == 2
    assert result(e, draft, first["id"])["revision"] == before["revision"]


def test_a_replacement_racing_a_queued_analysis_ends_it_instead_of_waiting(env, fake):
    """INPROOM-311: an analysis whose pinned parse was replaced away does not wait for a parse that never
    comes: it finishes, says why, and is stale; the next analysis uses the new revision."""
    e = env
    draft = create(e, text=TYPED).json()["id"]
    put_files(e, draft, ("spec.md", b"# Spec\n\nRefunds take five days."))
    drain(e)
    queued = analyse(e, draft).json()
    replace_outside_the_draft(e, draft, b"# Spec\n\nRefunds take one day.")
    fake.script = [answer([req("Users sign in with SSO", [1])])] * 2
    drain(e)
    a = result(e, draft, queued["id"])
    assert a["status"] == "succeeded" and a["stale"], a
    assert any("was replaced" in f["detail"] for f in a["findings"] if f["kind"] == "source_inaccessible")
    second = done(e, draft)
    assert second["status"] == "succeeded" and not second["stale"]
