"""Which key the embedder uses for a project (INPROOM-266 / story INPROOM-249).

The credential broker's rule (INPROOM-241), applied to the deployment's one embedder:
- the built-in embedder sends nothing anywhere: always allowed, with no key;
- a project without grants uses the deployment's key, as before;
- a project granted a key for the embedding model uses that key, to that provider address only. A revoked key,
  or one for another address, makes the embedder unavailable: it never falls back to the deployment's key;
- otherwise, a project with grants may use an on-site embedder (`embedding_location=local`), which is the
  operator's own server, not a provider account; a cloud embedder is unavailable to it.

The decision is made again for every call (a query, or one batch of the embed job), so a grant, rotation or
revocation takes effect at once. The customer key is unwrapped for that call and kept nowhere. Vectors stay
shared within the tenant: they depend only on the model and the text.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection

from app.config import get_settings
from app.content import embeddings
from app.content.embeddings import Embedder, EmbeddingCredentialInvalid, Purpose
from app.db import tenant_session
from app.models.contract import ModelCredentialInvalid, ModelKeyUnavailable
from app.modules.model_broker import Broker, KeyUse, load_grants
from app.modules.model_keys import origin_of

UNAVAILABLE = (
    "The project uses its own model keys, and none is granted for the embedding model: nothing is sent to "
    "the deployment's cloud embedder for it"
)
REVOKED = "The project's key for the embedding model is revoked, or belongs to another provider address"
ADAPTER = "openai-compatible"


@dataclass(frozen=True)
class Choice:
    use: KeyUse
    row: dict[str, Any] | None = None
    reason: str | None = None  # why the embedder is unavailable

    @property
    def key(self) -> tuple[uuid.UUID, int] | None:
        return (self.row["id"], self.row["version"]) if self.use == "customer" and self.row else None


def decide(grants: dict[str, dict[str, Any]]) -> Choice:
    """Pure: the key use of the configured embedder for a project with these grants."""
    s = get_settings()
    if s.embedding_provider == "local":
        return Choice("none")
    row = grants.get(s.embedding_model)
    if row is not None:
        fits = (row["adapter"], row["origin"]) == (ADAPTER, origin_of(s.embedding_base_url or ""))
        if row["status"] == "ACTIVE" and fits:
            return Choice("customer", row)
        return Choice("unavailable", reason=REVOKED)
    if grants and s.embedding_location != "local":
        return Choice("unavailable", reason=UNAVAILABLE)
    return Choice("deployment" if s.embedding_api_key else "none")


def choose(conn: Connection, project_id: uuid.UUID) -> Choice:
    return decide(load_grants(conn, project_id))


@contextmanager
def embedder_for(
    tenant: uuid.UUID, project_id: uuid.UUID, trace_id: str | None = None, base: Embedder | None = None
) -> Iterator[tuple[Embedder, Choice]]:
    """The project's embedder for one call. Raises ModelKeyUnavailable (nothing sent), or the KMS's errors
    (SECRET_STORE_UNAVAILABLE, retryable; SECRET_INTEGRITY). A customer key rejected by the provider becomes
    MODEL_CREDENTIAL_INVALID and marks the key rejected; its use is recorded on the key either way."""
    with tenant_session(tenant) as conn:
        choice = choose(conn, project_id)
    if choice.use == "unavailable":
        raise ModelKeyUnavailable(choice.reason or UNAVAILABLE)
    embedder = base or embeddings.get_embedder()  # looked up per call: tests replace it
    if choice.use != "customer" or choice.row is None:
        yield embedder, choice
        return
    row = choice.row
    broker = Broker(lambda: tenant_session(tenant), tenant, project_id, trace_id)
    keyed = embedder.with_key(broker._open(row).reveal())  # type: ignore[attr-defined]
    try:
        with tenant_session(tenant) as conn:  # unwrapping takes time: the key may be gone by now
            now = choose(conn, project_id)
        if now.key != choice.key:
            raise ModelKeyUnavailable("The project's key for the embedding model was changed during the call")
        rejected = False
        try:
            yield keyed, choice
        except EmbeddingCredentialInvalid:
            rejected = True
            raise ModelCredentialInvalid("The embedding provider rejected the project's key") from None
        finally:
            broker._touch(row, rejected)
    finally:
        keyed.close()


def embed(
    tenant: uuid.UUID, project_id: uuid.UUID, texts: list[str], purpose: Purpose, trace_id: str | None = None
) -> tuple[Embedder, list[list[float]], Choice]:
    """Embed `texts` for the project, on the key the rule gives it."""
    with embedder_for(tenant, project_id, trace_id) as (embedder, choice):
        return embedder, embedder.embed(texts, purpose), choice
