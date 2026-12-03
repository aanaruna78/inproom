"""INPROOM-241 (story INPROOM-38 AC 2, 3, 5): which key a model call uses, and what it can never use."""

import json
import logging
import threading
import uuid

import pytest
from sqlalchemy import text

from app.config import get_settings
from app.connectors import kms
from app.content import embeddings
from app.db import get_engine, tenant_session
from app.models.contract import Message, ModelTimeout, Request
from app.models.registry import get_models
from app.modules import model_broker
from app.modules import models as models_module
from tests import test_confluence_sources_integration as conf
from tests import test_kms
from tests import test_model_api_integration as api
from tests.fakes.models import FakeOpenAI
from tests.test_documents_integration import drain, upload

pytestmark = pytest.mark.integration
env, e = conf.env, api.e
fake, pair = api.fake, api.pair
configure, vault_server = test_kms.configure, test_kms.vault_server
ask, answer, rows, both = api.ask, api.answer, api.rows, api.both
KEY, NEW = "sk-canary-customer-AAAA", "sk-canary-customer-BBBB"
DEPLOYMENT = FakeOpenAI.KEY


def keys_sent(server):
    """Every credential the server received, wherever it was in the headers."""
    out = []
    for path, headers, _ in server.requests:
        if path.endswith("/models"):
            continue  # the check when a key is stored
        h = {k.lower(): v for k, v in headers.items()}
        out.append(h.get("x-api-key") or h.get("authorization", "").removeprefix("Bearer "))
    return out


