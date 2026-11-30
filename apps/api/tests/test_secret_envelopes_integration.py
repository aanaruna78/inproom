"""INPROOM-239 (story INPROOM-38 AC 7-9): connector secrets in envelopes, the rewrap, and KMS outages."""

import base64
import os
import uuid

import pytest
from sqlalchemy import text

from app.connectors import keyring, vault
from app.connectors.keyring import Secret, VaultError
from app.connectors.kms import SecretStoreUnavailable
from app.db import get_engine, tenant_session
from app.sync.errors import CATALOG
from scripts import rewrap_secrets
from tests import test_confluence_sources_integration as helpers
from tests import test_kms
from tests.fakes.github import VALID_TOKEN, standard
from tests.sync_helpers import due, run_sync

env = helpers.env
selected = helpers.selected
configure = test_kms.configure
vault_server = test_kms.vault_server
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("no_content_jobs")]
TOKEN = "ghp_canary_stored_token_1234"


@pytest.fixture
def rows(owner_engine, make_tenant):
    """Connections whose secrets are stored the pre-envelope way."""

    class Rows:
        tenant = make_tenant()

        def add(self, legacy=True, purpose="credential"):
            cid = uuid.uuid4()
            with owner_engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO source_connections (id, tenant_id, provider, kind, display_name, "
                        "base_url, auth_type, status, created_by) VALUES (:c, :t, 'github', 'git', :n, "
                        "'https://api.github.com', 'token', 'ACTIVE', 'seed')"
                    ),
                    {"c": cid, "t": self.tenant, "n": str(cid)},
                )
                if legacy:
                    aad = f"inproom:{self.tenant}:{cid}:{purpose}".encode()
                    key_id, nonce, ct = keyring.encrypt(Secret(TOKEN), aad)
                    conn.execute(
                        text(
                            "INSERT INTO connection_secrets (tenant_id, connection_id, purpose, key_id, "
                            "nonce, ciphertext) VALUES (:t, :c, :p, :k, :n, :x)"
                        ),
                        {"t": self.tenant, "c": cid, "p": purpose, "k": key_id, "n": nonce, "x": ct},
                    )
            if not legacy:
                with tenant_session(self.tenant) as conn:
                    vault.store(conn, self.tenant, cid, purpose, Secret(TOKEN))
            return cid

        def read(self, cid, purpose="credential"):
            with tenant_session(self.tenant) as conn:
                found = vault.load(conn, self.tenant, cid, purpose)
            return found and found.reveal()

        def raw(self, cid):
            with owner_engine.connect() as conn:
                return (
                    conn.execute(text("SELECT * FROM connection_secrets WHERE connection_id=:c"), {"c": cid})
                    .mappings()
                    .one()
                )

        def sql(self, statement, **params):
            with owner_engine.begin() as conn:
                return conn.execute(text(statement), params)

        def rewrap(self):
            return dict(rewrap_secrets.rewrap([self.tenant]))

    return Rows()


def test_old_rows_work_before_during_and_after_an_interrupted_rewrap(rows, vault_server, configure):
    ids = [rows.add() for _ in range(4)]
    assert [rows.read(c) for c in ids] == [TOKEN] * 4
    assert all(rows.raw(c)["wrapped_key"] is None for c in ids)  # reading does not call the KMS
    assert not vault_server.calls
    real, left = vault_server.handle, [4]  # two rows need two calls each; then the KMS goes away

    def limited(h, body):
        left[0] -= 1
        vault_server.fault = {"status": 503} if left[0] < 0 else {}
        real(h, body)

    vault_server.handle = limited
    assert rows.rewrap() == {"moved": 2, "stopped": 1}
    vault_server.handle, vault_server.fault = real, {}
    assert [rows.read(c) for c in ids] == [TOKEN] * 4
    assert rows.rewrap() == {"current": 2, "moved": 2}
    assert rows.rewrap() == {"current": 4}
    assert {rows.raw(c)["key_id"] for c in ids} == {"inproom/vault:v1"}
    vault_server.rotate()
    assert rows.rewrap() == {"moved": 4}
    assert [rows.read(c) for c in ids] == [TOKEN] * 4


def test_one_unreadable_row_does_not_stop_the_others(rows, vault_server, capsys):
    ids = [rows.add() for _ in range(3)]
    broken = sorted(ids)[1]
    rows.sql("UPDATE connection_secrets SET key_id='gone' WHERE connection_id=:c", c=broken)
    assert rows.rewrap() == {"moved": 2, "unreadable": 1}
    out = capsys.readouterr()
    assert str(broken) in out.err and "canary" not in out.err + out.out
    assert rows.raw(broken)["wrapped_key"] is None


