"""INPROOM-267 (story INPROOM-249 AC 2, 4, 5, 6): the embed job on the project's own key.

The fake embeddings server records every request with its credential
(tests/test_embedding_keys_integration.py)."""

import pytest

from app.models.contract import ModelSecretUnavailable
from app.modules.model_broker import Broker
from tests import test_model_api_integration as api
from tests.fakes.models import FakeEmbeddings
from tests.test_embedding_keys_integration import MODEL, emb, env, keyed, own_embedding_key, settings
from tests.test_model_broker_integration import KEY, NEW, key_row, revoke, rotate

pytestmark = pytest.mark.integration
__all__ = ["emb", "env"]  # fixtures


def documents(e, n=3, prefix="d"):
    for i in range(n):
        api.upload(
            e, f"{prefix}{i}.md", f"# Part {i}\n\nThe quicksilver queue number {i} is named heron.".encode()
        )


def vectors(e):
    return e.q("SELECT count(*) FROM chunk_embeddings WHERE tenant_id=:t")


def made_with(e):
    return e.q(
        "SELECT array_agg(DISTINCT coalesce(key_id::text, '-') || '/' || coalesce(key_version::text, '-')) "
        "FROM chunk_embeddings WHERE tenant_id=:t"
    )


def queued(e):
    return e.q(
        "SELECT count(*) FROM sync_jobs WHERE tenant_id=:t AND source_kind='embed' AND status='QUEUED'"
    )


def last_embed(e):
    return e.q(
        "SELECT result FROM sync_jobs WHERE tenant_id=:t AND source_kind='embed' "
        "ORDER BY coalesce(finished_at, created_at) DESC LIMIT 1"
    )


def status(e):
    return e.client.get(f"/v1/projects/{e.pid}/knowledge/index", headers=e.h()).json()


def embedder(e):
    return e.client.get(f"/v1/projects/{e.pid}/models", headers=e.h()).json()["embedder"]


@pytest.fixture
def k(emb, env):
    """A project that holds a key for its chat model only, before it has any content."""
    keyed(env, emb)
    return env


# ---------------------------------------------------------------- AC 4: paused without a key, resumed


def test_a_project_with_keys_is_not_indexed_until_the_embedding_model_is_granted(k, emb):
    documents(k)
    api.drain(k)
    assert emb.sent() == [] and vectors(k) == 0
    assert "embedding model" in last_embed(k)["skipped"]
    s = status(k)
    assert (s["embedding_key"], s["paused"], s["pending"], s["allowed"]) == ("unavailable", "key", 0, True)
    assert "embedding model" in s["paused_reason"]
    assert (embedder(k)["key"], embedder(k)["reason"], embedder(k)["model"]) == ("unavailable", "key", MODEL)

    kid = own_embedding_key(k, emb)
    assert queued(k) == 1  # without anyone asking
    api.drain(k)
    assert {key for key, _ in emb.sent()} == {KEY} and vectors(k) == 3
    assert made_with(k) == [f"{kid}/1"]
    s = status(k)
    assert (s["embedding_key"], s["paused"], s["pending"], s["embedded"]) == ("customer", None, 0, 3)
    assert (embedder(k)["key"], embedder(k)["reason"]) == ("customer", None)
    assert key_row(k, kid)["last_used_at"]


def test_a_revocation_between_batches_stops_the_next_one(k, emb, monkeypatch):
    settings(monkeypatch, embedding_batch_size="1")
    kid = own_embedding_key(k, emb)
    emb.script[:] = [{"text": lambda body: revoke(k, kid) or ""}, {}]
    documents(k)
    api.drain(k)
    assert len(emb.sent()) == 1 and vectors(k) == 1  # the batch in flight was paid for: it is kept
    assert last_embed(k)["stopped"] == "key"
    s = status(k)
    assert (s["paused"], s["pending"], s["embedded"]) == ("key", 0, 1)
    assert queued(k) == 0


def test_removing_the_grant_pauses_and_a_new_one_resumes(k, emb):
    kid = own_embedding_key(k, emb)
    r = k.client.delete(f"/v1/model-keys/{kid}/grants/{k.pid}", headers=k.h())
    assert r.status_code == 204
    documents(k)
    api.drain(k)
    assert emb.sent() == [] and status(k)["paused"] == "key"  # the chat model's grant remains
    own_embedding_key(k, emb, key=NEW)
    api.drain(k)
    assert {key for key, _ in emb.sent()} == {NEW} and vectors(k) == 3


def test_removing_the_last_grant_resumes_indexing_on_the_deployments_key(emb, env):
    from tests.test_model_broker_integration import grant, store

    kid = store(env, emb.chat)
    grant(env, kid, "m0")
    documents(env, 1)
    api.drain(env)
    assert emb.sent() == [] and status(env)["paused"] == "key"
    assert env.client.delete(f"/v1/model-keys/{kid}/grants/{env.pid}", headers=env.h()).status_code == 204
    assert queued(env) == 1
    api.drain(env)
    assert {key for key, _ in emb.sent()} == {FakeEmbeddings.KEY} and vectors(env) == 1


# ---------------------------------------------------------------- AC 5: a rejected key


def test_a_rejected_key_pauses_indexing_and_a_rotation_resumes_it(k, emb):
    kid = own_embedding_key(k, emb)
    emb.script[:] = [{"status": 401}]
    documents(k)
    api.drain(k)
    assert {key for key, _ in emb.sent()} == {KEY} and vectors(k) == 0  # never the deployment's
    assert last_embed(k)["stopped"] == "key"
    assert key_row(k, kid)["last_rejected_at"]
    emb.script[:] = [{}]
    emb.models = {}  # the key check when it is stored
    rotate(k, kid, key=NEW)
    assert queued(k) == 1
    api.drain(k)
    assert vectors(k) == 3 and made_with(k) == [f"{kid}/2"]
    assert emb.sent()[-1][0] == NEW


