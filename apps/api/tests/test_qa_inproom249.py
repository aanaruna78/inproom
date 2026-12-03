"""Independent INPROOM-249 acceptance and regression probes."""

import json
import re
from pathlib import Path

import pytest
from sqlalchemy import text

from app.content import embed as jobs
from app.models.contract import ModelSecretUnreadable
from app.modules.model_broker import Broker
from tests import test_embed_job_keys_integration as indexing
from tests import test_embedding_keys_integration as queries
from tests import test_model_api_integration as api
from tests.test_model_broker_integration import KEY, NEW, key_row, revoke, rotate, store

env, emb, k, e = queries.env, queries.emb, indexing.k, queries.e
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("change", ["revoke", "remove grant"])
def test_revocation_after_a_rejected_batch_stops_single_input_retries(k, emb, change):
    kid = queries.own_embedding_key(k, emb)

    def change_key(body):
        if change == "revoke":
            revoke(k, kid)
        else:
            response = k.client.delete(f"/v1/model-keys/{kid}/grants/{k.pid}", headers=k.h())
            assert response.status_code == 204
        return ""

    emb.script[:] = [{"status": 400, "text": change_key}, {}]
    indexing.documents(k)
    api.drain(k)
    if change == "revoke":
        assert key_row(k, kid)["status"] == "REVOKED"
    diagnostic = {"requests": len(emb.sent()), "vectors": indexing.vectors(k), "change": change}
    assert len(emb.sent()) == 1, json.dumps(diagnostic)
    assert indexing.vectors(k) == 0


def test_rotation_after_a_rejected_batch_uses_the_new_key_for_single_input_retries(k, emb):
    kid = queries.own_embedding_key(k, emb)
    emb.models = {}
    emb.script[:] = [{"status": 400, "text": lambda body: rotate(k, kid, key=NEW) or ""}, {}]
    indexing.documents(k)
    api.drain(k)
    keys = [key for key, _ in emb.sent()]
    assert keys[0] == KEY and len(keys) > 1
    diagnostic = {
        "requests": len(keys),
        "old_key_retries": sum(key == KEY for key in keys[1:]),
        "stored_provenance": indexing.made_with(k),
        "current_key_version": key_row(k, kid)["version"],
    }
    assert all(key == NEW for key in keys[1:]), json.dumps(diagnostic)
    assert indexing.made_with(k) == [f"{kid}/2"]


def test_rejected_customer_key_is_visible_as_a_paused_index(k, emb):
    kid = queries.own_embedding_key(k, emb)
    emb.script[:] = [{"status": 401}]
    indexing.documents(k)
    api.drain(k)
    assert indexing.last_embed(k)["stopped"] == "key"
    assert key_row(k, kid)["last_rejected_at"]
    state = indexing.status(k)
    assert state["paused"] == "key" and state["paused_reason"], json.dumps(state)
    assert state["pending"] == 0
    assert indexing.embedder(k)["reason"] == "key"


def test_unreadable_customer_key_is_visible_as_a_paused_index(k, emb, monkeypatch):
    queries.own_embedding_key(k, emb)

    def unreadable(self, row):
        raise ModelSecretUnreadable("Stored key cannot be decrypted")

    monkeypatch.setattr(Broker, "_open", unreadable)
    indexing.documents(k, 1)
    api.drain(k)
    assert emb.sent() == [] and indexing.last_embed(k)["stopped"] == "key"
    state = indexing.status(k)
    assert state["paused"] == "key" and state["paused_reason"], json.dumps(state)
    assert state["pending"] == 0


def test_ambiguous_chat_and_embedding_names_are_explicitly_refused(env, emb, monkeypatch):
    # INPROOM-271: rejecting the configuration was the accepted alternative fix.
    queries.settings(monkeypatch, embedding_model="m0")
    kid = store(env, emb)
    granted = env.client.put(
        f"/v1/model-keys/{kid}/grants/{env.pid}", json={"models": ["m0"]}, headers=env.h()
    )
    listed = env.client.get(f"/v1/projects/{env.pid}/models", headers=env.h())
    asked = api.ask(env)
    for response in (granted, listed, asked):
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "MODEL_NOT_CONFIGURED", response.text
        assert "INPROOM_EMBEDDING_MODEL" in response.json()["detail"]
    assert emb.sent() == []


