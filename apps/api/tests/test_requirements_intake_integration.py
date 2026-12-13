"""INPROOM-305 (story INPROOM-46 AC 1): requirement drafts from typed text and project documents; every
change is an immutable revision pinning each document's revision and SHA-256; uploads are scanned when a
scanner is configured; contributors edit, everyone in the project reads."""

import hashlib
import json

import pytest

from app.config import get_settings
from app.sync import worker
from tests import parsing_fixtures as fx
from tests import test_confluence_sources_integration as conf
from tests.fakes.clamd import EICAR, FakeClamd
from tests.test_documents_integration import member, settings

pytestmark = pytest.mark.integration
env = conf.env


def base(e):
    return f"/v1/projects/{e.pid}/requirements"


def create(e, headers=None, **body):
    return e.client.post(
        base(e), json={"title": "Login", "text": "Users sign in"} | body, headers=headers or e.h()
    )


def put_files(e, draft, *files, headers=None):
    return e.client.post(
        f"{base(e)}/{draft}/documents", files=[("files", f) for f in files], headers=headers or e.h()
    )


def get(e, draft, path=""):
    return e.client.get(f"{base(e)}/{draft}{path}", headers=e.h())


def drain(e):
    while worker.run_once("w", transports={}, schedule=False, tenant=e.tenant) is not None:
        pass


@pytest.fixture
def clamd(monkeypatch):
    fake = FakeClamd()
    monkeypatch.setenv("INPROOM_CLAMAV_ADDRESS", fake.address)
    get_settings.cache_clear()
    yield fake
    fake.close()


def test_a_draft_starts_at_revision_one_and_is_audited(env):
    e = env
    r = create(e)
    assert r.status_code == 201, r.text
    draft = r.json()
    assert (draft["status"], draft["version"], draft["revision"], draft["documents"]) == ("draft", 1, 1, [])
    assert draft["latest_analysis"] is None
    revs = get(e, draft["id"], "/revisions").json()
    assert [v["n"] for v in revs] == [1]
    snapshot = {"title": "Login", "text": "Users sign in", "documents": []}
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert revs[0]["sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='requirements.draft.created'")
        == 1
    )
    assert get(e, draft["id"]).headers["ETag"] == '"1"'


@pytest.mark.parametrize(
    "body",
    [{"title": ""}, {"title": "x" * 301}, {"text": "x" * 50_001}, {"jira": "ABC-1"}],
    ids=["empty-title", "long-title", "long-text", "unknown-field"],
)
def test_invalid_drafts_are_refused(env, body):
    assert create(env, **body).status_code == 422


def test_a_retried_create_with_the_same_key_creates_one_draft(env):
    e = env
    headers = e.h(**{"Idempotency-Key": "k1"})
    first, again = create(e, headers=headers), create(e, headers=headers)
    assert first.status_code == again.status_code == 201
    assert first.json()["id"] == again.json()["id"]
    assert e.q("SELECT count(*) FROM requirement_drafts WHERE tenant_id=:t") == 1


def test_edits_need_the_current_version_and_only_changes_make_revisions(env):
    e = env
    draft = create(e).json()["id"]
    url = f"{base(e)}/{draft}"
    assert e.client.patch(url, json={"text": "new"}, headers=e.h()).status_code == 428
    stale = e.client.patch(url, json={"text": "new"}, headers=e.h(**{"If-Match": '"7"'}))
    assert stale.status_code == 412
    same = e.client.patch(url, json={"title": "Login"}, headers=e.h(**{"If-Match": '"1"'}))
    assert same.status_code == 200 and (same.json()["version"], same.json()["revision"]) == (1, 1)
    r = e.client.patch(url, json={"text": "Users sign in with SSO"}, headers=e.h(**{"If-Match": '"1"'}))
    assert r.status_code == 200 and (r.json()["version"], r.json()["revision"]) == (2, 2)
    assert r.headers["ETag"] == '"2"'
    revs = get(e, draft, "/revisions").json()
    assert [(v["n"], v["text"]) for v in revs] == [(2, "Users sign in with SSO"), (1, "Users sign in")]
    assert get(e, draft, "/revisions/1").json()["text"] == "Users sign in"
    assert get(e, draft, "/revisions/9").status_code == 404


