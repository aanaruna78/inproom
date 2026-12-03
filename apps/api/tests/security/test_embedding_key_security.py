"""INPROOM-268 (story INPROOM-249 AC 8): a project's own embedding key leaks nowhere, and members see only
that a key is used. Tenant isolation of vectors and keys is in test_tenant_isolation.py
(TENANT_SCOPED_TABLES)."""

import base64
import json
import logging

import pytest
from sqlalchemy import text

from app.db_schema import TENANT_SCOPED_TABLES
from tests import test_model_api_integration as api
from tests.fakes.models import FakeEmbeddings
from tests.security.conftest import record
from tests.test_documents_integration import member
from tests.test_embed_job_keys_integration import documents
from tests.test_embedding_keys_integration import MODEL, emb, env
from tests.test_model_broker_integration import grant, revoke, rotate, store

pytestmark = pytest.mark.integration
__all__ = ["emb", "env"]  # fixtures
# no shape the INPROOM-35 scrubber knows: what is found here was not merely scrubbed elsewhere
FIRST, SECOND = "zqCANARYembfirst" + "a" * 20, "zqCANARYembsecond" + "b" * 20


def forms(value):
    raw = value.encode()
    return {value, raw.hex(), base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode()}


def test_no_embedding_key_leaks_anywhere(emb, env, owner_engine, caplog):
    """Drive indexing, queries, rejections and echoes, then search every response, table and log line."""
    caplog.set_level(logging.DEBUG)
    e, seen = env, []
    base = f"/v1/projects/{e.pid}/knowledge"

    def go(method, path, **body):
        r = e.client.request(method, path, json=body or None, headers=e.h())
        seen.append(r)
        return r

    kid = store(e, emb, key=FIRST)
    grant(e, kid, MODEL)
    documents(e, 2)
    api.drain(e)
    for scenario in (
        {},
        {"status": 401, "raw": FIRST.encode()},  # a provider that echoes the key
        {"status": 400, "raw": json.dumps({"error": {"message": FIRST, "code": FIRST}}).encode()},
        {"status": 429, "headers": {"Retry-After": "1"}, "raw": FIRST.encode()},
        {"status": 500, "raw": FIRST.encode()},
        {"raw": FIRST.encode()},
        {"drop": True},
    ):
        emb.script[:] = [scenario]
        go("POST", f"{base}/search", query="quicksilver heron")
        go("POST", f"{base}/retrieve", query="quicksilver heron")
        api.upload(e, f"x{len(seen)}.md", f"# New {len(seen)}\n\nAnother heron number {len(seen)}.".encode())
        api.drain(e)  # the embed job meets the same reply
        for path in (f"{base}/index", f"{base}/index/failures", f"/v1/projects/{e.pid}/models"):
            go("GET", path)
    emb.script[:] = [{}]
    emb.models = {}
    rotate(e, kid, key=SECOND)
    api.drain(e)
    go("POST", f"{base}/search", query="quicksilver heron")
    go("POST", f"{base}/reindex", scope="embeddings", reason="leak scan")
    revoke(e, kid)
    for what in ("search", "retrieve"):
        go("POST", f"{base}/{what}", query="quicksilver heron")
    go("POST", f"{base}/reindex", scope="embeddings", reason="leak scan")
    go("GET", f"{base}/index")
    assert {r.status_code for r in seen} >= {200, 202, 503}

    secret = {f for v in (FIRST, SECOND) for f in forms(v)} | {FakeEmbeddings.KEY}

    def clean(where, dump):
        found = [s[:12] for s in secret if s.lower() in dump.lower()]
        assert not found, f"{found} in {where}"

    for r in seen:
        clean(f"response of {r.request.method} {r.request.url}", r.text + str(r.headers))
    clean("logs", caplog.text)
    with owner_engine.connect() as conn:
        for table in TENANT_SCOPED_TABLES:
            column = "id" if table == "tenants" else "tenant_id"
            rows = f"SELECT coalesce(string_agg(x::text, ' '), '') FROM {table} x WHERE {column}=:t"
            clean(f"table {table}", conn.execute(text(rows), {"t": e.tenant}).scalar())
    for _, headers, sent in emb.requests:
        clean("an embedding request body", json.dumps(sent))
        carrying = [k for k, v in headers.items() if any(c in v for c in (FIRST, SECOND))]
        assert [k.lower() for k in carrying] in ([], ["authorization"])
    assert {k for k, _ in emb.sent()} == {FIRST, SECOND}  # and never the deployment's
    record("embedding with a customer key", "key leak scan", "none found", "none found")


@pytest.mark.parametrize("role", ["project_admin", "developer", "viewer"])
def test_members_see_that_a_key_embeds_but_nothing_about_it(emb, env, role):
    kid = store(env, emb, key=FIRST)
    grant(env, kid, MODEL)
    h = member(env, "mo", role)
    models = env.client.get(f"/v1/projects/{env.pid}/models", headers=h)
    status = env.client.get(f"/v1/projects/{env.pid}/knowledge/index", headers=h)
    assert models.json()["embedder"]["key"] == "customer" and status.json()["embedding_key"] == "customer"
    for r in (models, status):
        assert kid not in r.text and FIRST not in r.text


@pytest.mark.parametrize("role", ["project_admin", "developer", "viewer"])
def test_only_tenant_admins_grant_a_key_for_the_embedding_model(emb, env, role):
    kid = store(env, emb, key=FIRST)
    r = env.client.put(
        f"/v1/model-keys/{kid}/grants/{env.pid}", json={"models": [MODEL]}, headers=member(env, "mo", role)
    )
    assert r.status_code in (403, 404)
    assert env.q("SELECT count(*) FROM model_key_grants WHERE tenant_id=:t") == 0
