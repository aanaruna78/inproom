"""INPROOM-242 (story INPROOM-38 AC 1, 6, 8): model keys leak nowhere, and every KMS fault is safe."""

import base64
import json
import logging
import time
import uuid

import pytest
from sqlalchemy import text

from app.db_schema import TENANT_SCOPED_TABLES
from app.modules import models as models_module
from tests import test_confluence_sources_integration as conf
from tests import test_kms
from tests import test_model_api_integration as api
from tests import test_model_broker_integration as broker
from tests.fakes.models import FakeOpenAI
from tests.fakes.vault import FakeVault
from tests.security.conftest import record
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration
env, e, fake, pair = conf.env, api.e, api.fake, api.pair
configure, vault_server = test_kms.configure, test_kms.vault_server
ask, answer, both = api.ask, api.answer, api.both
# none has a shape the INPROOM-35 scrubber knows: what is found here was not merely scrubbed elsewhere
FIRST, SECOND, BAD = "zqCANARYfirst" + "a" * 20, "zqCANARYsecond" + "b" * 20, "zqCANARYbad" + "c" * 20
SHORT = "zqSHRT"


def forms(value):
    raw = value.encode()
    return {value, raw.hex(), base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode()}


def call(e, seen, method, path, **kw):
    h = e.h() | {"Idempotency-Key": uuid.uuid4().hex, "If-Match": kw.pop("match", '"1"')}
    r = e.client.request(method, path, headers=h, **kw)
    seen.append(r)
    return r


@both
def test_no_key_leaks_anywhere(vault_server, e, fake, owner_engine, caplog):
    """Drive every route and failure, then search every response, table, log line and model request."""
    caplog.set_level(logging.DEBUG)
    seen, base = [], "/v1/model-keys"
    fake.models = {}
    fake.accepts = lambda headers: BAD not in str(headers)
    body = {"name": "A", "adapter": fake.ADAPTER, "base_url": fake.origin + "/v1", "key": FIRST}
    for wrong in (
        {"key": BAD},  # rejected by the provider
        {"key": SHORT},  # too short
        {"key": FIRST + " x"},  # not a usable header
        {"key": [FIRST]},  # not a string
        {"base_url": f"https://{FIRST}.example.com"},  # pasted into the wrong field
        {"unknown": FIRST},
    ):
        assert call(e, seen, "POST", base, json=body | wrong).status_code == 422
    call(e, seen, "POST", base, content=b'{"key": "' + FIRST.encode())  # not JSON
    kid = call(e, seen, "POST", base, json=body).json()["id"]
    call(e, seen, "POST", base, json=body)  # the name is taken
    grants = f"{base}/{kid}/grants/{e.pid}"
    for models in (["m0"], ["nope"]):
        call(e, seen, "PUT", grants, json={"models": models})
    for scenario in (
        answer(1),
        {"status": 401, "raw": FIRST.encode()},
        {"status": 400, "raw": json.dumps({"error": {"message": FIRST, "code": FIRST}}).encode()},
        {"status": 429, "headers": {"Retry-After": FIRST}, "raw": FIRST.encode()},
        {"status": 500, "raw": FIRST.encode()},
        {"raw": FIRST.encode()},
        {"text": "not json " + FIRST},
        {"text": json.dumps({"status": FIRST, "answer": FIRST, "citations": [FIRST]})},
        {"finish": "refusal"},
        {"finish": "length"},
        {"drop": True},
    ):
        fake.script[:] = [scenario]
        seen.append(ask(e))
    seen.append(ask(e, f"Which quicksilver queue? {FIRST}"))
    call(e, seen, "PUT", f"{base}/{kid}/secret", json={"key": BAD})
    call(e, seen, "PUT", f"{base}/{kid}/secret", json={"key": SECOND})
    fake.script[:] = [answer(1)]
    seen.append(ask(e))
    for fault in test_kms.FAULTS:
        if fault in ("slow", "huge"):
            continue
        vault_server.fault = test_kms.FAULTS[fault]
        seen.append(ask(e))
        call(e, seen, "POST", base, json=body | {"name": fault})
    vault_server.fault = {}
    for path in (base, f"{base}/{kid}", f"/v1/projects/{e.pid}/models", f"/v1/projects/{e.pid}/models/calls"):
        call(e, seen, "GET", path)
    call(e, seen, "POST", f"/v1/projects/{e.pid}/memory/snapshots", json={"reason": "leak scan"})
    for path in ("", "/1"):
        call(e, seen, "GET", f"/v1/projects/{e.pid}/memory/snapshots{path}")
    call(e, seen, "POST", f"{base}/{kid}/revoke")
    call(e, seen, "DELETE", grants)
    assert {r.status_code for r in seen} >= {200, 201, 204, 409, 422, 502, 503}

    canaries = {f for v in (FIRST, SECOND, BAD, SHORT) for f in forms(v)}
    secret = {*canaries, FakeVault.TOKEN, FakeOpenAI.KEY}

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
    for _, headers, sent in fake.requests:
        clean("a model request body", json.dumps(sent))
        carrying = [k for k, v in headers.items() if any(c in v for c in (FIRST, SECOND, BAD))]
        assert [k.lower() for k in carrying] in ([], ["x-api-key"], ["authorization"])
    record("all model key routes", "key leak scan", "none found", "none found")


