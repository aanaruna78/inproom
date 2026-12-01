"""INPROOM-243: a retried connection create is recognized by the whole token, not by its last characters."""

import hashlib
import uuid

import pytest

from app.connectors import vault
from app.connectors.keyring import Secret
from app.db import tenant_session
from app.idempotency import request_fingerprint
from app.modules import connections
from tests import test_connections_integration as helpers
from tests.fakes import jira as fj
from tests.fakes.github import FULL, VALID_TOKEN

env = helpers.env
pytestmark = pytest.mark.integration
SAME_END = "github_pat_11TWIN" + "0" * 60 + VALID_TOKEN[-4:]  # another valid token with the same ending


@pytest.fixture
def create(env):
    env.gh.add_token(SAME_END, "octo-twin", {1: dict(FULL)})

    def create(token, key="k-1", **kw):
        body = {"display_name": "GitHub", "token": token} | kw
        return env.client.post("/v1/connections", json=body, headers=env.h(**{"Idempotency-Key": key}))

    return create


def stored_token(env, cid):
    with tenant_session(env.tenant) as conn:
        return vault.load(conn, env.tenant, cid, "credential").reveal()


def test_another_token_with_the_same_ending_is_refused_and_stores_nothing(env, create):
    assert SAME_END[-4:] == VALID_TOKEN[-4:] and SAME_END != VALID_TOKEN
    first = create(VALID_TOKEN)
    assert first.status_code == 201, first.text
    again = create(SAME_END)
    assert (again.status_code, again.json()["code"]) == (422, "IDEMPOTENCY_KEY_REUSED")
    assert "Idempotent-Replayed" not in again.headers
    assert env.q("SELECT count(*) FROM source_connections WHERE tenant_id=:t") == 1
    assert stored_token(env, first.json()["id"]) == VALID_TOKEN


def test_the_refused_token_can_be_stored_with_its_own_key(env, create):
    create(VALID_TOKEN)
    create(SAME_END)
    other = create(SAME_END, key="k-2", display_name="Twin")
    assert other.status_code == 201 and stored_token(env, other.json()["id"]) == SAME_END


def test_an_identical_retry_still_replays(env, create):
    first, again = create(VALID_TOKEN), create(VALID_TOKEN)
    assert (first.status_code, again.status_code) == (201, 201) and first.json() == again.json()
    assert again.headers["Idempotent-Replayed"] == "true"
    assert env.q("SELECT count(*) FROM source_connections WHERE tenant_id=:t") == 1


def test_jira_tokens_are_told_apart_too(env, create, fake_jira):
    twin = "ATATT-TWIN-" + "0" * 40 + fj.VALID_TOKEN[-4:]
    fake_jira.users[twin] = fake_jira.users[fj.VALID_TOKEN]
    site = {"provider": "jira", "base_url": "https://acme.atlassian.net", "email": fj.EMAIL}
    assert create(fj.VALID_TOKEN, **site).status_code == 201
    assert create(twin, **site).json()["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_what_is_kept_is_keyed_and_holds_no_part_of_the_token(env, create):
    """A request hash computable from the token alone would let whoever reads it test guesses."""
    create(VALID_TOKEN)
    kept = env.q("SELECT string_agg(i::text, ' ') FROM idempotency_keys i WHERE tenant_id=:t")
    assert VALID_TOKEN not in kept
    sha = env.q("SELECT request_sha256 FROM idempotency_keys WHERE tenant_id=:t")
    identity = {
        "provider": "github",
        "display_name": "GitHub",
        "base_url": "https://api.github.com",
        "email": None,
    }
    plain = hashlib.sha256(VALID_TOKEN.encode()).hexdigest()
    for guess in (VALID_TOKEN, plain, "…" + VALID_TOKEN[-4:]):
        assert sha != request_fingerprint("POST", "/v1/connections", identity | {"credential": guess})


def test_the_kept_hash_differs_between_tenants():
    a, b = (connections._retry_identity(uuid.uuid4(), Secret(VALID_TOKEN)) for _ in range(2))
    assert a != b
