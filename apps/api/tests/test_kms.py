"""INPROOM-239 (story INPROOM-38 AC 7, 8): envelope encryption, the two KMS providers and their failures."""

import base64
import json
import logging
import os
import time
from dataclasses import replace

import pytest

from app.config import get_settings
from app.connectors import keyring, kms
from app.connectors.keyring import Secret, VaultError
from app.connectors.kms import SecretStoreUnavailable
from tests.fakes.vault import FakeVault

SECRET = Secret("sk-canary-customer-value")
AAD = b"inproom:tenant:owner:credential"


def new_key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


@pytest.fixture
def configure(monkeypatch):
    def use(**values):
        for k, v in values.items():
            monkeypatch.setenv(f"INPROOM_{k.upper()}", v)
        get_settings.cache_clear()

    yield use
    get_settings.cache_clear()


@pytest.fixture
def vault_server(configure):
    server = FakeVault()
    configure(
        secrets_key=base64.b64encode(os.urandom(32)).decode(),
        kms_provider="vault-transit",
        kms_url=server.origin,
        kms_allowed_hosts=server.origin,
        kms_key="inproom",
        kms_token=server.TOKEN,
        kms_timeout_seconds="1",
    )
    yield server
    server.close()


@pytest.fixture(params=["env", "vault-transit"])
def provider(request, vault_server, configure):
    configure(kms_provider=request.param)
    return request.param


def test_each_secret_has_its_own_data_key(provider):
    a, b = kms.seal(SECRET, AAD), kms.seal(SECRET, AAD)
    assert a.kms_provider == provider
    assert a.wrapped_key != b.wrapped_key and a.nonce != b.nonce and a.ciphertext != b.ciphertext
    assert kms.get_kms().unwrap(a.wrapped_key) != kms.get_kms().unwrap(b.wrapped_key)
    assert kms.unseal(a, AAD).reveal() == SECRET.reveal()
    assert b"canary" not in a.ciphertext


@pytest.mark.parametrize("part", ["aad", "nonce", "ciphertext", "wrapped_key", "other_key"])
def test_a_changed_or_moved_envelope_does_not_open(provider, part):
    sealed, aad = kms.seal(SECRET, AAD), AAD
    if part == "aad":
        aad = b"inproom:other-tenant:owner:credential"
    elif part == "other_key":  # another secret's data key
        sealed = replace(sealed, wrapped_key=kms.seal(SECRET, AAD).wrapped_key)
    elif part == "wrapped_key":
        head, raw = sealed.wrapped_key.rsplit(":", 1)
        blob = bytearray(base64.b64decode(raw))
        blob[20] ^= 1
        sealed = replace(sealed, wrapped_key=f"{head}:{base64.b64encode(blob).decode()}")
    else:
        value = getattr(sealed, part)
        sealed = replace(sealed, **{part: bytes([value[0] ^ 1]) + value[1:]})
    with pytest.raises(VaultError):
        kms.unseal(sealed, aad)


@pytest.mark.parametrize("wrapped", ["", "x", "inproom", "../sys/vault:v1:AAAA", "inproom/vault:v1:@", "k:@"])
def test_a_malformed_wrapped_key_is_an_integrity_error_and_sends_nothing(provider, vault_server, wrapped):
    sealed = replace(kms.seal(SECRET, AAD), wrapped_key=wrapped)
    vault_server.calls.clear()
    with pytest.raises(VaultError):
        kms.unseal(sealed, AAD)
    assert not vault_server.calls


def test_the_secret_itself_never_reaches_the_kms(vault_server):
    sent = []
    original = vault_server.handle
    vault_server.handle = lambda h, body: (sent.append(str(body)), original(h, body))[1]
    kms.unseal(kms.seal(SECRET, AAD), AAD)
    encoded = base64.b64encode(SECRET.reveal().encode()).decode()
    assert len(sent) == 2 and not any(SECRET.reveal() in s or encoded in s for s in sent)


