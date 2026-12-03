"""INPROOM-266 (story INPROOM-249 AC 1, 2, 3, 5, 7): which key embeds a project's queries.

A fake OpenAI-compatible embeddings server on a real socket receives every request, with its credential."""

import uuid

import pytest

from app.config import get_settings
from app.content import embeddings
from app.models.registry import get_models
from app.modules.embedding_keys import decide
from tests import test_confluence_sources_integration as conf
from tests import test_model_api_integration as api
from tests.fakes.models import FakeEmbeddings, FakeOpenAI
from tests.test_model_broker_integration import KEY, grant, key_row, revoke, store

pytestmark = pytest.mark.integration
env = conf.env
MODEL = "embed-v1"
QUERY = "quicksilver heron"


def settings(monkeypatch, **values):
    for k, v in values.items():
        monkeypatch.setenv(f"INPROOM_{k.upper()}", v)
    get_settings.cache_clear()
    get_models.cache_clear()
    embeddings.get_embedder.cache_clear()


@pytest.fixture
def emb(monkeypatch):
    """The deployment's cloud embedder is the fake; the chat model is another fake. Configured before the
    project's first document is indexed."""
    server, chat = FakeEmbeddings(), FakeOpenAI()
    api.configure(monkeypatch, chat)
    hosts = f"{server.origin},{chat.origin}"
    settings(
        monkeypatch,
        embedding_provider="openai-compatible",
        embedding_model=MODEL,
        embedding_base_url=f"{server.origin}/v1",
        embedding_api_key=FakeEmbeddings.KEY,
        embedding_allowed_hosts=server.origin,
        embedding_location="cloud",
        model_allowed_hosts=hosts,
        model_local_allowed_hosts=hosts,
    )
    server.chat = chat
    yield server
    server.close()
    chat.close()
    monkeypatch.undo()
    get_settings.cache_clear()
    get_models.cache_clear()
    embeddings.get_embedder.cache_clear()


@pytest.fixture
def e(emb, env):
    api.upload(env, "adr-1.md", b"# ADR-1 Queues\n\nWe use the quicksilver queue named heron.")
    api.drain(env)
    emb.requests.clear()
    return env


def post(e, what, **body):
    return e.client.post(f"/v1/projects/{e.pid}/knowledge/{what}", json=body, headers=e.h())


def keyed(e, emb):
    """The project holds a key for its chat model only."""
    grant(e, store(e, emb.chat), "m0")


def own_embedding_key(e, emb, key=KEY):
    kid = store(e, emb, key=key)
    grant(e, kid, MODEL)
    return kid


def denials(e, action):
    return e.q(
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action=:a AND outcome='DENIED'", a=action
    )


# ---------------------------------------------------------------- the rule


def row(status="ACTIVE", origin="https://embed.example", adapter="openai-compatible"):
    return {"id": uuid.uuid4(), "version": 1, "status": status, "origin": origin, "adapter": adapter}


@pytest.mark.parametrize(
    ("provider", "location", "api_key", "grants", "use"),
    [
        ("local", "cloud", "", {"m0": row()}, "none"),  # built in: nothing leaves the process
        ("openai-compatible", "cloud", "k", {}, "deployment"),
        ("openai-compatible", "cloud", "", {}, "none"),
        ("openai-compatible", "cloud", "k", {"m0": row()}, "unavailable"),  # never the deployment's key
        ("openai-compatible", "local", "k", {"m0": row()}, "deployment"),  # on-site: the operator's server
        ("openai-compatible", "local", "", {"m0": row()}, "none"),
        ("openai-compatible", "cloud", "k", {MODEL: row()}, "customer"),
        ("openai-compatible", "local", "k", {MODEL: row()}, "customer"),  # a grant is honoured on-site too
        ("openai-compatible", "cloud", "k", {MODEL: row("REVOKED")}, "unavailable"),
        ("openai-compatible", "local", "k", {MODEL: row("REVOKED")}, "unavailable"),  # no fallback on-site
        ("openai-compatible", "cloud", "k", {MODEL: row(origin="https://other.example")}, "unavailable"),
        ("openai-compatible", "cloud", "k", {MODEL: row(adapter="anthropic")}, "unavailable"),
        ("openai-compatible", "cloud", "", {MODEL: row()}, "customer"),
    ],
)
def test_the_rule(monkeypatch, provider, location, api_key, grants, use):
    settings(
        monkeypatch,
        embedding_provider=provider,
        embedding_model=MODEL,
        embedding_base_url="https://embed.example/v1",
        embedding_location=location,
        embedding_api_key=api_key,
    )
    choice = decide(grants)
    assert choice.use == use
    assert (choice.key is not None) == (use == "customer")
    assert (choice.reason is not None) == (use == "unavailable")


