"""INPROOM-240 (story INPROOM-38 AC 1, 4, 6, 7, 10): customer model keys and their project grants."""

import json
import logging
import threading
import uuid

import pytest
from sqlalchemy import text

from app.connectors import kms
from app.connectors.keyring import Secret, VaultError
from app.db import tenant_session
from app.modules import model_keys as mk
from scripts import rewrap_secrets
from tests import test_kms
from tests.auth_helpers import bearer
from tests.fakes.models import FakeAnthropic, FakeOpenAI

configure = test_kms.configure
vault_server = test_kms.vault_server
pytestmark = pytest.mark.integration
KEY, NEW = "sk-canary-first-AAAA-1234", "sk-canary-second-BBBB-1234"  # the same last four characters


def sent_key(server, headers):
    """The key, only if it came the way this provider expects it."""
    h = {k.lower(): v for k, v in headers.items()}
    if server.ADAPTER == "anthropic":
        return h.get("x-api-key") if h.get("anthropic-version") and "authorization" not in h else None
    bearer_key = h.get("authorization", "").removeprefix("Bearer ")
    return bearer_key if "x-api-key" not in h else None


both = pytest.mark.parametrize("provider", [FakeOpenAI, FakeAnthropic], indirect=True)


@pytest.fixture
def provider(request, configure):
    server = getattr(request, "param", FakeOpenAI)()
    server.models = {}
    server.accepts = lambda headers: sent_key(server, headers) in (KEY, NEW)
    other = f"http://localhost:{server.origin.rsplit(':', 1)[1]}"  # another origin for the same server
    configure(
        model_local_allowed_hosts=f"{server.origin},{other}",
        models=json.dumps(
            [
                model("main", server, server.origin),
                model("second", server, server.origin),
                model("elsewhere", server, other),
            ]
        ),
    )
    server.other = other
    yield server
    server.close()


def model(name, server, origin):
    return {
        "name": name,
        "adapter": server.ADAPTER,
        "model": "m",
        "location": "local",
        "base_url": origin + "/v1",
        "context_tokens": 32000,
        "max_output_tokens": 4000,
    }


@pytest.fixture
def env(db_client, tokens, owner_engine, provider):
    tenant = uuid.uuid4()

    class Env:
        client = db_client
        server = provider

        def h(self, user="alice", roles=("tenant_admin",), **extra):
            return bearer(tokens.mint(tenant_id=tenant, user_id=user, roles=list(roles))) | extra

        def create(self, key=KEY, name="Main", idem=None, headers=None, **kw):
            body = {
                "name": name,
                "adapter": provider.ADAPTER,
                "base_url": provider.origin + "/v1",
                "key": key,
            }
            headers = headers or self.h()
            return db_client.post(
                "/v1/model-keys",
                json=body | kw,
                headers=headers | {"Idempotency-Key": idem or uuid.uuid4().hex},
            )

        def get(self, kid):
            return db_client.get(f"/v1/model-keys/{kid}", headers=self.h())

        def rotate(self, kid, key=NEW, version=1):
            return db_client.put(
                f"/v1/model-keys/{kid}/secret",
                json={"key": key},
                headers=self.h(**{"If-Match": f'"{version}"'}),
            )

        def revoke(self, kid):
            return db_client.post(f"/v1/model-keys/{kid}/revoke", headers=self.h())

        def grant(self, kid, models=("main",), project=None, **kw):
            return db_client.put(
                f"/v1/model-keys/{kid}/grants/{project or self.pid}",
                json={"models": list(models)} | kw,
                headers=self.h(),
            )

        def ungrant(self, kid):
            return db_client.delete(f"/v1/model-keys/{kid}/grants/{self.pid}", headers=self.h())

        def sql(self, statement, **params):
            with owner_engine.begin() as conn:
                return conn.execute(text(statement), {"t": tenant} | params)

        def stored(self, kid):
            """The key as it decrypts, or None once destroyed."""
            row = self.sql("SELECT * FROM model_keys WHERE id=:k", k=kid).mappings().one()
            if row["ciphertext"] is None:
                return None
            context = mk.aad(tenant, uuid.UUID(kid), row["version"], row["origin"])
            return kms.unseal(mk._sealed(row), context).reveal()

        def audits(self, action):
            """The events' payloads. The audit row keeps their hash; the outbox event keeps the text."""
            count = self.sql("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action=:a", a=action)
            rows = self.sql(
                "SELECT payload FROM outbox_events WHERE tenant_id=:t AND type=:a ORDER BY created_at",
                a=action,
            )
            payloads = list(rows.scalars())
            assert count.scalar() == len(payloads)
            return payloads

        def grants(self):
            rows = self.sql(
                "SELECT model_name, key_id::text FROM model_key_grants WHERE project_id=:p", p=self.pid
            )
            return dict(tuple(r) for r in rows)

    e = Env()
    e.tenant = tenant
    ws = db_client.post("/v1/workspaces", json={"slug": "mk", "name": "MK"}, headers=e.h()).json()
    e.pid = db_client.post(
        f"/v1/workspaces/{ws['id']}/projects", json={"key": "MKP", "name": "Model keys"}, headers=e.h()
    ).json()["id"]
    return e