def test_a_row_is_opened_by_the_kms_that_sealed_it(vault_server, configure):
    by_vault = kms.seal(SECRET, AAD)
    configure(kms_provider="env")
    by_env = kms.seal(SECRET, AAD)
    assert kms.unseal(by_vault, AAD).reveal() == SECRET.reveal()
    configure(kms_provider="vault-transit")
    assert kms.unseal(by_env, AAD).reveal() == SECRET.reveal()


def test_a_pre_envelope_secret_is_not_a_wrapped_key(provider):
    """Domain separation: a ciphertext of one kind never opens as the other."""
    key_id, nonce, ct = keyring.encrypt(Secret(base64.b64encode(os.urandom(32)).decode()), AAD)
    with pytest.raises(VaultError):
        kms.EnvKms().unwrap(f"{key_id}:{base64.b64encode(nonce + ct).decode()}")


# ---------------------------------------------------------------- rotation


def test_renew_follows_a_transit_rotation_without_seeing_the_secret(vault_server):
    old = kms.seal(SECRET, AAD)
    assert kms.renew(old, AAD) is old  # already newest
    vault_server.rotate()
    new = kms.renew(old, AAD)
    assert (old.key_id, new.key_id) == ("inproom/vault:v1", "inproom/vault:v2")
    assert new.ciphertext == old.ciphertext and kms.unseal(new, AAD).reveal() == SECRET.reveal()
    assert kms.unseal(old, AAD).reveal() == SECRET.reveal()


def test_renaming_the_configured_key_strands_no_secret(vault_server, configure):
    old = kms.seal(SECRET, AAD)
    vault_server.keys["second"] = [os.urandom(32)]
    configure(kms_key="second")
    assert kms.unseal(old, AAD).reveal() == SECRET.reveal()
    new = kms.renew(old, AAD)
    assert new.key_id == "second/vault:v1" and kms.unseal(new, AAD).reveal() == SECRET.reveal()


def test_renew_moves_between_providers_and_env_keys(vault_server, configure):
    first = os.environ["INPROOM_SECRETS_KEY"]
    configure(kms_provider="env", secrets_key_id="k1")
    old = kms.seal(SECRET, AAD)
    assert kms.renew(old, AAD) is old
    second = base64.b64encode(os.urandom(32)).decode()
    configure(secrets_key=second, secrets_key_id="k2", secrets_old_keys=f"k1={first}")
    rotated = kms.renew(old, AAD)
    assert rotated.key_id == "k2" and kms.unseal(rotated, AAD).reveal() == SECRET.reveal()
    configure(kms_provider="vault-transit")
    moved = kms.renew(rotated, AAD)
    assert moved.kms_provider == "vault-transit" and kms.unseal(moved, AAD).reveal() == SECRET.reveal()


def test_renew_refuses_a_result_it_cannot_read_back(vault_server):
    old = kms.seal(SECRET, AAD)
    vault_server.rotate()
    other = kms.seal(SECRET, AAD).wrapped_key.split("/", 1)[1]  # valid, but another data key
    vault_server.fault = {"on": "rewrap", "raw": json.dumps({"data": {"ciphertext": other}}).encode()}
    with pytest.raises(VaultError):
        kms.renew(old, AAD)


# ---------------------------------------------------------------- failures


FAULTS = {
    "slow": {"sleep": 3},
    "dropped": {"drop": True},
    "sealed": {"status": 503},
    "refused": {"status": 403},
    "not_found": {"status": 404},
    "error": {"status": 500},
    "redirect": {"status": 307, "headers": {"Location": "/elsewhere"}},
    "not_json": {"raw": b"<html>"},
    "not_object": {"raw": b"[]"},
    "no_data": {"raw": b"{}"},
    "data_list": {"raw": b'{"data": []}'},
    "null": {"raw": b'{"data": {"ciphertext": null, "plaintext": null}}'},
    "short_key": {"raw": b'{"data": {"ciphertext": "", "plaintext": "AAAA"}}'},
    "bad_base64": {"raw": b'{"data": {"ciphertext": "vault:v1:@", "plaintext": "@@@@"}}'},
    "huge": {"raw": b'{"data": "' + b"x" * (9 * 1024 * 1024) + b'"}'},
}