# ---------------------------------------------------------------- AC 1: never the deployment's key


def test_a_project_with_keys_sends_no_query_to_the_deployments_cloud_embedder(e, emb):
    keyed(e, emb)
    r = post(e, "retrieve", query=QUERY)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["degraded"], body["degraded_reason"]) == (["semantic"], "key")
    assert body["items"], "keyword candidates still answer"
    for what, extra in (("search", {}), ("retrieve", {"mode": "semantic"})):
        r = post(e, what, query=QUERY, **extra)
        assert (r.status_code, r.json()["code"]) == (503, "MODEL_KEY_UNAVAILABLE"), what
        assert "Retry-After" not in r.headers  # nothing to wait for: a key has to be granted
    r = post(e, "reindex", scope="embeddings", reason="again")
    assert (r.status_code, r.json()["code"]) == (503, "MODEL_KEY_UNAVAILABLE")
    assert emb.sent() == []
    assert denials(e, "knowledge.search") == 1
    assert denials(e, "knowledge.retrieve") == 1
    assert denials(e, "knowledge.reindex") == 1


def test_an_answer_falls_back_to_keywords_and_still_answers(e, emb):
    keyed(e, emb)
    emb.chat.script[:] = [api.answer(1)]
    body = api.ask(e).json()
    assert body["status"] == "answered" and body["degraded"] == ["semantic"], body
    assert emb.sent() == []


# ---------------------------------------------------------------- AC 2: the project's own key


def test_a_key_for_the_embedding_model_embeds_the_projects_queries(e, emb):
    keyed(e, emb)
    kid = own_embedding_key(e, emb)
    emb.requests.clear()
    body = post(e, "retrieve", query=QUERY).json()
    assert (body["degraded"], body["degraded_reason"]) == ([], None)
    assert post(e, "search", query=QUERY).status_code == 200
    emb.chat.script[:] = [api.answer(1)]
    assert api.ask(e).json()["degraded"] == []
    sent = emb.sent()
    assert [k for k, _ in sent] == [KEY, KEY, KEY]  # never the deployment's key
    assert all(FakeEmbeddings.KEY not in str(h) for _, h, _ in emb.requests)
    used = key_row(e, kid)
    assert used["last_used_at"] and used["last_rejected_at"] is None


def test_the_grant_must_match_the_embedders_address(e, emb):
    kid = store(e, emb.chat)  # a key for the chat model's address
    r = e.client.put(f"/v1/model-keys/{kid}/grants/{e.pid}", json={"models": [MODEL]}, headers=e.h())
    assert (r.status_code, r.json()["code"]) == (422, "MODEL_KEY_ORIGIN_MISMATCH")


def test_a_revoked_key_stops_queries_at_once(e, emb):
    kid = own_embedding_key(e, emb)
    assert post(e, "search", query=QUERY).status_code == 200
    revoke(e, kid)
    emb.requests.clear()
    body = post(e, "retrieve", query=QUERY).json()
    assert body["degraded_reason"] == "key"
    assert post(e, "search", query=QUERY).json()["code"] == "MODEL_KEY_UNAVAILABLE"
    assert emb.sent() == []