# ---------------------------------------------------------------- create


@both
def test_create_verifies_then_stores_and_shows_no_part_of_the_key(env):
    r = env.create()
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["status"], body["version"], body["verified"]) == ("ACTIVE", 1, True)
    assert body["origin"] == env.server.origin and len(body["key_hash"]) == 12
    path, headers, _ = env.server.requests[0]
    assert path == "/v1/models" and sent_key(env.server, headers) == KEY
    assert env.stored(body["id"]) == KEY
    listed = env.client.get("/v1/model-keys", headers=env.h())
    assert [k["id"] for k in listed.json()] == [body["id"]]
    for response in (r, listed, env.get(body["id"])):
        assert "canary" not in response.text and "AAAA" not in response.text
    assert not {"key", "ciphertext", "wrapped_key", "nonce"} & set(body)


@pytest.mark.parametrize(
    ("reply", "status", "code"),
    [
        ({"status": 401, "raw": b"echo"}, 422, "MODEL_KEY_REJECTED"),
        ({"status": 429, "raw": b"echo"}, 503, "MODEL_KEY_UNVERIFIABLE"),
        ({"status": 500, "raw": b"echo"}, 503, "MODEL_KEY_UNVERIFIABLE"),
        ({"status": 302, "raw": b"", "headers": {"Location": "/elsewhere"}}, 503, "MODEL_KEY_UNVERIFIABLE"),
        ({"drop": True}, 503, "MODEL_KEY_UNVERIFIABLE"),
    ],
)
def test_an_unverifiable_or_rejected_key_is_not_stored(env, reply, status, code):
    env.server.models, env.server.accepts = reply, None
    idem = uuid.uuid4().hex
    r = env.create(idem=idem)
    assert (r.status_code, r.json()["code"]) == (status, code)
    assert "canary" not in r.text
    assert env.sql("SELECT count(*) FROM model_keys WHERE tenant_id=:t").scalar() == 0
    assert all(path == "/v1/models" for path, _, _ in env.server.requests)  # a redirect is not followed
    env.server.models = {}
    assert env.create(idem=idem).status_code == 201  # the same request can be retried


@pytest.mark.parametrize("status", [403, 404, 405])
def test_a_provider_that_does_not_say_gives_an_unverified_key(env, status):
    env.server.models, env.server.accepts = {"status": status, "raw": b""}, None
    assert env.create().json()["verified"] is False


def test_a_retried_create_gives_one_key_and_another_key_is_refused(env):
    a, b = env.create(idem="k-1"), env.create(idem="k-1")
    assert (a.status_code, b.status_code) == (201, 201) and a.json() == b.json()
    assert len(env.server.requests) == 1
    different = env.create(key=NEW, idem="k-1")  # the same last four characters
    assert (different.status_code, different.json()["code"]) == (422, "IDEMPOTENCY_KEY_REUSED")
    other = env.create(idem="k-1", headers=env.h(user="bob"))
    assert other.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert env.sql("SELECT count(*) FROM model_keys WHERE tenant_id=:t").scalar() == 1


def test_create_needs_an_idempotency_key_and_a_free_name(env):
    body = {"name": "x", "adapter": env.server.ADAPTER, "base_url": env.server.origin, "key": KEY}
    r = env.client.post("/v1/model-keys", json=body, headers=env.h())
    assert (r.status_code, r.json()["code"]) == (400, "IDEMPOTENCY_KEY_REQUIRED")
    env.create()
    r = env.create(key=NEW)
    assert (r.status_code, r.json()["code"]) == (409, "MODEL_KEY_NAME_EXISTS")


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.com/v1",
        "http://api.openai.com/v1",
        "https://u:p@api.openai.com/v1",
        "x",
        "https://api.openai.com.evil.com/v1",
        "http://127.0.0.1:1/v1",
    ],
)
def test_a_base_url_off_the_allowlists_is_refused_and_nothing_is_sent(env, url):
    r = env.create(base_url=url)
    assert (r.status_code, r.json()["code"]) == (422, "MODEL_KEY_ORIGIN_NOT_ALLOWED")
    assert not env.server.requests