@pytest.fixture
def granted(e, fake):
    e.kid = broker.store(e, fake, FIRST)
    broker.grant(e, e.kid, "m0")
    return e


@both
@pytest.mark.parametrize("whose", ["customer", "deployment"])
def test_a_provider_that_echoes_the_key_cannot_make_us_return_or_keep_it(
    e, fake, whose, owner_engine, caplog
):
    """It knows the key, and so does any proxy in front of it."""
    if whose == "customer":
        broker.grant(e, broker.store(e, fake, FIRST), "m0")
    key = FIRST if whose == "customer" else FakeOpenAI.KEY
    said = answer(1, says=f"the key is {key}")
    top = {"model": f"m-{key}", "id": f"id-{key}"}
    fake.script[:] = [said | {"top": top, "headers": {fake.REQUEST_ID: f"req-{key}"}}]
    r = ask(e)
    assert r.status_code == 200 and "[REDACTED:MODEL_KEY]" in r.json()["answer"]
    with owner_engine.connect() as conn:
        kept = conn.execute(
            text(
                "SELECT (SELECT string_agg(m::text, ' ') FROM model_calls m WHERE tenant_id=:t) || "
                "(SELECT string_agg(i::text, ' ') FROM idempotency_keys i WHERE tenant_id=:t)"
            ),
            {"t": e.tenant},
        ).scalar()
    assert "REDACTED" in kept
    for where in (r.text, kept, caplog.text):
        assert key not in where
    ledger = e.client.get(f"/v1/projects/{e.pid}/models/calls", headers=e.h()).json()["items"][0]
    assert ledger["model_reported"] == "m-[REDACTED:MODEL_KEY]"
    assert ledger["provider_request_id"] == "req-[REDACTED:MODEL_KEY]"


def test_a_key_cut_by_a_length_limit_is_not_kept_in_part(granted, fake, owner_engine):
    """Ids are cut at 200 characters: redacting after the cut would leave the first half of a key."""
    fake.script[:] = [answer(1) | {"headers": {fake.REQUEST_ID: "x" * 190 + FIRST}}]
    assert ask(granted).status_code == 200
    [row] = api.rows(granted, owner_engine)
    assert "zqCANARY" not in row["provider_request_id"]


def test_an_escaped_echo_is_removed_too(e, fake):
    odd = 'zq"CANARY\\escaped'
    broker.grant(e, broker.store(e, fake, odd), "m0")
    fake.script[:] = [answer(1, says=f"it is {odd}")]
    r = ask(e)
    assert r.status_code == 200 and r.json()["answer"] == "it is [REDACTED:MODEL_KEY]"


def test_an_echoed_key_is_not_sent_back_in_a_repair(granted, fake):
    fake.script[:] = [{"text": f"not json {FIRST}"}, answer(1)]
    assert ask(granted).status_code == 200
    assert FIRST not in json.dumps([body for _, _, body in fake.requests])


# ---------------------------------------------------------------- KMS faults, through the API


