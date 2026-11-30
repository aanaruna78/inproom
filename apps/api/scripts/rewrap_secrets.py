"""`make rewrap-secrets`: move every stored secret to the configured KMS and its newest key (INPROOM-239).

Each row is replaced on its own, after the new version was read back, so it can be interrupted and repeated,
and run while the API and the worker are up. Prints counts and ids, never a value. Exit codes: 0 all current,
1 some rows could not be read (their ids are printed), 2 the KMS is unavailable (run it again).
"""

import sys
import uuid
from collections import Counter
from functools import partial

from sqlalchemy import select, text

from app.connectors import vault
from app.connectors.keyring import VaultError
from app.connectors.kms import SecretStoreUnavailable
from app.db import get_engine, tenant_session
from app.db_schema import APP_ROLE, connection_secrets, model_keys
from app.modules.model_keys import renew as renew_model_key


def tenants() -> list[uuid.UUID]:
    with get_engine().begin() as conn:
        conn.execute(text(f"SET LOCAL ROLE {APP_ROLE}"))
        return sorted(conn.execute(text("SELECT secret_tenants()")).scalars())


def rewrap(ids: list[uuid.UUID]) -> Counter:
    counts: Counter = Counter()
    for tenant in ids:
        c = connection_secrets.c
        with tenant_session(tenant) as conn:
            rows = conn.execute(select(c.connection_id, c.purpose).order_by(c.connection_id, c.purpose)).all()
            keys = conn.execute(select(model_keys.c.id).order_by(model_keys.c.id)).scalars().all()
        session = partial(tenant_session, tenant)
        work = [(f"connection {i} {p}", partial(vault.renew, session, tenant, i, p)) for i, p in rows]
        work += [(f"model key {i}", partial(renew_model_key, session, tenant, i)) for i in keys]
        for what, renew in work:
            try:
                counts[renew()] += 1
            except VaultError as exc:
                counts["unreadable"] += 1
                print(f"unreadable: tenant {tenant} {what}: {exc}", file=sys.stderr)
            except SecretStoreUnavailable as exc:
                print(f"stopped, run it again: {exc}", file=sys.stderr)
                counts["stopped"] += 1
                return counts
    return counts


def main() -> int:
    counts = rewrap(tenants())
    print("secrets: " + (", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "none"))
    return 2 if counts["stopped"] else 1 if counts["unreadable"] else 0


if __name__ == "__main__":
    sys.exit(main())