@pytest.mark.parametrize("key", ["short", "sk canary spaces", "sk-canary-\n-x: y", "sk-canary-é", "k" * 401])
def test_an_unusable_key_is_refused_without_echo(env, key):
    r = env.create(key=key)
    assert r.status_code == 422 and "canary" not in r.text and "kkkk" not in r.text
    assert not env.server.requests


def test_two_tenants_with_one_key_have_different_hashes(env):
    from app.auth import Principal

    hashes = {mk._hash(Principal(user_id="u", tenant_id=uuid.uuid4()), Secret(KEY)) for _ in range(2)}
    assert len(hashes) == 2


# ---------------------------------------------------------------- rotate and revoke


@both
def test_rotation_replaces_the_key_and_a_failed_one_changes_nothing(env):
    kid = env.create().json()["id"]
    bad = env.rotate(kid, "sk-canary-unknown-key")
    assert (bad.status_code, bad.json()["code"]) == (422, "MODEL_KEY_REJECTED")
    assert env.stored(kid) == KEY and env.get(kid).headers["ETag"] == '"1"'
    r = env.rotate(kid)
    assert (r.status_code, r.json()["version"], r.headers["ETag"]) == (200, 2, '"2"')
    assert env.stored(kid) == NEW
    stale = env.rotate(kid, KEY, version=1)
    assert (stale.status_code, stale.json()["code"]) == (412, "PRECONDITION_FAILED")
    missing = env.client.put(f"/v1/model-keys/{kid}/secret", json={"key": NEW}, headers=env.h())
    assert missing.status_code == 428
    assert env.stored(kid) == NEW


def test_two_rotations_at_once_cannot_both_succeed(env):
    kid = env.create().json()["id"]
    gate, real = threading.Barrier(2), mk._verify
    results = []

    def slow(*args):
        out = real(*args)
        gate.wait(10)  # both have read version 1 and verified before either writes
        return out

    mk._verify = slow
    try:
        work = [threading.Thread(target=lambda k=k: results.append(env.rotate(kid, k))) for k in (KEY, NEW)]
        [t.start() for t in work]
        [t.join() for t in work]
    finally:
        mk._verify = real
    assert sorted(r.status_code for r in results) == [200, 412]
    assert env.get(kid).json()["version"] == 2 and env.stored(kid) in (KEY, NEW)


def test_a_revoke_during_a_rotation_wins(env, monkeypatch):
    kid = env.create().json()["id"]
    real = mk._verify

    def revoke_meanwhile(*args):
        assert env.revoke(kid).status_code == 200
        return real(*args)

    monkeypatch.setattr(mk, "_verify", revoke_meanwhile)
    r = env.rotate(kid)
    assert (r.status_code, r.json()["code"]) == (409, "MODEL_KEY_REVOKED")
    assert env.stored(kid) is None


@pytest.mark.parametrize("why", ["stale", "revoked"])
def test_a_rotation_that_cannot_succeed_sends_nothing(env, why):
    kid = env.create().json()["id"]
    if why == "revoked":
        env.revoke(kid)
    sent = len(env.server.requests)
    r = env.rotate(kid, version=7 if why == "stale" else 1)
    assert r.json()["code"] == {"stale": "PRECONDITION_FAILED", "revoked": "MODEL_KEY_REVOKED"}[why]
    assert len(env.server.requests) == sent


def test_rotation_checks_the_allowlist_again(env, configure):
    kid = env.create().json()["id"]
    configure(model_local_allowed_hosts="")
    sent = len(env.server.requests)
    r = env.rotate(kid)
    assert (r.status_code, r.json()["code"]) == (422, "MODEL_KEY_ORIGIN_NOT_ALLOWED")
    assert len(env.server.requests) == sent


def test_revoke_destroys_the_key_keeps_the_grants_and_repeats_safely(env):
    kid = env.create().json()["id"]
    assert env.grant(kid).status_code == 200
    r = env.revoke(kid)
    assert r.json()["status"] == "REVOKED" and env.stored(kid) is None
    assert env.grants() == {"main": kid}
    assert env.revoke(kid).status_code == 200 and len(env.audits("model_key.revoked")) == 1
    for again in (env.rotate(kid), env.grant(kid)):
        assert (again.status_code, again.json()["code"]) == (409, "MODEL_KEY_REVOKED")