def test_several_files_each_get_a_result_and_one_revision(env):
    e = env
    draft = create(e).json()["id"]
    pdf = fx.pdf(["Requirements\nLogin with SSO"], title="Spec")
    r = put_files(
        e,
        draft,
        ("spec.pdf", pdf),
        ("notes.md", b"# Notes\nMust log out after 30 minutes"),
        ("tool.exe", b"MZ\x90\x00binary"),
        ("copy.md", b"# Notes\nMust log out after 30 minutes"),
    )
    assert r.status_code == 200, r.text
    files = r.json()["files"]
    assert [f["outcome"] for f in files] == ["added", "added", "rejected", "duplicate"]
    assert files[2]["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE" and files[2]["error"]["status"] == 415
    assert files[3]["document_id"] == files[1]["document_id"]
    assert all(f["scan"] == "not_scanned" for f in files[:2])
    body = r.json()["draft"]
    assert (body["revision"], body["version"]) == (2, 2)
    assert [d["filename"] for d in body["documents"]] == ["spec.pdf", "notes.md"]
    assert {d["parse_status"] for d in body["documents"]} == {"PENDING"}
    pinned = get(e, draft, "/revisions/2").json()["documents"]
    assert [(p["filename"], p["seq"], p["sha256"]) for p in pinned] == [
        ("spec.pdf", 1, hashlib.sha256(pdf).hexdigest()),
        ("notes.md", 1, files[1]["sha256"]),
    ]
    drain(e)
    assert {d["parse_status"] for d in get(e, draft).json()["documents"]} == {"READY"}
    # Uploaded into a draft = an ordinary project document: listed, versioned and audited as an upload.
    assert e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='content.upload'") == 2
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='requirements.document.added'")
        == 2
    )
    again = put_files(e, draft, ("again.md", b"# Notes\nMust log out after 30 minutes"))
    assert [f["outcome"] for f in again.json()["files"]] == ["duplicate"]
    assert again.json()["draft"]["revision"] == 2  # nothing new


def test_file_count_settings_and_archived_projects_gate_uploads(env, monkeypatch):
    e = env
    draft = create(e).json()["id"]
    monkeypatch.setattr(get_settings(), "requirements_max_files", 2)
    r = put_files(e, draft, ("a.md", b"# a"), ("b.md", b"# b"), ("c.md", b"# c"))
    assert r.status_code == 422 and r.json()["code"] == "TOO_MANY_FILES"
    settings(e, allowed_kinds=["git", "jira", "confluence"])
    r = put_files(e, draft, ("a.md", b"# a"))
    assert r.status_code == 409 and r.json()["code"] == "UPLOADS_NOT_ALLOWED"
    settings(e, allowed_kinds=["git", "jira", "confluence", "upload"])
    life = e.client.post(
        f"/v1/projects/{e.pid}/lifecycle", json={"action": "archive", "reason": "done"}, headers=e.h()
    )
    assert life.status_code == 200, life.text
    for r in (put_files(e, draft, ("a.md", b"# a")), create(e)):
        assert r.status_code == 409 and r.json()["code"] == "PROJECT_ARCHIVED"
    assert get(e, draft).status_code == 200  # still readable
    assert e.q("SELECT count(*) FROM source_objects WHERE tenant_id=:t") == 0


def test_project_documents_can_be_linked_replaced_and_removed(env):
    e = env
    draft = create(e).json()["id"]
    doc = e.client.post(
        f"/v1/projects/{e.pid}/documents", files={"file": ("rules.md", b"# Rules v1")}, headers=e.h()
    ).json()["document_id"]
    link = f"{base(e)}/{draft}/documents/link"
    r = e.client.post(link, json={"document_id": doc}, headers=e.h())
    assert r.status_code == 200 and r.json()["revision"] == 2
    assert e.client.post(link, json={"document_id": doc}, headers=e.h()).json()["revision"] == 2  # no-op
    ghost = e.client.post(link, json={"document_id": e.pid}, headers=e.h())
    assert ghost.status_code == 404 and ghost.json()["code"] == "DOCUMENT_NOT_FOUND"

    url = f"{base(e)}/{draft}/documents/{doc}"
    assert e.client.put(url, files={"file": ("rules.md", b"# Rules v2")}, headers=e.h()).status_code == 428
    stale = e.client.put(url, files={"file": ("rules.md", b"# Rules v2")}, headers=e.h(**{"If-Match": '"5"'}))
    assert stale.status_code == 412
    same = e.client.put(url, files={"file": ("rules.md", b"# Rules v1")}, headers=e.h(**{"If-Match": '"1"'}))
    assert same.status_code == 200 and same.json()["revision"] == 2  # identical bytes: nothing new
    r = e.client.put(url, files={"file": ("rules.md", b"# Rules v2")}, headers=e.h(**{"If-Match": '"1"'}))
    assert r.status_code == 200 and r.json()["revision"] == 3
    assert [(p["seq"], p["sha256"]) for p in get(e, draft, "/revisions/3").json()["documents"]] == [
        (2, hashlib.sha256(b"# Rules v2").hexdigest())
    ]
    assert get(e, draft, "/revisions/2").json()["documents"][0]["seq"] == 1  # older revisions keep theirs

    assert e.client.delete(url, headers=e.h()).status_code == 204
    assert e.client.delete(url, headers=e.h()).status_code == 404
    after = get(e, draft).json()
    assert (after["revision"], after["documents"]) == (4, [])
    assert get(e, draft, "/revisions/4").json()["documents"] == []
    project_doc = e.client.get(f"/v1/projects/{e.pid}/content/upload/{e.pid}/{doc}", headers=e.h())
    assert (
        project_doc.status_code == 200 and project_doc.json()["status"] != "DELETED"
    )  # the project keeps it
    assert e.client.post(link, json={"document_id": doc}, headers=e.h()).json()["revision"] == 5  # re-link

    e.client.delete(f"/v1/projects/{e.pid}/documents/{doc}", headers=e.h())
    gone = e.client.post(link, json={"document_id": doc}, headers=e.h())
    assert gone.status_code == 404  # a deleted document cannot be added
    assert get(e, draft).json()["documents"][0]["status"] == "DELETED"  # the draft shows it went