def test_a_key_revoked_while_it_is_unwrapped_is_not_used(e, emb, monkeypatch):
    from app.modules.model_broker import Broker

    kid, real = own_embedding_key(e, emb), Broker._open

    def revoke_meanwhile(self, row):
        secret = real(self, row)
        revoke(e, kid)
        return secret

    monkeypatch.setattr(Broker, "_open", revoke_meanwhile)
    emb.requests.clear()
    r = post(e, "search", query=QUERY)
    assert (r.status_code, r.json()["code"]) == (503, "MODEL_KEY_UNAVAILABLE")
    assert emb.sent() == []


# ---------------------------------------------------------------- AC 5: a rejected key


def test_a_rejected_key_is_marked_and_never_retried_on_the_deployments(e, emb):
    kid = own_embedding_key(e, emb)
    emb.requests.clear()
    emb.script[:] = [{"status": 401}]
    r = post(e, "search", query=QUERY)
    assert (r.status_code, r.json()["code"]) == (503, "MODEL_CREDENTIAL_INVALID")
    assert "canary" not in r.text
    body = post(e, "retrieve", query=QUERY).json()
    assert body["degraded_reason"] == "key"
    assert {k for k, _ in emb.sent()} == {KEY}
    assert key_row(e, kid)["last_rejected_at"]


# ---------------------------------------------------------------- AC 3, 7: unchanged elsewhere


def test_a_project_without_grants_uses_the_deployments_key(e, emb):
    kid = store(e, emb)  # stored, not granted
    assert post(e, "search", query=QUERY).status_code == 200
    assert emb.sent() == [(FakeEmbeddings.KEY, [QUERY])]
    assert key_row(e, kid)["last_used_at"] is None


def test_an_on_site_embedder_serves_a_project_with_keys(e, emb, monkeypatch):
    settings(monkeypatch, embedding_location="local", embedding_local_allowed_hosts=emb.origin)
    keyed(e, emb)
    body = post(e, "retrieve", query=QUERY).json()
    assert body["degraded"] == []
    assert emb.sent() == [(FakeEmbeddings.KEY, [QUERY])]


# ---------------------------------------------------------------- QA findings (INPROOM-271, 272)


def test_a_model_named_like_the_embedder_at_another_address_is_refused(e, emb, monkeypatch):
    """INPROOM-271: one grant name cannot mean two providers. The same name at the same address is allowed."""
    settings(monkeypatch, embedding_model="m0")  # m0 is the chat model, at another address
    r = e.client.get(f"/v1/projects/{e.pid}/models", headers=e.h())
    assert (r.status_code, r.json()["code"]) == (503, "MODEL_NOT_CONFIGURED")
    assert "INPROOM_EMBEDDING_MODEL" in r.json()["detail"]
    kid = store(e, emb)
    r = e.client.put(f"/v1/model-keys/{kid}/grants/{e.pid}", json={"models": ["m0"]}, headers=e.h())
    assert (r.status_code, r.json()["code"]) == (503, "MODEL_NOT_CONFIGURED")
    assert "INPROOM_EMBEDDING_MODEL" in r.json()["detail"]

    api.configure(monkeypatch, emb)  # now m0 is served by the embedder's own address
    settings(monkeypatch, model_allowed_hosts=f"{emb.origin},{emb.chat.origin}")
    assert e.client.get(f"/v1/projects/{e.pid}/models", headers=e.h()).status_code == 200
    r = e.client.put(f"/v1/model-keys/{kid}/grants/{e.pid}", json={"models": ["m0"]}, headers=e.h())
    assert r.status_code == 200, r.text


@pytest.mark.parametrize(("grants", "reason"), [("chat", "key"), ("embedding", None)])
def test_an_answer_says_why_semantic_retrieval_was_skipped(e, emb, grants, reason):
    """INPROOM-272: the task response carries degraded_reason, as retrieval does."""
    keyed(e, emb)
    if grants == "embedding":
        own_embedding_key(e, emb)
    emb.chat.script[:] = [api.answer(1)]
    body = api.ask(e).json()
    assert body["status"] == "answered", body
    assert (body["degraded"], body["degraded_reason"]) == ((["semantic"], "key") if reason else ([], None))