def test_revoke_works_while_the_kms_is_down(vault_server, env):
    kid = env.create().json()["id"]
    vault_server.fault = {"status": 503}
    assert env.create(name="b").json()["code"] == "SECRET_STORE_UNAVAILABLE"
    assert env.rotate(kid).json()["code"] == "SECRET_STORE_UNAVAILABLE"
    assert env.get(kid).json()["version"] == 1
    assert env.revoke(kid).json()["status"] == "REVOKED"


@pytest.mark.parametrize("column", ["tenant_id", "id", "version", "origin"])
def test_a_key_moved_to_another_context_does_not_decrypt(env, column):
    kid = env.create().json()["id"]
    row = dict(env.sql("SELECT * FROM model_keys WHERE id=:k", k=kid).mappings().one())
    row[column] = {"version": 2, "origin": "https://evil.example.com"}.get(column) or uuid.uuid4()
    context = mk.aad(row["tenant_id"], row["id"], row["version"], row["origin"])
    with pytest.raises(VaultError):
        kms.unseal(mk._sealed(row), context)


# ---------------------------------------------------------------- grants


def test_a_grant_sets_exactly_the_models(env):
    kid = env.create().json()["id"]
    r = env.grant(kid, ["second", "main", "main"])
    assert (r.status_code, r.json()["models"], r.json()["taken_over"]) == (200, ["main", "second"], [])
    assert env.get(kid).json()["grants"] == [{"project_id": env.pid, "models": ["main", "second"]}]
    assert env.grant(kid, ["second", "main"]).status_code == 200  # no change, no event
    assert env.grant(kid, ["second"]).status_code == 200
    assert env.grants() == {"second": kid}
    assert [a["models"] for a in env.audits("model_key.granted")] == [["main", "second"], ["second"]]


def test_a_grant_needs_a_known_model_on_the_keys_own_origin(env):
    kid = env.create().json()["id"]
    assert env.grant(kid, ["nope"]).json()["code"] == "MODEL_UNKNOWN"
    assert env.grant(kid, ["main", "elsewhere"]).json()["code"] == "MODEL_KEY_ORIGIN_MISMATCH"
    assert env.grant(kid, []).status_code == 422
    assert env.grants() == {}


def test_a_grant_needs_the_same_adapter(env, configure):
    kid = env.create().json()["id"]
    swapped = model("main", env.server, env.server.origin)
    swapped["adapter"] = {"anthropic": "openai-compatible"}.get(env.server.ADAPTER, "anthropic")
    configure(models=json.dumps([swapped]))
    assert env.grant(kid).json()["code"] == "MODEL_KEY_ORIGIN_MISMATCH"


def test_a_broken_model_list_is_reported_not_guessed(env, configure):
    kid = env.create().json()["id"]
    configure(models="[")
    assert env.grant(kid).json()["code"] == "MODEL_NOT_CONFIGURED"


def test_taking_over_from_an_active_key_must_be_asked_for(env):
    a, b = env.create().json()["id"], env.create(key=NEW, name="B").json()["id"]
    env.grant(a, ["main", "second"])
    r = env.grant(b, ["main"])
    assert (r.status_code, r.json()["code"]) == (409, "MODEL_KEY_GRANT_EXISTS")
    assert env.grants() == {"main": a, "second": a}
    r = env.grant(b, ["main"], replace=True)
    assert r.json()["taken_over"] == ["main"] and env.grants() == {"main": b, "second": a}


def test_a_revoked_keys_grants_are_taken_over_in_one_step(env):
    a, b = env.create().json()["id"], env.create(key=NEW, name="B").json()["id"]
    env.grant(a)
    env.revoke(a)
    assert env.grant(b).json()["taken_over"] == ["main"] and env.grants() == {"main": b}


def test_removing_the_last_grant_says_so_in_the_audit(env):
    a, b = env.create().json()["id"], env.create(key=NEW, name="B").json()["id"]
    env.grant(a, ["main"])
    env.grant(b, ["second"])
    assert env.ungrant(a).status_code == 204 and env.ungrant(a).status_code == 204
    assert env.grants() == {"second": b}
    assert env.ungrant(b).status_code == 204
    events = env.audits("model_key.grant_removed")
    assert [x["returns_to_deployment_key"] for x in events] == [False, True]
    reasons = env.sql(
        "SELECT reason FROM audit_events WHERE tenant_id=:t AND action='model_key.grant_removed' "
        "ORDER BY occurred_at"
    )
    assert list(reasons.scalars()) == [None, "the project returns to the deployment's key"]


def test_an_archived_project_gets_no_grant_but_can_lose_one(env):
    kid = env.create().json()["id"]
    env.grant(kid, ["main"])
    env.sql("UPDATE projects SET status='ARCHIVED' WHERE id=:p", p=env.pid)
    assert env.grant(kid, ["second"]).json()["code"] == "PROJECT_ARCHIVED"
    assert env.ungrant(kid).status_code == 204


