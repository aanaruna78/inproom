"""The credential broker (INPROOM-241 / story INPROOM-38): decides which key one attempt of a model call uses.

A project without grants uses the deployment's keys. A project with any grant runs only on models it was
granted a key for, and on `local` models that need no key: the deployment's key is never used for it. The
decision is made again before EVERY attempt, so a grant, rotation or revocation takes effect within a run. A
customer key is unwrapped for the attempt, goes only to the origin it belongs to, and is kept nowhere.
Failures here are the project's or the KMS's, not the provider's: they never fall back to another model.
"""

import logging
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from typing import Any, Literal

from sqlalchemy import Connection, func, select, update

from app import audit
from app.connectors import kms
from app.connectors.keyring import Secret, VaultError
from app.connectors.kms import SecretStoreUnavailable
from app.db_schema import model_key_grants, model_keys, projects
from app.models import gateway
from app.models.adapters import Anthropic, OpenAICompatible
from app.models.contract import (
    Adapter,
    Attempt,
    Completion,
    ModelCredentialInvalid,
    ModelKeyUnavailable,
    ModelPolicyDenied,
    ModelRef,
    ModelSecretUnavailable,
    ModelSecretUnreadable,
    ModelTimeout,
    Request,
)
from app.models.policy import Effective
from app.modules import model_capacity
from app.modules.model_keys import _sealed, aad, origin_of
from app.modules.model_policy import effective

log = logging.getLogger(__name__)
HttpAdapter = OpenAICompatible | Anthropic
Session = Callable[[], AbstractContextManager[Connection]]
KeyUse = Literal["customer", "deployment", "none", "unavailable"]
UNAVAILABLE = "The project's model key is revoked, or not granted for this model"


def load_grants(conn: Connection, project_id: uuid.UUID) -> dict[str, dict[str, Any]]:
    """The project's granted keys by model name."""
    g, k = model_key_grants.c, model_keys
    rows = conn.execute(
        select(g.model_name, k)
        .join(k, (k.c.tenant_id == g.tenant_id) & (k.c.id == g.key_id))
        .where(g.project_id == project_id)
    ).mappings()
    return {r["model_name"]: dict(r) for r in rows}


def key_use(adapter: HttpAdapter, grants: dict[str, dict[str, Any]]) -> KeyUse:
    if not grants:
        return "deployment" if adapter.keyed else "none"
    row = grants.get(adapter.ref.name)
    if row is None:
        return "none" if adapter.ref.location == "local" and not adapter.keyed else "unavailable"
    fits = (row["adapter"], row["origin"]) == (adapter.adapter, origin_of(adapter.base_url))
    return "customer" if row["status"] == "ACTIVE" and fits else "unavailable"