@pytest.mark.parametrize("operation", ["encrypt", "decrypt", "rewrap"])
def test_every_fault_is_retryable_bounded_and_says_nothing_secret(vault_server, caplog, operation):
    caplog.set_level(logging.DEBUG)
    sealed = kms.seal(SECRET, AAD)
    act = {
        "encrypt": lambda: kms.seal(SECRET, AAD),
        "decrypt": lambda: kms.unseal(sealed, AAD),
        "rewrap": lambda: kms.renew(sealed, AAD),
    }[operation]
    for name, fault in FAULTS.items():
        vault_server.fault, started = fault, time.monotonic()
        vault_server.calls.clear()
        with pytest.raises(SecretStoreUnavailable) as caught:
            act()
        assert time.monotonic() - started < 2.5, name
        assert FakeVault.TOKEN not in str(caught.value) and "canary" not in str(caught.value), name
        assert len(vault_server.calls) == 1, name  # not repeated, and a redirect is not followed
        vault_server.fault = {}
        act()  # recovers by itself
    assert FakeVault.TOKEN not in caplog.text and "canary" not in caplog.text


def test_a_stopped_kms_is_unavailable(vault_server):
    sealed = kms.seal(SECRET, AAD)
    vault_server.close()
    with pytest.raises(SecretStoreUnavailable):
        kms.unseal(sealed, AAD)


def test_the_token_file_is_read_on_each_use(vault_server, configure, tmp_path):
    path = tmp_path / "token"
    path.write_text("stale")
    configure(kms_token_file=str(path))
    with pytest.raises(SecretStoreUnavailable):
        kms.seal(SECRET, AAD)  # the file wins over INPROOM_KMS_TOKEN
    path.write_text(FakeVault.TOKEN + "\n")
    kms.seal(SECRET, AAD)


@pytest.mark.parametrize("content", [b"", b"a b", "tök".encode(), b"a\nX-Evil: 1", b"\xff\xfe"])
def test_an_unusable_token_is_refused_before_anything_is_sent(vault_server, configure, tmp_path, content):
    path = tmp_path / "token"
    path.write_bytes(content)
    configure(kms_token_file=str(path))
    with pytest.raises(SecretStoreUnavailable):
        kms.seal(SECRET, AAD)
    assert not vault_server.calls


@pytest.mark.parametrize(
    "bad",
    [
        {"kms_allowed_hosts": ""},
        {"kms_allowed_hosts": "vault.example.com"},
        {"kms_url": ""},
        {"kms_url": "http://u:p@127.0.0.1"},
        {"kms_key": ""},
        {"kms_key": "../sys"},
        {"kms_token": ""},
        {"kms_token_file": "/nonexistent/token"},
        {"kms_provider": "typo"},
        {"kms_provider": ""},
    ],
)
def test_a_wrong_configuration_fails_closed(vault_server, configure, bad):
    configure(**bad)
    with pytest.raises(SecretStoreUnavailable):
        kms.seal(SECRET, AAD)  # never falls back to the environment key
    assert not vault_server.calls


def test_the_environment_proxy_is_ignored(vault_server, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    kms.seal(SECRET, AAD)
    assert vault_server.calls == [("encrypt", "inproom")]


@pytest.mark.parametrize("status", [202, 500, 503])
def test_a_well_formed_body_with_an_error_status_is_not_used(vault_server, status):
    body = {"data": {"ciphertext": "vault:v1:AAAA"}}
    vault_server.fault = {"status": status, "body": body}
    with pytest.raises(SecretStoreUnavailable):
        kms.seal(SECRET, AAD)