@pytest.mark.parametrize("change", ["rotated", "destroyed"])
def test_a_change_during_the_rewrap_wins(rows, vault_server, change):
    cid = rows.add()
    real = vault_server.handle

    def meddle(h, body):
        vault_server.handle = real
        with tenant_session(rows.tenant) as conn:
            if change == "rotated":
                vault.store(conn, rows.tenant, cid, "credential", Secret("ghp_newer_token_5678"))
            else:
                vault.destroy(conn, rows.tenant, cid)
        real(h, body)

    vault_server.handle = meddle
    assert rows.rewrap() == {"changed": 1}
    assert rows.read(cid) == ("ghp_newer_token_5678" if change == "rotated" else None)


def test_rotation_on_read_never_overwrites_a_newer_token(rows, configure, monkeypatch):
    old = base64.b64encode(os.urandom(32)).decode()
    configure(secrets_key=old, secrets_key_id="k1")
    cid = rows.add()
    configure(
        secrets_key=test_kms.new_key(),
        secrets_key_id="k2",
        secrets_old_keys=f"k1={old}",
    )
    real, meddled = vault._swap, []

    def meddle(conn, row, sealed):
        with tenant_session(rows.tenant) as other:
            vault.store(other, rows.tenant, cid, "credential", Secret("ghp_newer_token_5678"))
        meddled.append(real(conn, row, sealed))

    monkeypatch.setattr(vault, "_swap", meddle)
    assert rows.read(cid) == TOKEN  # what it had read
    assert meddled == [False] and rows.read(cid) == "ghp_newer_token_5678"


def test_a_read_adds_no_kms_call_and_moves_nothing_under_vault(rows, vault_server, configure):
    cid, before = rows.add(), os.environ["INPROOM_SECRETS_KEY"]
    configure(secrets_key=test_kms.new_key(), secrets_key_id="k2", secrets_old_keys=f"k1={before}")
    assert rows.read(cid) == TOKEN
    assert rows.raw(cid)["key_id"] == "k1" and not vault_server.calls


@pytest.mark.parametrize("part", ["ciphertext", "wrapped_key"])
def test_a_swap_needs_the_exact_version_that_was_read(rows, vault_server, part):
    cid = rows.add()
    assert rows.rewrap() == {"moved": 1}
    read = dict(rows.raw(cid))
    new = vault._sealed(read)
    with tenant_session(rows.tenant) as conn:
        assert not vault._swap(conn, read | {part: b"other" if part == "ciphertext" else "other"}, new)
        assert vault._swap(conn, read, new)


def test_a_row_copied_elsewhere_is_unreadable_and_audited(rows, vault_server):
    source, target = rows.add(legacy=False), rows.add(legacy=False)
    rows.sql(
        "UPDATE connection_secrets t SET nonce=s.nonce, ciphertext=s.ciphertext, wrapped_key=s.wrapped_key "
        "FROM connection_secrets s WHERE s.connection_id=:s AND t.connection_id=:t",
        s=source,
        t=target,
    )
    with pytest.raises(VaultError):
        rows.read(target)
    event = (
        rows.sql("SELECT * FROM audit_events WHERE tenant_id=:t AND action='secret.open'", t=rows.tenant)
        .mappings()
        .one()
    )
    assert event["outcome"] == "FAILED" and event["target_id"] == str(target)
    assert "canary" not in str(dict(event))


def test_an_outage_is_not_reported_as_a_bad_secret(rows, vault_server):
    cid = rows.add()
    assert rows.rewrap() == {"moved": 1}
    vault_server.fault = {"status": 503}
    with pytest.raises(SecretStoreUnavailable):
        rows.read(cid)
    assert rows.sql("SELECT count(*) FROM audit_events WHERE tenant_id=:t", t=rows.tenant).scalar() == 0


def test_a_half_written_envelope_is_refused_by_the_database(rows):
    cid = rows.add()
    for column in ("kms_provider", "wrapped_key"):
        with pytest.raises(Exception, match="ck_connection_secrets_envelope"):
            rows.sql(f"UPDATE connection_secrets SET {column}='x' WHERE connection_id=:c", c=cid)


