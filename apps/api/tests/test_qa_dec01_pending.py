"""Independent QA probes for the 1 December hand-off; run explicitly."""

import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from scripts import affected_tests
from tests import test_confluence_sources_integration as conf
from tests import test_connection_sources_integration as attention
from tests import test_consistent_reads_integration as consistent_reads
from tests.sync_helpers import run_sync
from tests.test_document_api_integration import drain
from tests.test_documents_integration import settings
from tests.test_memory_api_integration import create, read
from tests.test_source_policies_integration import put

env, selected = conf.env, conf.selected
pytestmark = pytest.mark.integration


def test_snapshot_concurrent_creates_are_one_atomic_version(selected):
    e = selected
    drain(e)
    headers = [e.h() for _ in range(6)]
    ready = threading.Barrier(6)

    def post(h):
        ready.wait(timeout=20)
        return e.client.post(
            f"/v1/projects/{e.pid}/memory/snapshots", json={"reason": "concurrent QA"}, headers=h
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(post, headers))
    assert sorted(r.status_code for r in responses) == [200] * 5 + [201]
    assert {r.json()["version"] for r in responses} == {1}
    assert len({r.json()["sha256"] for r in responses}) == 1
    assert e.q("SELECT count(*) FROM memory_snapshots WHERE tenant_id=:t") == 1
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='memory.snapshot.created'") == 1
    )
    detail = read(e, 1).json()
    assert detail["withheld"] == 0 and detail["sha256"] == detail["served_sha256"]
    assert e.q("SELECT count(*) FROM memory_snapshot_entries WHERE tenant_id=:t") == detail["counts"]["lines"]


def test_classification_change_withholds_snapshot_in_every_read_surface(selected):
    e = selected
    drain(e)
    create(e, "before restriction", 201)
    assert "Runbooks" in read(e, 1).json()["markdown"]
    assert put(e, 0, classification="confidential").status_code == 200
    hidden = read(e, 1).json()
    assert hidden["withheld"] >= 1 and hidden["sha256"] != hidden["served_sha256"]
    assert "Runbooks" not in hidden["markdown"]
    assert not any(c["kind"] == "confluence" for c in hidden["citations"])
    markdown = read(e, 1, format="markdown")
    assert "Runbooks" not in markdown.text
    assert markdown.headers["etag"] == f'"{hidden["served_sha256"]}"'
    create(e, "restricted", 201)
    base = f"/v1/projects/{e.pid}/memory/snapshots"
    diff = e.client.get(f"{base}/2/diff?against=1", headers=e.h())
    verify = e.client.post(f"{base}/1/verify", headers=e.h())
    assert diff.status_code == verify.status_code == 200
    assert "Runbooks" not in diff.text + verify.text
    settings(e, max_classification="confidential")
    assert "Runbooks" in read(e, 1).json()["markdown"]
    assert read(e, 1).json()["withheld"] == 0


def test_attention_reads_stay_constant_with_two_thousand_unrelated_states(selected):
    e = selected
    assert run_sync({"confluence": e.conf.transport()}, e.tenant)["status"] == "SUCCEEDED"
    before, rows = attention.read(e)
    assert rows == 1
    attention.add_other_states(e, 2000)
    after, rows = attention.read(e)
    assert after == before and rows == 1


def test_ci_selection_error_reports_smoke_fallback():
    result = subprocess.run(
        ["uv", "run", "python", "scripts/affected_tests.py", "qa-nonexistent-base-20261201"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "smoke set only" in result.stderr
    assert set(result.stdout.splitlines()) == set(affected_tests.select([], {}))


@pytest.mark.usefixtures("no_content_jobs")
@pytest.mark.parametrize(
    ("read_page", "module", "between"),
    [
        (consistent_reads.attention, consistent_reads.connection_health, "connection_sources"),
        (consistent_reads.sources, consistent_reads.connection_health, "connection_sources"),
        (consistent_reads.impact, consistent_reads.connection_health, "connection_sources"),
        (consistent_reads.status, consistent_reads.sync_status, "_sources"),
    ],
    ids=["attention", "sources", "impact", "sync-status"],
)
def test_consistency_regression_detects_removing_the_snapshot(
    selected, monkeypatch, read_page, module, between
):
    """Negative control: the delivered assertion must fail when snapshot isolation is removed."""
    real = module.tenant_session
    monkeypatch.setattr(module, "tenant_session", lambda tenant, **kw: real(tenant))
    with pytest.raises(AssertionError):
        consistent_reads.test_a_commit_while_a_page_is_read_does_not_mix_two_moments(
            selected, monkeypatch, read_page, module, between
        )
