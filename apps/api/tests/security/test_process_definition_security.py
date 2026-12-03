"""INPROOM-276 (story INPROOM-41 AC 6): another tenant's process definitions are never listed, read or pinned.
Role and route coverage: test_rbac_matrix.py and test_tenant_isolation.py."""

import uuid

import pytest

from tests import test_confluence_sources_integration as conf
from tests.auth_helpers import bearer
from tests.security.conftest import record
from tests.test_process_definitions_integration import publish, source
from tests.test_process_pins_integration import put

pytestmark = pytest.mark.integration
env = conf.env


def test_another_tenants_process_is_invisible_and_cannot_be_pinned(env, db_client, tokens):
    other = bearer(tokens.mint(tenant_id=uuid.uuid4(), user_id="eve", roles=["tenant_admin"]))
    assert publish(env, source(), headers=None).status_code == 201  # tenant A publishes acme-delivery@1

    listed = {p["key"] for p in db_client.get("/v1/process-definitions", headers=other).json()}
    assert listed == {"sdlc", "stlc"}  # only the built-ins
    r = db_client.get("/v1/process-definitions/acme-delivery/versions/1", headers=other)
    assert (r.status_code, r.json()["code"]) == (404, "PROCESS_NOT_FOUND")
    # B may publish the same key for itself: keys are per tenant
    mine = db_client.post(
        "/v1/process-definitions",
        json={"source": source(name="Eve's")},
        headers=other | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert mine.status_code == 201
    a_view = env.client.get("/v1/process-definitions/acme-delivery/versions/1", headers=env.h()).json()
    assert a_view["name"] == "Tiny"  # A still sees its own

    ws = db_client.post("/v1/workspaces", json={"slug": "eve", "name": "Eve"}, headers=other).json()
    created = db_client.post(
        f"/v1/workspaces/{ws['id']}/projects",
        json={"key": "EVE", "name": "Eve", "process_package": "acme-delivery@2"},
        headers=other,
    )
    assert (created.status_code, created.json()["code"]) == (422, "PROCESS_NOT_FOUND")
    record(
        "process definitions", "another tenant lists, reads, pins", "built-ins only; 404; 422", "as expected"
    )


def test_a_pin_to_a_version_only_another_tenant_has_is_refused(env, db_client, tokens):
    other = bearer(tokens.mint(tenant_id=uuid.uuid4(), user_id="eve", roles=["tenant_admin"]))
    r = db_client.post(
        "/v1/process-definitions",
        json={"source": source(key="eve-process")},
        headers=other | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert r.status_code == 201
    pinned = put(env, processes={"sdlc": 1, "stlc": 1, "eve-process": 1})
    assert (pinned.status_code, pinned.json()["code"]) == (422, "SETTINGS_INVALID")