def test_the_tool_finds_every_tenant_and_reports_by_exit_code(rows, vault_server, monkeypatch, capsys):
    cid = rows.add()
    assert rows.tenant in rewrap_secrets.tenants()
    monkeypatch.setattr(rewrap_secrets, "tenants", lambda: [rows.tenant])
    vault_server.fault = {"status": 503}
    assert rewrap_secrets.main() == 2
    vault_server.fault = {}
    assert rewrap_secrets.main() == 0 and rows.raw(cid)["kms_provider"] == "vault-transit"
    rows.sql("UPDATE connection_secrets SET wrapped_key='x' WHERE connection_id=:c", c=cid)
    assert rewrap_secrets.main() == 1
    assert "canary" not in "".join(capsys.readouterr())


# ---------------------------------------------------------------- through the API and the worker


def connect(env):
    from app.connectors.registry import get_git_transport

    env.client.app.dependency_overrides[get_git_transport] = standard().transport
    body = {"display_name": f"gh-{uuid.uuid4()}", "token": VALID_TOKEN}
    return env.client.post("/v1/connections", json=body, headers=env.h())


def test_api_stores_under_the_kms_and_fails_closed_in_an_outage(vault_server, env):
    made = connect(env)
    assert made.status_code == 201, made.text
    assert (
        env.q(
            "SELECT kms_provider FROM connection_secrets WHERE tenant_id=:t AND connection_id=:c",
            c=made.json()["id"],
        )
        == "vault-transit"
    )
    before = env.q("SELECT count(*) FROM source_connections WHERE tenant_id=:t")
    vault_server.fault = {"status": 503}
    r = connect(env)
    assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (503, "SECRET_STORE_UNAVAILABLE", True)
    assert r.headers["Retry-After"] == "30" and "canary" not in r.text
    assert env.q("SELECT count(*) FROM source_connections WHERE tenant_id=:t") == before
    check = f"/v1/connections/{made.json()['id']}/check"
    assert env.client.post(check, headers=env.h()).json()["code"] == "SECRET_STORE_UNAVAILABLE"
    vault_server.fault = {}
    assert env.client.post(check, headers=env.h()).json()["status"] == "ACTIVE"


def test_api_reports_an_unreadable_secret_as_such(vault_server, env):
    cid = connect(env).json()["id"]
    with get_engine().begin() as conn:
        conn.execute(
            text("UPDATE connection_secrets SET ciphertext='\\x00' WHERE connection_id=:c"), {"c": cid}
        )
    r = env.client.post(f"/v1/connections/{cid}/check", headers=env.h())
    assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (500, "SECRET_INTEGRITY", False)
    assert env.q("SELECT status FROM source_connections WHERE id=:c AND tenant_id=:t", c=cid) == "ACTIVE"


def shown(e):
    """What people see on the project's sync status, taken from what the job actually recorded."""
    r = e.client.get(f"/v1/projects/{e.pid}/sources/sync-status", headers=e.h())
    error = r.json()["sources"][0]["last_error"]
    return tuple(error[k] for k in ("code", "title", "explanation", "action"))


def test_a_sync_job_waits_out_an_outage_without_using_up_its_attempts(vault_server, selected):
    e = selected
    transports = {"confluence": e.conf.transport()}
    vault_server.fault = {"status": 503}
    for _ in range(8):  # more than the queue's MAX_ATTEMPTS
        due(e.tenant)
        out = run_sync(transports, e.tenant)
        assert out["status"] == "QUEUED" and out["error"] == "SECRET_STORE_UNAVAILABLE", out
    assert shown(e) == ("SECRET_STORE_UNAVAILABLE", *CATALOG["SECRET_STORE_UNAVAILABLE"])
    vault_server.fault = {}
    due(e.tenant)
    assert run_sync(transports, e.tenant)["status"] == "SUCCEEDED"


def test_a_sync_job_with_an_unreadable_secret_fails_without_retrying(vault_server, selected):
    e = selected
    with get_engine().begin() as conn:
        conn.execute(
            text(
                "UPDATE connection_secrets SET key_id='gone', wrapped_key=NULL, kms_provider=NULL "
                "WHERE tenant_id=:t"
            ),
            {"t": e.tenant},
        )
    out = run_sync({"confluence": e.conf.transport()}, e.tenant)
    assert out["status"] == "FAILED" and out["error"] == "SECRET_INTEGRITY"
    assert shown(e) == ("SECRET_INTEGRITY", *CATALOG["SECRET_INTEGRITY"])


def test_revoke_works_during_an_outage(vault_server, env):
    cid = connect(env).json()["id"]
    vault_server.fault = {"status": 503}
    r = env.client.post(f"/v1/connections/{cid}/revoke", headers=env.h())
    assert r.status_code == 200 and r.json()["status"] == "REVOKED"
    left = env.q("SELECT count(*) FROM connection_secrets WHERE connection_id=:c AND tenant_id=:t", c=cid)
    assert left == 0