class Broker:
    """For one run. `used` and `redacted` describe its attempts, in order."""

    def __init__(self, session: Session, tenant_id: uuid.UUID, project_id: uuid.UUID, trace_id: str | None):
        self._session, self._tenant, self._project, self._trace = session, tenant_id, project_id, trace_id
        self._grants: dict[str, dict[str, Any]] = {}
        self.used: list[tuple[uuid.UUID, int] | None] = []
        self.sent: list[bool] = []  # per attempt: did a request leave? (INPROOM-256)
        self.redacted = 0

    def adapters(self, models: Sequence[HttpAdapter], policy: Effective | str) -> list[Adapter]:
        """The models this project may run on. Raises before anything is sent when none of them has a key."""
        with self._session() as conn:
            self._grants = load_grants(conn, self._project)
        mine = [m for m in models if not self._grants or self._may_run(m)]
        if self._grants and not any(
            key_use(m, self._grants) != "unavailable" for m in mine if gateway.allowed(policy, m.ref)
        ):
            raise ModelKeyUnavailable(UNAVAILABLE)
        return [_Brokered(self, m) for m in mine]

    def _may_run(self, m: HttpAdapter) -> bool:
        return m.ref.name in self._grants or key_use(m, self._grants) == "none"

    @property
    def customer(self) -> bool:
        return bool(self._grants)

    def key_of(self, attempt: Attempt) -> tuple[uuid.UUID, int] | None:
        # An attempt that could not be put on record never reached the broker. It always ends the run, so it
        # is the last one, and the numbering of the others holds (INPROOM-255).
        n = attempt.number - 1
        return self.used[n] if n < len(self.used) else None

    def was_sent(self, attempt: Attempt) -> bool:
        n = attempt.number - 1
        return self.sent[n] if n < len(self.sent) else False

    def complete(self, adapter: HttpAdapter, request: Request, timeout: float) -> Completion:
        deadline = time.monotonic() + timeout
        self.used.append(None)
        self.sent.append(False)
        with self._session() as conn:
            grants = load_grants(conn, self._project)
            project = conn.execute(select(projects).where(projects.c.id == self._project)).mappings().one()
            rule = effective(conn, self._tenant, project)
        if not gateway.allowed(rule, adapter.ref):  # changed during the run
            raise ModelPolicyDenied(gateway.denial([adapter], rule))
        use = key_use(adapter, grants)
        lost = self._grants and not grants  # a run on the project's key never continues on the deployment's
        if use == "unavailable" or lost:
            raise ModelKeyUnavailable(UNAVAILABLE)
        row = grants.get(adapter.ref.name)
        if use == "customer" and row is not None:
            self.used[-1] = (row["id"], row["version"])
            adapter = adapter.with_key(self._open(row).reveal())
            with self._session() as conn:  # unwrapping takes time: the key may be gone by now
                now = load_grants(conn, self._project).get(adapter.ref.name)
            if now is None or (now["id"], now["version"], now["status"]) != (
                row["id"],
                row["version"],
                "ACTIVE",
            ):
                raise ModelKeyUnavailable("The project's model key was changed during the call")
        request, found = adapter.redact(request)
        self.redacted = max(self.redacted, found)  # a repair sends the same text again
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ModelTimeout("The time allowed for this request has passed")
        rejected = sent = False
        try:
            with model_capacity.slot(adapter.ref, adapter.base_url, remaining):
                sent = self.sent[-1] = True
                return adapter.complete(request, remaining)
        except ModelCredentialInvalid:
            rejected = True
            if use != "customer":
                raise
            raise ModelCredentialInvalid("The model provider rejected the project's key") from None
        finally:
            if sent and use == "customer" and row is not None:
                self._touch(row, rejected)

    def _open(self, row: dict[str, Any]) -> Secret:
        try:
            return kms.unseal(_sealed(row), aad(self._tenant, row["id"], row["version"], row["origin"]))
        except SecretStoreUnavailable as exc:
            log.error("secret store unavailable: %s", exc)
            raise ModelSecretUnavailable("The secret store cannot be used now. Retry shortly", 30) from None
        except VaultError as exc:
            from app.sync.queue import system_principal  # noqa: PLC0415 (import cycle)

            log.error("model key %s cannot be decrypted", row["id"])
            audit.record_standalone(
                system_principal(self._tenant),
                "secret.open",
                "model_key",
                str(row["id"]),
                outcome="FAILED",
                trace_id=self._trace,
                reason=f"stored key cannot be decrypted: {exc}",
                project_id=self._project,
            )
            raise ModelSecretUnreadable(
                "The project's model key cannot be decrypted. Store it again"
            ) from None

    def _touch(self, row: dict[str, Any], rejected: bool) -> None:
        values = {"last_used_at": func.now()} | ({"last_rejected_at": func.now()} if rejected else {})
        k = model_keys.c
        try:
            with self._session() as conn:
                conn.execute(
                    update(model_keys).where(k.id == row["id"], k.version == row["version"]).values(**values)
                )
        except Exception:  # noqa: BLE001 - bookkeeping must not lose an answer that was paid for
            log.warning("could not record the use of model key %s", row["id"])


class _Brokered:
    def __init__(self, broker: Broker, adapter: HttpAdapter):
        self._broker, self._adapter = broker, adapter
        self.ref: ModelRef = adapter.ref

    def complete(self, request: Request, timeout: float) -> Completion:
        return self._broker.complete(self._adapter, request, timeout)