def test_every_kms_fault_is_safe_and_service_resumes_by_itself(vault_server, granted, fake):
    fake.script[:] = [answer(1)]
    for n, (name, fault) in enumerate(test_kms.FAULTS.items(), start=1):
        vault_server.fault = fault
        sent, started = len(fake.requests), time.monotonic()
        r = ask(granted, key=name)
        assert (r.status_code, r.json()["code"]) == (503, "SECRET_STORE_UNAVAILABLE"), name
        assert r.json()["retryable"] and r.headers["Retry-After"] and time.monotonic() - started < 4, name
        assert len(fake.requests) == sent, name  # nothing reached the provider
        vault_server.fault = {}
        assert ask(granted, key=name).status_code == 200, name
        assert broker.keys_sent(fake) == [FIRST] * n, name


def test_a_lost_kms_token_is_safe_and_a_new_one_is_picked_up(
    vault_server, granted, fake, configure, tmp_path
):
    path = tmp_path / "token"
    path.write_text("expired")
    configure(kms_token_file=str(path))
    fake.script[:] = [answer(1)]
    assert ask(granted).json()["code"] == "SECRET_STORE_UNAVAILABLE"
    assert broker.keys_sent(fake) == []
    path.write_text(FakeVault.TOKEN)
    assert ask(granted).status_code == 200


def test_stored_ciphertext_is_not_logged_either(vault_server, granted, fake, caplog):
    caplog.set_level(logging.DEBUG)
    fake.script[:] = [answer(1)]
    assert ask(granted).status_code == 200
    vault_server.fault = {"status": 503}
    assert ask(granted).json()["code"] == "SECRET_STORE_UNAVAILABLE"
    row = broker.key_row(granted, granted.kid)
    wrapped = row["wrapped_key"].rsplit(":", 1)[1]
    assert wrapped not in caplog.text
    for value in (row["ciphertext"], row["nonce"]):
        assert repr(bytes(value)) not in caplog.text and bytes(value).hex() not in caplog.text


def test_a_transit_rotation_goes_unnoticed_by_calls(vault_server, granted, fake):
    from scripts import rewrap_secrets

    fake.script[:] = [answer(1)]
    vault_server.rotate()
    assert ask(granted).status_code == 200
    assert rewrap_secrets.rewrap([granted.tenant])["moved"] == 1
    assert ask(granted).status_code == 200
    assert broker.keys_sent(fake) == [FIRST, FIRST]


# ---------------------------------------------------------------- access and telemetry


@pytest.mark.parametrize("role", ["project_admin", "developer", "viewer"])
def test_members_see_that_a_key_is_used_but_nothing_about_it(granted, fake, role):
    r = granted.client.get(f"/v1/projects/{granted.pid}/models", headers=member(granted, "mo", role))
    assert [m["key"] for m in r.json()["models"]] == ["customer"]
    assert granted.kid not in r.text and FIRST not in r.text


def test_another_tenants_key_cannot_be_granted_or_used(granted, fake, owner_engine):
    """Even a grant row forged across tenants is refused by the database."""
    other = uuid.uuid4()
    with owner_engine.begin() as conn:
        conn.execute(text("INSERT INTO tenants (id, name) VALUES (:t, 'o')"), {"t": other})
        with pytest.raises(Exception, match="fk_model_key_grants"):
            conn.execute(
                text(
                    "INSERT INTO model_key_grants (tenant_id, project_id, model_name, key_id, granted_by) "
                    "VALUES (:t, :p, 'm1', :k, 'x')"
                ),
                {"t": other, "p": granted.pid, "k": granted.kid},
            )


def test_the_run_log_line_names_the_key_and_version_only(granted, fake, caplog):
    caplog.set_level(logging.INFO, logger=models_module.log.name)
    fake.script[:] = [{"text": "not json"}, answer(1)]
    assert ask(granted).status_code == 200
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("model task")]
    summary = json.loads(line[line.index("{") :])
    assert summary["keys"] == [f"{granted.kid}:1", f"{granted.kid}:1"]


def test_the_run_log_line_has_no_key_without_a_grant(e, fake, caplog):
    caplog.set_level(logging.INFO, logger=models_module.log.name)
    fake.script[:] = [answer(1)]
    assert ask(e).status_code == 200
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("model task")]
    assert json.loads(line[line.index("{") :])["keys"] == [None]
