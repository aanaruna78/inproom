"""Model keys for suites that are not about them (INPROOM-240)."""

import uuid

from sqlalchemy import insert

from app.auth import Principal
from app.connectors.keyring import Secret
from app.db import tenant_session
from app.db_schema import model_keys
from app.modules.model_keys import _hash, _seal

KEY_BODY = {
    "adapter": "openai-compatible",
    "base_url": "https://api.openai.com/v1",
    "key": "sk-canary-suite-key-0001",
}


def seed_key(tenant: uuid.UUID, **values) -> uuid.UUID:
    key_id, origin = uuid.uuid4(), values.get("origin", "https://api.openai.com")
    principal, secret = Principal(user_id="seed", tenant_id=tenant), Secret(KEY_BODY["key"])
    row = {
        "id": key_id,
        "tenant_id": tenant,
        "name": f"key-{key_id.hex[:8]}",
        "adapter": "openai-compatible",
        "base_url": f"{origin}/v1",
        "origin": origin,
        "status": "ACTIVE",
        "verified": True,
        "key_hash": _hash(principal, secret),
        "created_by": "seed",
    }
    with tenant_session(tenant) as conn:
        conn.execute(
            insert(model_keys).values(**(row | values), **_seal(principal, key_id, 1, origin, secret))
        )
    return key_id