def store(e, server, key=KEY, name=None):
    server.models = {}
    body = {
        "name": name or uuid.uuid4().hex[:8],
        "adapter": server.ADAPTER,
        "base_url": server.origin + "/v1",
        "key": key,
    }
    h = e.h() | {"Idempotency-Key": uuid.uuid4().hex}
    r = e.client.post("/v1/model-keys", json=body, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def grant(e, kid, *models, **kw):
    r = e.client.put(
        f"/v1/model-keys/{kid}/grants/{e.pid}", json={"models": list(models)} | kw, headers=e.h()
    )
    assert r.status_code == 200, r.text


def revoke(e, kid):
    assert e.client.post(f"/v1/model-keys/{kid}/revoke", headers=e.h()).status_code == 200


def rotate(e, kid, key=NEW, version=1):
    h = e.h() | {"If-Match": f'"{version}"'}
    r = e.client.put(f"/v1/model-keys/{kid}/secret", json={"key": key}, headers=h)
    assert r.status_code == 200, r.text


def key_row(e, kid):
    with get_engine().connect() as conn:
        return conn.execute(text("SELECT * FROM model_keys WHERE id=:k"), {"k": kid}).mappings().one()


def key_of(e):
    models = e.client.get(f"/v1/projects/{e.pid}/models", headers=e.h()).json()["models"]
    return {m["name"]: m["key"] for m in models}


def denials(e):
    return e.q(
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='model.task.run' "
        "AND outcome='DENIED'"
    )


@pytest.fixture
def granted(e, fake):
    e.kid = store(e, fake)
    grant(e, e.kid, "m0")
    fake.script[:] = [answer(1)]
    return e


# ---------------------------------------------------------------- AC 2: the customer key is used


@both
def test_a_granted_project_uses_its_key_in_the_auth_header_only(granted, fake, owner_engine, caplog):
    caplog.set_level(logging.DEBUG)
    r = ask(granted)
    assert r.status_code == 200, r.text
    assert keys_sent(fake) == [KEY]
    _, headers, body = fake.requests[-1]
    assert KEY not in json.dumps(body) and [KEY in v for v in headers.values()].count(True) == 1
    [row] = rows(granted, owner_engine)
    assert (str(row["key_id"]), row["key_version"], row["outcome"]) == (granted.kid, 1, "SUCCEEDED")
    [listed] = granted.client.get(f"/v1/projects/{granted.pid}/models/calls", headers=granted.h()).json()[
        "items"
    ]
    assert (listed["key_id"], listed["key_version"]) == (granted.kid, 1)
    assert "canary-customer" not in r.text + caplog.text + str(row)
    used = key_row(granted, granted.kid)
    assert used["last_used_at"] and used["last_rejected_at"] is None


def test_a_project_without_grants_uses_the_deployments_key(e, fake, owner_engine):
    kid = store(e, fake)  # stored, not granted to this project
    fake.script[:] = [answer(1)]
    assert ask(e).status_code == 200
    assert keys_sent(fake) == [DEPLOYMENT]
    [row] = rows(e, owner_engine)
    assert row["key_id"] is None and row["key_version"] is None
    assert key_row(e, kid)["last_used_at"] is None


def test_another_projects_grant_changes_nothing(granted, fake):
    ws = granted.client.post("/v1/workspaces", json={"slug": "o", "name": "Other"}, headers=granted.h())
    ws = (
        ws.json()
        if ws.status_code == 201
        else granted.client.get("/v1/workspaces", headers=granted.h()).json()["items"][0]
    )
    other = granted.client.post(
        f"/v1/workspaces/{ws['id']}/projects", json={"key": "OTHER", "name": "Other"}, headers=granted.h()
    ).json()["id"]
    mine, granted.pid = granted.pid, other
    assert key_of(granted) == {"m0": "deployment"}
    granted.pid = mine
    assert key_of(granted) == {"m0": "customer"}


def test_a_rotation_takes_effect_at_the_next_attempt(granted, fake, owner_engine):
    def rotate_then_bad(body):
        rotate(granted, granted.kid)
        return "not json"

    fake.script[:] = [{"text": rotate_then_bad}, answer(1)]
    assert ask(granted).status_code == 200
    assert keys_sent(fake) == [KEY, NEW]
    assert [r["key_version"] for r in rows(granted, owner_engine)] == [1, 2]


def test_the_key_is_redacted_from_the_question_and_the_evidence(e, fake):
    odd = 'zq"canary\\customer-AAAA'  # escaped inside JSON, and no known secret shape
    upload(e, "leak.md", f"# Queues\n\nThe quicksilver leak says {odd} here.".encode())
    drain(e)
    grant(e, store(e, fake, odd), "m0")
    fake.script[:] = [answer(1)]
    r = ask(e, f"Which quicksilver queue? {odd}")
    assert r.status_code == 200, r.text
    sent = json.dumps(fake.requests[-1][2])
    assert "customer-AAAA" not in sent and "[REDACTED:MODEL_KEY]" in sent
    once = r.json()["redactions"]["MODEL_KEY"]
    fake.script[:] = [{"text": "not json"}, answer(1)]
    again = ask(e, f"Which quicksilver queue? {odd}").json()
    assert len(again["attempts"]) == 2 and again["redactions"]["MODEL_KEY"] == once >= 2


def test_the_deployments_key_is_redacted_too(e, fake, monkeypatch):
    monkeypatch.setenv("INPROOM_MODEL_KEY_MAIN", "zqcanarydeployment")
    get_models.cache_clear()
    fake.script[:] = [answer(1)]
    assert ask(e, "Which quicksilver queue? zqcanarydeployment").status_code == 200
    assert "zqcanarydeployment" not in json.dumps(fake.requests[-1][2])


# ---------------------------------------------------------------- AC 3: never the deployment's key


def test_a_revoked_key_fails_the_call_and_nothing_is_sent(granted, fake):
    revoke(granted, granted.kid)
    r = ask(granted)
    assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (503, "MODEL_KEY_UNAVAILABLE", False)
    assert keys_sent(fake) == [] and denials(granted) == 1
    assert key_of(granted) == {"m0": "unavailable"}


def test_a_revoked_key_fails_before_the_question_is_embedded(granted, fake, monkeypatch):
    revoke(granted, granted.kid)
    monkeypatch.setattr("app.modules.models.retrieve", lambda *a: pytest.fail("retrieved"))
    assert ask(granted).json()["code"] == "MODEL_KEY_UNAVAILABLE"


@both
def test_a_rejected_key_fails_the_call_and_is_marked(granted, fake):
    fake.script[:] = [{"status": 401}]
    r = ask(granted)
    assert r.json()["code"] == "MODEL_CREDENTIAL_INVALID" and "project's key" in r.json()["detail"]
    assert keys_sent(fake) == [KEY]
    assert key_row(granted, granted.kid)["last_rejected_at"]
    rotate(granted, granted.kid)
    assert key_row(granted, granted.kid)["last_rejected_at"] is None


def test_an_ungranted_model_is_never_a_fallback(e, pair, owner_engine):
    first, second = pair  # both hold a deployment key
    grant(e, store(e, first), "m0")
    first.script[:] = [{"status": 503}]
    second.script[:] = [answer(1)]
    r = ask(e)
    assert r.json()["code"] == "MODEL_OVERLOADED"
    assert keys_sent(first) == [KEY] and keys_sent(second) == []
    assert key_of(e) == {"m0": "customer", "m1": "unavailable"}


def test_fallback_goes_to_another_granted_model_with_its_own_key(e, pair, owner_engine):
    first, second = pair
    a, b = store(e, first), store(e, second, NEW)
    grant(e, a, "m0")
    grant(e, b, "m1")
    first.script[:] = [{"status": 503}]
    second.script[:] = [answer(1)]
    assert ask(e).status_code == 200
    assert (keys_sent(first), keys_sent(second)) == ([KEY], [NEW])
    assert [str(r["key_id"]) for r in rows(e, owner_engine)] == [a, b]


def test_a_revoked_fallback_is_not_replaced_by_anything(e, pair):
    first, second = pair
    a, b = store(e, first), store(e, second, NEW)
    grant(e, a, "m0")
    grant(e, b, "m1")
    revoke(e, b)
    first.script[:] = [{"status": 503}]
    second.script[:] = [answer(1)]
    assert ask(e).json()["code"] == "MODEL_KEY_UNAVAILABLE"
    assert (keys_sent(first), keys_sent(second)) == ([KEY], [])


def keyless(monkeypatch, index):
    entries = json.loads(get_settings().models)
    entries[index]["api_key_env"] = None
    monkeypatch.setenv("INPROOM_MODELS", json.dumps(entries))
    get_settings.cache_clear()
    get_models.cache_clear()


@pytest.mark.parametrize(("index", "expected"), [(0, "unavailable"), (1, "none")])
def test_only_a_local_model_without_a_key_may_run_beside_a_grant(e, pair, monkeypatch, index, expected):
    """m0 is cloud, m1 local. The one that is not granted needs no key."""
    keyless(monkeypatch, index)
    granted_one, other = pair[1 - index], pair[index]
    grant(e, store(e, granted_one), f"m{1 - index}")
    assert key_of(e)[f"m{index}"] == expected
    granted_one.script[:] = [{"status": 503}]
    other.script[:] = [answer(1)]
    r = ask(e)
    assert (r.status_code == 200) == (expected == "none")
    assert keys_sent(other) == ([""] if expected == "none" else [])


def test_a_local_model_without_a_key_does_not_hide_a_revoked_key(e, pair, monkeypatch):
    keyless(monkeypatch, 1)
    kid = store(e, pair[0])
    grant(e, kid, "m0")
    revoke(e, kid)
    pair[1].script[:] = [answer(1)]
    assert ask(e).json()["code"] == "MODEL_KEY_UNAVAILABLE"
    assert keys_sent(pair[0]) == keys_sent(pair[1]) == []


def test_policy_still_applies_to_granted_models(e, pair):
    grant(e, store(e, pair[0]), "m0")  # cloud
    api.policy(e, "local_only")
    assert ask(e).json()["code"] == "MODEL_KEY_UNAVAILABLE"
    assert keys_sent(pair[0]) == keys_sent(pair[1]) == []


def test_a_grant_given_during_a_run_stops_the_deployments_key(e, fake):
    kid = store(e, fake)

    def grant_then_bad(body):
        grant(e, kid, "m0")
        return "not json"

    fake.script[:] = [{"text": grant_then_bad}, answer(1)]
    assert ask(e).status_code == 200
    assert keys_sent(fake) == [DEPLOYMENT, KEY]


def test_losing_the_last_grant_during_a_run_does_not_bring_in_the_deployments_key(granted, fake):
    def ungrant_then_bad(body):
        url = f"/v1/model-keys/{granted.kid}/grants/{granted.pid}"
        assert granted.client.delete(url, headers=granted.h()).status_code == 204
        return "not json"

    fake.script[:] = [{"text": ungrant_then_bad}, answer(1)]
    assert ask(granted).json()["code"] == "MODEL_KEY_UNAVAILABLE"
    assert keys_sent(fake) == [KEY]


def test_a_key_is_not_sent_after_its_model_moved_to_another_address(granted, fake, monkeypatch):
    moved = fake.origin.replace("127.0.0.1", "localhost")
    entries = json.loads(get_settings().models)
    entries[0]["base_url"] = moved + "/v1"
    monkeypatch.setenv("INPROOM_MODELS", json.dumps(entries))
    monkeypatch.setenv("INPROOM_MODEL_ALLOWED_HOSTS", moved)
    get_settings.cache_clear()
    get_models.cache_clear()
    assert key_of(granted) == {"m0": "unavailable"}
    assert ask(granted).json()["code"] == "MODEL_KEY_UNAVAILABLE" and keys_sent(fake) == []


@pytest.mark.parametrize("provider", ["openai-compatible", "local"])
def test_the_question_of_a_granted_project_goes_to_no_remote_embedder(granted, fake, monkeypatch, provider):
    # Since INPROOM-266 retrieval applies the key rule itself (tests/test_embedding_keys_integration.py): no
    # key for the embedding model, so the cloud embedder is never asked and the answer uses keywords.
    asked = []
    real = models_module.retrieve

    def spy(request, principal, project_id, payload):
        asked.append(payload.mode)
        return real(request, principal, project_id, payload)

    monkeypatch.setattr("app.modules.models.retrieve", spy)
    monkeypatch.setenv("INPROOM_EMBEDDING_PROVIDER", provider)
    get_settings.cache_clear()
    embeddings.get_embedder.cache_clear()
    r = ask(granted)
    embeddings.get_embedder.cache_clear()
    assert r.status_code == 200, r.text
    assert asked == ["hybrid"]
    assert ("semantic" in r.json()["degraded"]) == (provider != "local")


# ---------------------------------------------------------------- AC 5: revoke during a run


def test_a_revoke_during_a_run_stops_the_next_attempt_and_a_new_key_recovers(granted, fake, owner_engine):
    def revoke_then_bad(body):
        revoke(granted, granted.kid)
        return "not json"

    fake.script[:] = [{"text": revoke_then_bad}, answer(1)]
    r = ask(granted, key="retry-me")
    assert r.json()["code"] == "MODEL_KEY_UNAVAILABLE"
    assert keys_sent(fake) == [KEY]
    outcomes = [row["outcome"] for row in rows(granted, owner_engine)]
    assert outcomes == ["MODEL_OUTPUT_INVALID", "MODEL_KEY_UNAVAILABLE"]
    grant(granted, store(granted, fake, NEW), "m0")
    fake.script[:] = [answer(1)]
    assert ask(granted, key="retry-me").status_code == 200
    assert keys_sent(fake) == [KEY, NEW]


@pytest.mark.parametrize("change", ["revoke", "rotate", "ungrant"])
def test_a_change_while_the_key_is_being_unwrapped_is_noticed(granted, fake, monkeypatch, change):
    real = kms.unseal

    def slow(*args):
        out = real(*args)
        monkeypatch.setattr(kms, "unseal", real)
        if change == "revoke":
            revoke(granted, granted.kid)
        elif change == "rotate":
            rotate(granted, granted.kid)
        else:
            url = f"/v1/model-keys/{granted.kid}/grants/{granted.pid}"
            assert granted.client.delete(url, headers=granted.h()).status_code == 204
        return out

    monkeypatch.setattr(kms, "unseal", slow)
    assert ask(granted).json()["code"] == "MODEL_KEY_UNAVAILABLE"
    assert keys_sent(fake) == []


# ---------------------------------------------------------------- the KMS


@pytest.fixture
def vaulted(vault_server, e, pair):
    """Two granted models, so that a wrong fallback would show."""
    a, b = store(e, pair[0]), store(e, pair[1], NEW)
    grant(e, a, "m0")
    grant(e, b, "m1")
    for server in pair:
        server.script[:] = [answer(1)]
    e.kid = a
    return e


def test_a_kms_outage_is_retryable_and_never_falls_back(vaulted, pair, vault_server, owner_engine):
    vault_server.fault = {"status": 503}
    r = ask(vaulted, key="again")
    assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (503, "SECRET_STORE_UNAVAILABLE", True)
    assert r.headers["Retry-After"] and keys_sent(pair[0]) == keys_sent(pair[1]) == []
    assert [x["outcome"] for x in rows(vaulted, owner_engine)] == ["SECRET_STORE_UNAVAILABLE"]
    vault_server.fault = {}
    assert ask(vaulted, key="again").status_code == 200
    assert keys_sent(pair[0]) == [KEY]


def test_an_unreadable_key_is_reported_audited_and_never_falls_back(vaulted, pair):
    with get_engine().begin() as conn:
        conn.execute(text("UPDATE model_keys SET ciphertext='\\x00' WHERE id=:k"), {"k": vaulted.kid})
    r = ask(vaulted)
    assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (500, "SECRET_INTEGRITY", False)
    assert keys_sent(pair[0]) == keys_sent(pair[1]) == []
    found = vaulted.q(
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='secret.open' AND target_id=:k",
        k=vaulted.kid,
    )
    assert found == 1


def test_unwrapping_counts_against_the_deadline(vaulted, pair, vault_server, monkeypatch):
    broker = model_broker.Broker(lambda: _session(vaulted), vaulted.tenant, uuid.UUID(vaulted.pid), None)
    seen = []
    adapters = broker.adapters(get_models(), "cloud_allowed")
    monkeypatch.setattr(
        type(get_models()[0]), "complete", lambda self, request, timeout: seen.append(timeout) or None
    )
    vault_server.fault = {"sleep": 0.4}
    request = Request((Message("user", "x"),), 100)
    adapters[0].complete(request, 10.0)
    assert seen[0] < 9.7
    with pytest.raises(ModelTimeout):
        adapters[0].complete(request, 0.2)
    assert len(seen) == 1


def _session(e):
    return tenant_session(e.tenant)


def test_nothing_is_cached_between_runs(vaulted, pair, vault_server):
    for _ in range(2):
        vault_server.calls.clear()
        assert ask(vaulted).status_code == 200
        assert vault_server.calls == [("decrypt", "inproom")]
    for model in get_models():
        assert model._key == DEPLOYMENT  # the shared adapters never hold a customer key


def test_runs_at_the_same_time_do_not_share_keys(granted, fake):
    """Another project's run on the same model, at the same moment, uses the deployment's key."""
    with_key = threading.Barrier(2)
    ws = granted.client.get("/v1/workspaces", headers=granted.h()).json()["items"][0]
    other = granted.client.post(
        f"/v1/workspaces/{ws['id']}/projects", json={"key": "PAR", "name": "Parallel"}, headers=granted.h()
    ).json()["id"]
    request, adapters = Request((Message("user", "x"),), 100), {}
    for name, pid in (("mine", granted.pid), ("other", other)):
        broker = model_broker.Broker(lambda: _session(granted), granted.tenant, uuid.UUID(pid), None)
        [adapters[name]] = broker.adapters(get_models(), "cloud_allowed")

    def run(adapter):
        with_key.wait(10)
        adapter.complete(request, 10)

    work = [threading.Thread(target=run, args=(a,)) for a in adapters.values()]
    [t.start() for t in work]
    [t.join() for t in work]
    assert sorted(keys_sent(fake)) == sorted([KEY, DEPLOYMENT])


def test_a_rejection_of_an_old_key_does_not_mark_the_new_one(granted, fake):
    """The key is rotated while the provider is still answering about the old one."""

    def rotate_meanwhile(body):
        rotate(granted, granted.kid)
        return ""

    fake.script[:] = [{"text": rotate_meanwhile, "status": 401}]
    assert ask(granted).json()["code"] == "MODEL_CREDENTIAL_INVALID"
    row = key_row(granted, granted.kid)
    assert row["version"] == 2 and row["last_rejected_at"] is None


def test_both_forms_of_a_key_are_redacted(fake):
    odd = 'zq"canary'
    adapter = get_models()[0].with_key(odd)
    texts = (Message("user", json.dumps({"q": odd})), Message("assistant", f"you said {odd}"))
    request, found = adapter.redact(Request(texts, 10))
    assert found == 2 and not any("zq" in m.text for m in request.messages)


def test_failing_to_record_the_use_does_not_lose_the_answer(granted, fake, monkeypatch, caplog):
    monkeypatch.setattr(model_broker, "update", lambda *a: 1 / 0)
    assert ask(granted).status_code == 200
    assert "could not record the use" in caplog.text


def test_the_ledger_takes_a_key_and_its_version_together(e, owner_engine):
    with owner_engine.begin() as conn, pytest.raises(Exception, match="ck_model_calls_key"):
        conn.execute(
            text(
                "INSERT INTO model_calls (tenant_id, project_id, call_id, attempt, task, prompt_version, "
                "model_name, adapter, location, model_requested, outcome, latency_ms, input_sha256, actor, "
                "key_version) VALUES (:t, :p, gen_random_uuid(), 1, 's', '1', 'm', 'a', 'local', 'm', "
                "'SUCCEEDED', 1, 'x', 's', 1)"
            ),
            {"t": e.tenant, "p": e.pid},
        )