def test_drafts_are_listed_newest_first_in_pages(env):
    e = env
    ids = [create(e, title=f"Draft {i}").json()["id"] for i in range(3)]
    page = e.client.get(f"{base(e)}?limit=2", headers=e.h()).json()
    assert [d["id"] for d in page["items"]] == ids[::-1][:2]
    rest = e.client.get(f"{base(e)}?limit=2&cursor={page['next_cursor']}", headers=e.h()).json()
    assert [d["id"] for d in rest["items"]] == ids[:1] and rest["next_cursor"] is None


def test_contributors_edit_and_everyone_in_the_project_reads(env, clamd):
    e = env
    draft = create(e).json()["id"]
    viewer, developer, qa = (
        member(e, "vic", "viewer"),
        member(e, "dev", "developer"),
        member(e, "qa", "qa_lead"),
    )
    for headers in (viewer, qa):
        assert create(e, headers=headers).status_code == 403
        assert put_files(e, draft, ("x.md", b"# x"), headers=headers).status_code == 403
        assert e.client.get(f"{base(e)}/{draft}", headers=headers).status_code == 200
    assert clamd.scanned == []  # nothing of a refused caller is read or scanned
    assert create(e, headers=developer).status_code == 201
    r = put_files(e, draft, ("dev.md", b"# Dev notes"), headers=developer)
    assert r.status_code == 200 and r.json()["files"][0]["outcome"] == "added"


def test_scanned_uploads_are_clean_or_refused(env, clamd):
    e = env
    draft = create(e).json()["id"]
    r = put_files(e, draft, ("ok.md", b"# Fine"), ("bad.txt", b"note " + EICAR))
    assert r.status_code == 200, r.text
    ok, bad = r.json()["files"]
    assert (ok["outcome"], ok["scan"]) == ("added", "clean")
    assert (bad["outcome"], bad["error"]["code"], bad["error"]["status"]) == (
        "rejected",
        "DOCUMENT_INFECTED",
        422,
    )
    assert r.json()["draft"]["documents"][0]["scan"] == "clean"
    assert (
        e.q(
            "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='content.upload' "
            "AND outcome='DENIED'"
        )
        == 1
    )
    assert e.q("SELECT count(*) FROM source_objects WHERE tenant_id=:t") == 1  # the infected file: nowhere

    clamd.mode = "down"
    r = put_files(e, draft, ("later.md", b"# Later"))
    assert r.json()["files"][0]["error"] == {
        "status": 503,
        "code": "SCANNER_UNAVAILABLE",
        "detail": r.json()["files"][0]["error"]["detail"],
        "retryable": True,
    }
    assert r.json()["draft"]["revision"] == 2

    # The project's own upload route scans the same way.
    plain = e.client.post(f"/v1/projects/{e.pid}/documents", files={"file": ("p.md", b"# P")}, headers=e.h())
    assert plain.status_code == 503 and plain.headers["Retry-After"] == "30"
    clamd.mode = "limit"
    plain = e.client.post(f"/v1/projects/{e.pid}/documents", files={"file": ("p.md", b"# P")}, headers=e.h())
    assert plain.status_code == 413 and plain.json()["code"] == "SCAN_LIMIT_EXCEEDED"
    clamd.mode = "ok"
    infected = e.client.post(
        f"/v1/projects/{e.pid}/documents", files={"file": ("v.md", EICAR)}, headers=e.h()
    )
    assert infected.status_code == 422 and infected.json()["code"] == "DOCUMENT_INFECTED"
    plain = e.client.post(f"/v1/projects/{e.pid}/documents", files={"file": ("p.md", b"# P")}, headers=e.h())
    assert plain.status_code == 201 and plain.json()["scan"] == "clean"
    assert e.q("SELECT count(*) FROM source_objects WHERE tenant_id=:t") == 2
