"""INPROOM-238: `local_only` covers the embedder - indexing (T1), queries and status (T2)."""

import pytest
from sqlalchemy import text

from app.config import get_settings
from app.content import embed as embed_job
from app.content import embeddings
from app.content.embeddings import EmbeddingRejected, LocalEmbedder, embedder_allowed
from app.db import get_engine, tenant_session
from tests import test_confluence_sources_integration as conf
from tests.test_document_api_integration import drain
from tests.test_documents_integration import upload
from tests.test_model_api_integration import policy

REAL = embeddings.get_embedder
pytestmark = pytest.mark.integration
env = conf.env
REMOTE = {
    "embedding_provider": "openai-compatible",
    "embedding_base_url": "http://embed.local:1/v1",
    "embedding_allowed_hosts": "http://embed.local:1",
}


@pytest.fixture
def configure(monkeypatch):
    def use(**values):
        for k, v in values.items():
            monkeypatch.setenv(f"INPROOM_{k.upper()}", v)
        get_settings.cache_clear()
        REAL.cache_clear()

    yield use
    monkeypatch.undo()
    get_settings.cache_clear()
    REAL.cache_clear()


class Recorder(LocalEmbedder):
    """Stands in for the remote embedder: remembers every text it is sent."""

    def __init__(self, on_call=None):
        super().__init__(batch_size=1)
        self.sent, self.on_call = [], on_call

    def embed(self, texts, purpose="document"):
        self.sent += texts
        if self.on_call:
            self.on_call(len(self.sent))
        return super().embed(texts, purpose)


@pytest.fixture
def remote(env, configure, monkeypatch):
    configure(**REMOTE)
    recorder = Recorder()
    monkeypatch.setattr(embed_job, "get_embedder", lambda: recorder)
    monkeypatch.setattr(embeddings, "get_embedder", lambda: recorder)
    return recorder


def documents(e, n=3):
    for i in range(n):
        upload(e, f"d{i}.md", f"# Part {i}\n\nThe quicksilver queue number {i} is named heron.".encode())


def queued(e):
    return e.q(
        "SELECT count(*) FROM sync_jobs WHERE tenant_id=:t AND source_kind='embed' AND status='QUEUED'"
    )


def vectors(e):
    return e.q("SELECT count(*) FROM chunk_embeddings WHERE tenant_id=:t")


def test_the_rule(configure):
    for provider, location, expected in (
        ("local", "cloud", {"local_only": True, "cloud_allowed": True, "tenant_default": True, "new": True}),
        ("openai-compatible", "cloud", {"local_only": False, "cloud_allowed": True, "new": False}),
        ("openai-compatible", "local", {"local_only": True, "tenant_default": True, "new": False}),
        ("openai-compatible", "LOCAL", {"local_only": False}),  # only the exact word counts
    ):
        configure(**REMOTE | {"embedding_provider": provider, "embedding_location": location})
        assert {p: embedder_allowed(p) for p in expected} == expected, (provider, location)
    # a `local` embedder must be on its own list: the cloud list does not help it, and the other way round
    configure(embedding_provider="openai-compatible", embedding_location="local")
    with pytest.raises(ValueError):
        embeddings.get_embedder()
    configure(embedding_local_allowed_hosts="http://embed.local:1", embedding_allowed_hosts="")
    assert embeddings.get_embedder()
    configure(embedding_location="cloud")
    with pytest.raises(ValueError):
        embeddings.get_embedder()


def test_a_local_only_project_is_not_indexed_by_a_cloud_embedder_until_it_allows_one(env, remote):
    policy(env, "local_only")
    documents(env)
    drain(env)
    assert remote.sent == [] and vectors(env) == 0 and queued(env) == 0
    skipped = env.q(
        "SELECT count(*) FROM sync_jobs WHERE tenant_id=:t AND source_kind='embed' " "AND status='SKIPPED'"
    )
    assert skipped >= 1
    policy(env, "cloud_allowed")
    assert queued(env) == 1  # without anyone asking
    drain(env)
    assert len(remote.sent) == 3 and vectors(env) == 3
    policy(env, "tenant_default")
    assert queued(env) == 0  # nothing was kept back, so nothing to do
    policy(env, "local_only")
    assert queued(env) == 0 and vectors(env) == 3  # what exists is kept


def test_an_on_site_embedder_indexes_a_local_only_project(env, remote, configure):
    configure(embedding_location="local", embedding_local_allowed_hosts="http://embed.local:1")
    policy(env, "local_only")
    documents(env)
    drain(env)
    assert len(remote.sent) == 3 and vectors(env) == 3


def test_another_project_of_the_tenant_is_unchanged(env, remote):
    ws = env.client.get("/v1/workspaces", headers=env.h()).json()["items"][0]
    other = env.client.post(
        f"/v1/workspaces/{ws['id']}/projects", json={"key": "OPEN", "name": "Open"}, headers=env.h()
    ).json()["id"]
    policy(env, "local_only")
    documents(env, 1)
    mine, env.pid = env.pid, other
    upload(env, "open.md", b"# Open\n\nEveryone may embed this.")
    env.pid = mine
    drain(env)
    assert len(remote.sent) == 1 and "Everyone" in remote.sent[0]


@pytest.mark.parametrize("split", [False, True])
def test_a_change_during_the_job_stops_the_next_call(env, remote, split):
    """Also while a rejected batch is sent again one input at a time."""
    documents(env)
    drain_derive(env)

    def change(n):
        if n == (3 if split else 1):
            policy(env, "local_only")
        if split:
            raise EmbeddingRejected("no")

    remote.on_call = change
    remote.batch_size = 3 if split else 1
    result = embed_job.run(env.tenant, env.pid, remote)
    assert result["stopped"] == "policy" and result["more"] is False
    assert len(remote.sent) == (3 if split else 1)


def drain_derive(e):
    """Chunk the documents without embedding them."""
    with get_engine().begin() as conn:
        conn.execute(
            text("DELETE FROM sync_jobs WHERE tenant_id=:t AND source_kind='embed'"), {"t": e.tenant}
        )
    real, embed_job.allowed = embed_job.allowed, lambda *a: False
    try:
        drain(e)
    finally:
        embed_job.allowed = real
    with tenant_session(e.tenant) as conn:
        assert conn.execute(text("SELECT count(*) FROM knowledge_chunks")).scalar() == 3
