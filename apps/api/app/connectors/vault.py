"""Credential vault (INPROOM-108; envelope encryption by INPROOM-239): the rows of connection_secrets.

- Each secret is sealed by app.connectors.kms. Tenant, connection and purpose are bound as associated data, so
  a ciphertext copied to another row (or tenant) fails to decrypt.
- Rows without `wrapped_key` predate envelopes: encrypted directly with an environment key, still readable.
  `make rewrap-secrets` moves them to the configured KMS.
- Plaintext only ever lives in a `Secret`, whose str/repr are redacted, so it cannot slip into logs, audit
  payloads or error messages by accident.
"""

import logging
import uuid
from typing import Any

from sqlalchemy import Connection, delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import get_settings
from app.connectors import kms
from app.connectors.keyring import Secret, VaultError, decrypt, encrypt, keyring
from app.db_schema import connection_secrets

__all__ = ["Secret", "VaultError", "decrypt", "destroy", "encrypt", "keyring", "load", "renew", "store"]
log = logging.getLogger(__name__)


def _aad(tenant_id: uuid.UUID, connection_id: uuid.UUID, purpose: str) -> bytes:
    return f"inproom:{tenant_id}:{connection_id}:{purpose}".encode()


def _columns(sealed: kms.Sealed) -> dict[str, Any]:
    return {k: getattr(sealed, k) for k in ("kms_provider", "key_id", "wrapped_key", "nonce", "ciphertext")}


def _sealed(row: Any) -> kms.Sealed:
    return kms.Sealed(
        row["kms_provider"], row["key_id"], row["wrapped_key"], bytes(row["nonce"]), bytes(row["ciphertext"])
    )


def _open(row: Any, aad: bytes) -> Secret:
    if row["wrapped_key"] is None:  # before envelopes
        return decrypt(row["key_id"], bytes(row["nonce"]), bytes(row["ciphertext"]), aad)
    return kms.unseal(_sealed(row), aad)


def store(
    conn: Connection, tenant_id: uuid.UUID, connection_id: uuid.UUID, purpose: str, secret: Secret
) -> None:
    columns = _columns(kms.seal(secret, _aad(tenant_id, connection_id, purpose)))
    stmt = pg_insert(connection_secrets).values(
        tenant_id=tenant_id, connection_id=connection_id, purpose=purpose, **columns
    )
    conn.execute(stmt.on_conflict_do_update(index_elements=["connection_id", "purpose"], set_=columns))


def _row(conn: Connection, tenant_id: uuid.UUID, connection_id: uuid.UUID, purpose: str) -> Any:
    return (
        conn.execute(
            select(connection_secrets).where(
                connection_secrets.c.tenant_id == tenant_id,
                connection_secrets.c.connection_id == connection_id,
                connection_secrets.c.purpose == purpose,
            )
        )
        .mappings()
        .first()
    )


def _swap(conn: Connection, row: Any, sealed: kms.Sealed) -> bool:
    """Replace exactly the version that was read: a token stored or destroyed meanwhile wins."""
    c = connection_secrets.c
    return bool(
        conn.execute(
            update(connection_secrets)
            .where(
                c.tenant_id == row["tenant_id"],
                c.connection_id == row["connection_id"],
                c.purpose == row["purpose"],
                c.ciphertext == row["ciphertext"],
                c.wrapped_key.is_not_distinct_from(row["wrapped_key"]),
            )
            .values(**_columns(sealed))
        ).rowcount
    )


def load(conn: Connection, tenant_id: uuid.UUID, connection_id: uuid.UUID, purpose: str) -> Secret | None:
    row = _row(conn, tenant_id, connection_id, purpose)
    if row is None:
        return None
    aad = _aad(tenant_id, connection_id, purpose)
    try:
        secret = _open(row, aad)
    except VaultError as exc:
        from app import audit  # noqa: PLC0415 (import cycle)
        from app.sync.queue import system_principal  # noqa: PLC0415

        log.error("secret of connection %s (%s) cannot be decrypted", connection_id, purpose)
        audit.record_standalone(
            system_principal(tenant_id),
            "secret.open",
            "connection",
            str(connection_id),
            outcome="FAILED",
            reason=f"stored {purpose} cannot be decrypted: {exc}",
        )
        raise
    if get_settings().kms_provider == "env" and row["kms_provider"] in (None, "env"):
        if row["key_id"] != keyring()[0]:  # rotation on read; no KMS call is added to a read
            _swap(conn, row, kms.seal(secret, aad))
    return secret


def renew(session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID, purpose: str) -> str:
    """Move one row to the configured KMS and its newest key: "moved", "current" or "changed" (rotated or
    destroyed meanwhile, which wins). `session` opens a transaction; no lock is held during KMS calls."""
    with session() as conn:
        row = _row(conn, tenant_id, connection_id, purpose)
    if row is None:
        return "changed"
    aad = _aad(tenant_id, connection_id, purpose)
    if row["wrapped_key"] is None:
        new = kms.seal(_open(row, aad), aad)
        kms.unseal(new, aad)
    else:
        old = _sealed(row)
        new = kms.renew(old, aad)
        if new is old:
            return "current"
    with session() as conn:
        return "moved" if _swap(conn, row, new) else "changed"


def destroy(conn: Connection, tenant_id: uuid.UUID, connection_id: uuid.UUID) -> int:
    result = conn.execute(
        delete(connection_secrets).where(
            connection_secrets.c.tenant_id == tenant_id, connection_secrets.c.connection_id == connection_id
        )
    )
    return result.rowcount