def test_on_site_explicit_embedding_grant_does_not_fall_back_after_revocation(k, emb, monkeypatch):
    queries.settings(monkeypatch, embedding_location="local", embedding_local_allowed_hosts=emb.origin)
    kid = queries.own_embedding_key(k, emb)
    revoke(k, kid)
    indexing.documents(k)
    api.drain(k)
    assert emb.sent() == [] and indexing.status(k)["paused"] == "key"


def test_rotating_and_revoking_a_key_keep_existing_vectors(k, emb):
    kid = queries.own_embedding_key(k, emb)
    indexing.documents(k)
    api.drain(k)
    before = indexing.vectors(k)
    assert before == 3
    emb.models = {}
    rotate(k, kid, key=NEW)
    emb.requests.clear()
    api.drain(k)
    assert indexing.vectors(k) == before and emb.sent() == []
    assert indexing.made_with(k) == [f"{kid}/1"]
    revoke(k, kid)
    assert indexing.vectors(k) == before


def test_without_any_new_text_no_existing_vector_is_reembedded(k, emb, monkeypatch):
    queries.own_embedding_key(k, emb)
    indexing.documents(k, 2)
    api.drain(k)
    assert indexing.vectors(k) == 2
    emb.requests.clear()
    from app.db import tenant_session

    with tenant_session(k.tenant) as conn:
        jobs.queue_embed(conn, k.tenant, k.pid, "manual")
    api.drain(k)
    assert emb.sent() == [] and indexing.vectors(k) == 2


def test_the_documented_upgrade_query_lists_affected_projects_and_clears_on_grant(k, emb, owner_engine):
    doc = Path(__file__).resolve().parents[3] / "docs/operations/vector-index.md"
    sql = re.search(r"```sql\n(SELECT p\.tenant_id,.*?;)\n```", doc.read_text(), re.S).group(1)
    sql = sql.replace(":'embedding_model'", ":embedding_model")

    def affected():
        with owner_engine.connect() as conn:
            rows = conn.execute(text(sql), {"embedding_model": queries.MODEL}).mappings()
            return {str(row["project_id"]) for row in rows if row["tenant_id"] == k.tenant}

    assert k.pid in affected()
    queries.own_embedding_key(k, emb)
    assert k.pid not in affected()


def test_answer_exposes_the_missing_embedding_key_degradation_reason(e, emb):
    queries.keyed(e, emb)
    emb.chat.script[:] = [api.answer(1)]
    response = api.ask(e)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "answered" and body["degraded"] == ["semantic"]
    assert emb.sent() == []
    assert body.get("degraded_reason") == "key", response.text


def test_same_name_at_the_same_provider_still_accepts_the_embedding_grant(env, emb, monkeypatch):
    from app.config import get_settings

    models = json.loads(get_settings().models)
    models[0].update(name=queries.MODEL, base_url=emb.origin + "/v1")
    queries.settings(monkeypatch, models=json.dumps(models))
    queries.own_embedding_key(env, emb)
    listed = env.client.get(f"/v1/projects/{env.pid}/models", headers=env.h())
    assert listed.status_code == 200, listed.text
    assert listed.json()["embedder"]["key"] == "customer"
    assert queries.post(env, "search", query=queries.QUERY).status_code == 200
    assert {key for key, _ in emb.sent()} == {KEY}


@pytest.mark.parametrize("reason", ["policy", "unavailable"])
def test_answer_also_preserves_policy_and_provider_degradation_reasons(e, emb, monkeypatch, reason):
    if reason == "policy":
        api.configure(monkeypatch, emb.chat, locations=("local",))
        api.policy(e, "local_only")
    else:
        emb.script[:] = [{"status": 500}]
    emb.chat.script[:] = [api.answer(1)]
    response = api.ask(e)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "answered" and body["degraded"] == ["semantic"]
    assert body["degraded_reason"] == reason
