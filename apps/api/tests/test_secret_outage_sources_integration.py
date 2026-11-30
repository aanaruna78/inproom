"""INPROOM-239: a KMS outage after a deselect has been committed does not turn it into an error."""

import pytest
from sqlalchemy import text

from app.db import get_engine
from tests import test_connections_integration as helpers
from tests import test_kms

env = helpers.env
connected = helpers.connected
configure = test_kms.configure
vault_server = test_kms.vault_server
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("trouble", ["outage", "unreadable"])
def test_deselecting_a_repository_does_not_fail_on_webhook_cleanup(vault_server, connected, trouble):
    e = connected
    assert e.select("1").status_code in (200, 201)
    with get_engine().begin() as conn:
        conn.execute(
            text("UPDATE project_repositories SET webhook_id='77' WHERE tenant_id=:t"), {"t": e.tenant}
        )
        if trouble == "unreadable":
            conn.execute(
                text("UPDATE connection_secrets SET ciphertext='\\x00' WHERE tenant_id=:t"), {"t": e.tenant}
            )
    if trouble == "outage":
        vault_server.fault = {"status": 503}
    vault_server.calls.clear()
    url = f"/v1/projects/{e.pid}/sources/repositories/{e.cid}/1"
    assert e.client.delete(url, headers=e.h()).status_code == 204
    assert vault_server.calls  # the cleanup did try
    assert e.q("SELECT count(*) FROM project_repositories WHERE tenant_id=:t") == 0