def test_the_secret_store_being_down_is_an_outage_the_worker_retries(k, emb, monkeypatch):
    own_embedding_key(k, emb)

    def down(self, row):
        raise ModelSecretUnavailable("down", 30)

    monkeypatch.setattr(Broker, "_open", down)
    documents(k, 1)
    api.drain(k)
    assert emb.sent() == [] and vectors(k) == 0
    job = k.q(
        "SELECT json_build_object('status', status, 'code', last_error->>'code') FROM sync_jobs "
        "WHERE tenant_id=:t AND source_kind='embed' ORDER BY created_at DESC LIMIT 1"
    )
    assert job["status"] in ("QUEUED", "RETRYING"), job
    assert job["code"] == "EMBEDDING_UNAVAILABLE", job
    assert status(k)["paused"] is None  # an outage, not a missing key: the work is still pending


# ---------------------------------------------------------------- AC 6: vectors stay shared


def test_a_vector_made_for_one_project_serves_another_without_sending_text(emb, env):
    documents(env)  # no grants: the deployment's key
    api.drain(env)
    assert {key for key, _ in emb.sent()} == {FakeEmbeddings.KEY} and vectors(env) == 3
    ws = env.client.get("/v1/workspaces", headers=env.h()).json()["items"][0]
    other = env.client.post(
        f"/v1/workspaces/{ws['id']}/projects", json={"key": "KEYED", "name": "Keyed"}, headers=env.h()
    ).json()["id"]
    env.pid = other
    own_embedding_key(env, emb)
    emb.requests.clear()
    documents(env, prefix="copy")  # the same text
    api.drain(env)
    assert emb.sent() == [] and vectors(env) == 3
    s = status(env)
    assert (s["embedded"], s["pending"], s["embedding_key"]) == (3, 0, "customer")
    assert made_with(env) == ["-/-"]


def test_a_project_without_grants_is_indexed_on_the_deployments_key_as_before(emb, env):
    documents(env, 1)
    api.drain(env)
    assert {key for key, _ in emb.sent()} == {FakeEmbeddings.KEY} and made_with(env) == ["-/-"]
    assert (status(env)["embedding_key"], embedder(env)["key"]) == ("deployment", "deployment")


def test_an_on_site_embedder_indexes_a_project_with_keys(k, emb, monkeypatch):
    settings(monkeypatch, embedding_location="local", embedding_local_allowed_hosts=emb.origin)
    documents(k, 1)
    api.drain(k)
    assert {key for key, _ in emb.sent()} == {FakeEmbeddings.KEY} and vectors(k) == 1
    assert (embedder(k)["location"], embedder(k)["key"]) == ("local", "deployment")


# ---------------------------------------------------------------- QA findings (INPROOM-269, 270)


def test_single_input_retries_decide_the_key_again(k, emb):
    """INPROOM-269: the provider rejects a batch; while it answers, the key is rotated, then revoked."""
    kid = own_embedding_key(k, emb)
    emb.models = {}
    emb.script[:] = [{"status": 400, "text": lambda body: rotate(k, kid, key=NEW) or ""}, {}]
    documents(k)
    api.drain(k)
    keys = [key for key, _ in emb.sent()]
    assert keys == [KEY, NEW, NEW, NEW]  # the retries use the key of their own moment
    assert made_with(k) == [f"{kid}/2"] and vectors(k) == 3

    emb.requests.clear()
    emb.script[:] = [{"status": 400, "text": lambda body: revoke(k, kid) or ""}, {}]
    for i in range(3):
        api.upload(k, f"late{i}.md", f"# Late {i}\n\nA different egret, number {i}.".encode())
    api.drain(k)
    assert len(emb.sent()) == 1 and vectors(k) == 3  # nothing after the revocation
    assert last_embed(k)["stopped"] == "key"


@pytest.mark.parametrize("failure", ["rejected", "unreadable"])
def test_a_key_that_stopped_indexing_shows_as_paused_until_it_is_replaced(k, emb, monkeypatch, failure):
    """INPROOM-270: the status and the model list say why indexing stopped; a rotation clears it."""
    from app.models.contract import ModelSecretUnreadable

    kid, real = own_embedding_key(k, emb), Broker._open
    if failure == "rejected":
        emb.script[:] = [{"status": 401}]
    else:

        def unreadable(self, row):
            raise ModelSecretUnreadable("The project's model key cannot be decrypted. Store it again")

        monkeypatch.setattr(Broker, "_open", unreadable)
    documents(k, 2)
    api.drain(k)
    s = status(k)
    assert (s["embedding_key"], s["paused"], s["pending"], s["embedded"]) == ("customer", "key", 0, 0)
    assert ("rejected" if failure == "rejected" else "decrypted") in s["paused_reason"]
    assert (embedder(k)["key"], embedder(k)["reason"]) == ("customer", "key")

    monkeypatch.setattr(Broker, "_open", real)
    emb.script[:] = [{}]
    emb.models = {}
    rotate(k, kid, key=NEW)
    s = status(k)
    assert (s["paused"], s["pending"]) == (None, 2)  # queued again: no longer paused
    api.drain(k)
    assert (status(k)["paused"], status(k)["embedded"], embedder(k)["reason"]) == (None, 2, None)