def test_a_project_that_does_not_exist_is_not_found_and_audited(env):
    kid, ghost = env.create().json()["id"], str(uuid.uuid4())
    assert env.grant(kid, project=ghost).status_code == 404
    denied = env.sql(
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND outcome='DENIED' AND target_id=:g", g=ghost
    )
    assert denied.scalar() == 1


# ---------------------------------------------------------------- access, leaks, rewrap


@pytest.mark.parametrize("roles", [(), ("auditor",), ("project_admin",)])
def test_only_tenant_admins_may_do_anything_and_denials_are_audited(env, roles):
    kid = env.create().json()["id"]
    h = env.h(user="mallory", roles=roles)
    base, sent = f"/v1/model-keys/{kid}", len(env.server.requests)
    calls = [
        (
            "POST",
            "/v1/model-keys",
            {"name": "x", "adapter": env.server.ADAPTER, "base_url": env.server.origin, "key": KEY},
        ),
        ("GET", "/v1/model-keys", None),
        ("GET", base, None),
        ("PUT", f"{base}/secret", {"key": NEW}),
        ("POST", f"{base}/revoke", None),
        ("PUT", f"{base}/grants/{env.pid}", {"models": ["main"]}),
        ("DELETE", f"{base}/grants/{env.pid}", None),
    ]
    for method, path, body in calls:
        r = env.client.request(
            method, path, json=body, headers=h | {"If-Match": '"1"', "Idempotency-Key": "i"}
        )
        assert (r.status_code, r.json()["required_permission"]) == (403, "tenant.model_key.manage"), path
    denied = env.sql(
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND outcome='DENIED' AND actor_id='mallory'"
    )
    assert denied.scalar() == len(calls)
    assert env.stored(kid) == KEY and len(env.server.requests) == sent


def test_no_key_reaches_the_database_the_logs_or_a_replay(env, caplog):
    caplog.set_level(logging.DEBUG)
    kid = env.create(idem="leak").json()["id"]
    env.create(idem="leak")
    env.rotate(kid)
    env.grant(kid)
    env.rotate(kid, "sk-canary-unknown-key", version=2)
    env.revoke(kid)
    for table in ("model_keys", "model_key_grants", "audit_events", "outbox_events", "idempotency_keys"):
        dump = env.sql(f"SELECT string_agg(x::text, ' ') FROM {table} x WHERE tenant_id=:t").scalar()
        assert dump and "canary" not in dump and "AAAA-1234" not in dump, table
    assert "canary" not in caplog.text


def test_the_rewrap_covers_model_keys(vault_server, env):
    kid, gone = env.create().json()["id"], env.create(key=NEW, name="B").json()["id"]
    env.revoke(gone)
    assert env.tenant in rewrap_secrets.tenants()
    vault_server.rotate()
    assert dict(rewrap_secrets.rewrap([env.tenant])) == {"moved": 1, "current": 1}
    assert env.stored(kid) == KEY
    wrapped_by = env.sql("SELECT key_id FROM model_keys WHERE id=:k", k=kid).scalar()
    assert wrapped_by == "inproom/vault:v2"


@pytest.mark.parametrize("change", ["rotate", "revoke"])
def test_a_change_during_the_rewrap_wins(vault_server, env, change):
    kid = env.create().json()["id"]
    vault_server.rotate()
    real = vault_server.handle

    def meddle(h, body):
        vault_server.handle = real
        assert (env.rotate(kid) if change == "rotate" else env.revoke(kid)).status_code == 200
        real(h, body)

    vault_server.handle = meddle
    assert dict(rewrap_secrets.rewrap([env.tenant])) == {"changed": 1}
    assert env.stored(kid) == (NEW if change == "rotate" else None)


def test_the_database_refuses_an_active_key_without_its_secret(env):
    kid = env.create().json()["id"]
    for change in ("ciphertext=NULL", "status='REVOKED'"):
        with pytest.raises(Exception, match="ck_model_keys_secret"):
            env.sql(f"UPDATE model_keys SET {change} WHERE id=:k", k=kid)


def test_the_application_cannot_delete_keys_or_edit_grants(env):
    kid = env.create().json()["id"]
    env.grant(kid)
    for statement in ("DELETE FROM model_keys", "UPDATE model_key_grants SET model_name='x'"):
        with pytest.raises(Exception, match="permission denied"):
            with tenant_session(env.tenant) as conn:
                conn.execute(text(statement))
