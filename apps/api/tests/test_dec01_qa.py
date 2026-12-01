"""QA's probes of 1 December 2026, committed unchanged: snapshot rollback (INPROOM-35), Confluence retry
(INPROOM-243) and the embedder policy over real HTTP (INPROOM-238)."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from sqlalchemy import event

from app.config import get_settings
from app.content import embeddings
from app.db import get_engine
from tests import test_confluence_sources_integration as conf
from tests.fakes import confluence as fc
from tests.test_document_api_integration import drain
from tests.test_documents_integration import upload
from tests.test_memory_api_integration import create
from tests.test_model_api_integration import policy

env, selected = conf.env, conf.selected
pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def fresh_embedder():
    yield
    embeddings.get_embedder.cache_clear()


def test_snapshot_entry_write_failure_rolls_back_version_and_audit(selected):
    e = selected
    drain(e)

    def fail_entries(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO memory_snapshot_entries"):
            raise RuntimeError("QA simulated entry write failure")

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", fail_entries)
    try:
        with pytest.raises(RuntimeError, match="QA simulated entry write failure"):
            create(e)
    finally:
        event.remove(engine, "before_cursor_execute", fail_entries)
    for table in ("memory_snapshots", "memory_snapshot_entries"):
        assert e.q(f"SELECT count(*) FROM {table} WHERE tenant_id=:t") == 0
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='memory.snapshot.created'") == 0
    )
    assert create(e, "recovered", 201)["version"] == 1


def test_confluence_retry_distinguishes_same_ending_tokens(env):
    e = env
    twin = "ATATT-QA-TWIN-" + "0" * 40 + fc.VALID_TOKEN[-4:]
    e.conf.users[twin] = e.conf.users[fc.VALID_TOKEN]
    body = {"provider": "confluence", "display_name": "QA", "base_url": conf.SITE, "email": fc.EMAIL}
    headers = e.h(**{"Idempotency-Key": "qa-confluence-twin"})
    first = e.client.post("/v1/connections", json=body | {"token": fc.VALID_TOKEN}, headers=headers)
    refused = e.client.post("/v1/connections", json=body | {"token": twin}, headers=headers)
    replay = e.client.post("/v1/connections", json=body | {"token": fc.VALID_TOKEN}, headers=headers)
    assert first.status_code == replay.status_code == 201
    assert (refused.status_code, refused.json()["code"]) == (422, "IDEMPOTENCY_KEY_REUSED")
    assert replay.json() == first.json() and replay.headers["Idempotent-Replayed"] == "true"
    assert e.q("SELECT count(*) FROM source_connections WHERE tenant_id=:t") == 1


def test_embedding_policy_at_the_actual_http_boundary(env, monkeypatch):
    """Use the real embedder adapter and a recording HTTP server, without replacing get_embedder."""
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, body))
            data = {
                "data": [{"index": i, "embedding": [1.0] + [0.0] * 255} for i in range(len(body["input"]))]
            }
            payload = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"

    def configure(**values):
        for key, value in values.items():
            monkeypatch.setenv(f"INPROOM_EMBEDDING_{key.upper()}", str(value))
        get_settings.cache_clear()
        embeddings.get_embedder.cache_clear()

    try:
        configure(
            provider="openai-compatible",
            base_url=f"{origin}/v1",
            allowed_hosts=origin,
            location="cloud",
            model="qa-network",
            dimensions=256,
        )
        policy(env, "local_only")
        assert (
            upload(env, "network.md", b"# Quicksilver\n\nA heron lives in the quicksilver queue.").status_code
            == 201
        )
        drain(env)
        base = f"/v1/projects/{env.pid}/knowledge"
        hybrid = env.client.post(f"{base}/retrieve", json={"query": "quicksilver"}, headers=env.h())
        assert hybrid.status_code == 200 and hybrid.json()["degraded_reason"] == "policy"
        for path, body in (
            ("search", {"query": "quicksilver"}),
            ("retrieve", {"query": "quicksilver", "mode": "semantic"}),
        ):
            denied = env.client.post(f"{base}/{path}", json=body, headers=env.h())
            assert (denied.status_code, denied.json()["code"]) == (403, "EMBEDDING_POLICY_DENIED")
        assert received == []
        policy(env, "cloud_allowed")
        drain(env)
        assert received and all(path == "/v1/embeddings" for path, _ in received)
        configure(location="local", local_allowed_hosts=origin)
        policy(env, "local_only")
        received.clear()
        response = env.client.post(f"{base}/search", json={"query": "quicksilver"}, headers=env.h())
        assert response.status_code == 200, response.text
        assert received and received[-1][1]["input"] == ["quicksilver"]
        configure(local_allowed_hosts="")
        count = len(received)
        with pytest.raises(ValueError):
            embeddings.get_embedder()
        assert len(received) == count
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
