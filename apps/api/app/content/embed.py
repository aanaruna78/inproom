"""The embed job (INPROOM-204 / story INPROOM-32): one vector per chunk of visible current content, per model.

Queued per project (coalesced) whenever the derive job projects new chunks, and by a reindex. Each run:
1. selects distinct chunks (by sha256) of visible current revisions that have no vector for the active model
   and no recorded permanent failure for it, at most JOB_LIMIT;
2. embeds them in provider batches and commits each batch on its own: `ON CONFLICT DO NOTHING` on (tenant,
   model, sha256), so a retried or concurrent run never duplicates and progress survives an outage;
3. requeues itself while work remains.
The project's model policy is read before every call to the embedder: a `local_only` project sends nothing to
a cloud one, also when the policy changes during a run (INPROOM-238).
So is its key (INPROOM-267): a project with its own model keys is embedded on the key granted for the
embedding model, or on-site, never on the deployment's key (app.modules.embedding_keys). Without a usable key
the run stops and nothing is sent; a grant change or a rotation queues it again. The key is decided for every
request, a single-input retry too, and each vector records the key of its own request (INPROOM-269).
Rate limits and outages propagate to the worker (retry with backoff; nothing recorded against the chunks). A
rejected batch is retried one input at a time to isolate the offending chunk, which is recorded in
chunk_embedding_failures with the provider's reason; the rest are embedded.
"""

import logging
import re
import uuid
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Connection, and_, delete, exists, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.content.embeddings import (
    Embedder,
    EmbeddingRejected,
    EmbeddingUnavailable,
    embedder_allowed,
    get_embedder,
    to_pgvector,
)
from app.content.visibility import visible
from app.db import get_engine, tenant_session
from app.db_schema import (
    chunk_embedding_failures,
    chunk_embeddings,
    knowledge_chunks,
    projects,
    source_objects,
    sync_jobs,
)
from app.sync import queue
from app.sync.worker import JobContext, SkipJob, handler

log = logging.getLogger(__name__)
JOB_LIMIT = 512
_INDEXED: set[tuple[str, int]] = set()
_SAFE_MODEL = re.compile(r"^[A-Za-z0-9._:/-]{1,200}$")


def queue_embed(conn: Connection, tenant: uuid.UUID, project_id: uuid.UUID, reason: str = "schedule") -> None:
    queue.enqueue(conn, tenant, project_id, "embed", project_id, reason)


def ensure_index(model: str, dimensions: int) -> bool:
    """Create the model's partial HNSW cosine index if missing (idempotent, once per process). Needs the
    table owner: where the runtime login is not the owner, the index is created at deploy time instead
    (docs/operations/vector-index.md) and search still works meanwhile by exact scan."""
    key = (model, dimensions)
    if key in _INDEXED:
        return True
    if not _SAFE_MODEL.match(model) or not 1 <= dimensions <= 2000:
        log.warning("embedding model %r / %s dimensions cannot be indexed by HNSW", model, dimensions)
        return False
    name = "ix_chunk_embeddings_" + re.sub(r"[^a-z0-9]+", "_", model.lower()).strip("_")[:40]
    statement = (
        f'CREATE INDEX IF NOT EXISTS "{name}" ON chunk_embeddings '
        f"USING hnsw ((embedding::vector({dimensions})) vector_cosine_ops) WHERE model = '{model}'"
    )
    try:
        with get_engine().begin() as conn:
            conn.execute(text(statement))
    except Exception:  # noqa: BLE001 - an index is an optimisation; search falls back to an exact scan
        log.warning(
            "could not create the vector index for %s (create it at deploy time)", model, exc_info=True
        )
        return False
    _INDEXED.add(key)
    return True


def embedded_text(context: str, body: str) -> str:
    """Exactly what chunk sha256 covers (app.content.chunking._chunk)."""
    return f"{context}\n\n{body}" if context else body


def pending(conn: Connection, project_id: uuid.UUID, model: str, limit: int) -> list[dict[str, Any]]:
    k, o, e, f = knowledge_chunks, source_objects, chunk_embeddings, chunk_embedding_failures
    stmt = (
        select(k.c.sha256, k.c.context, k.c.text)
        .distinct(k.c.sha256)
        .join(o, and_(o.c.id == k.c.object_id, o.c.current_revision_id == k.c.revision_id))
        .where(
            k.c.project_id == project_id,
            visible(conn, project_id),
            ~exists().where(e.c.tenant_id == k.c.tenant_id, e.c.model == model, e.c.sha256 == k.c.sha256),
            ~exists().where(f.c.project_id == k.c.project_id, f.c.model == model, f.c.sha256 == k.c.sha256),
        )
        .order_by(k.c.sha256)
        .limit(limit)
    )
    return [dict(r) for r in conn.execute(stmt).mappings()]


def _store(
    tenant: uuid.UUID,
    embedder: Embedder,
    items: list[dict],
    vectors: list[list[float]],
    key: tuple[uuid.UUID, int] | None = None,
) -> int:
    key_id, key_version = key or (None, None)
    with tenant_session(tenant) as conn:
        inserted = 0
        for item, vector in zip(items, vectors, strict=True):
            inserted += conn.execute(
                text(
                    "INSERT INTO chunk_embeddings "
                    "(tenant_id, model, model_version, dimensions, sha256, embedding, key_id, key_version) "
                    "VALUES (:t, :m, :v, :d, :s, CAST(:e AS vector), :k, :kv) "
                    "ON CONFLICT (tenant_id, model, sha256) DO NOTHING"
                ),
                {
                    "t": tenant,
                    "m": embedder.model,
                    "v": embedder.version,
                    "d": embedder.dimensions,
                    "s": item["sha256"],
                    "e": to_pgvector(vector),
                    "k": key_id,
                    "kv": key_version,
                },
            ).rowcount
        conn.execute(
            delete(chunk_embedding_failures).where(
                chunk_embedding_failures.c.model == embedder.model,
                chunk_embedding_failures.c.sha256.in_([i["sha256"] for i in items]),
            )
        )
    return inserted


def _reject(tenant, project_id, model: str, item: dict, exc: EmbeddingRejected) -> None:
    f = chunk_embedding_failures
    with tenant_session(tenant) as conn:
        conn.execute(
            pg_insert(f)
            .values(
                tenant_id=tenant,
                project_id=project_id,
                model=model,
                sha256=item["sha256"],
                code=exc.code,
                detail=str(exc)[:500],
            )
            .on_conflict_do_update(
                constraint="uq_chunk_embedding_failures_key",
                set_={"attempts": f.c.attempts + 1, "detail": str(exc)[:500], "last_at": func.now()},
            )
        )


class _PolicyStop(Exception):  # noqa: N818 - a control-flow signal
    pass


class _KeyStop(Exception):  # noqa: N818 - a control-flow signal: no usable key for the embedding model
    pass


def stopped_on_key(conn: Connection, project_id: uuid.UUID) -> str | None:
    """Why the project's latest embed run stopped on its key (rejected by the provider, unreadable), or None.
    A newer run queued by a grant change or a rotation clears it (INPROOM-270)."""
    j = sync_jobs.c
    row = conn.execute(
        select(j.status, j.result)
        .where(j.source_kind == "embed", j.source_id == project_id)
        .order_by(j.created_at.desc(), j.id.desc())
        .limit(1)
    ).first()
    if row is None or row.status != "SUCCEEDED" or (row.result or {}).get("stopped") != "key":
        return None
    return row.result.get("reason") or "The project's key for the embedding model could not be used"


def key_paused(tenant: uuid.UUID, project_id: uuid.UUID) -> str | None:
    """Why the project's own key does not let it reach the embedder now, or None (INPROOM-267)."""
    from app.modules.embedding_keys import choose  # noqa: PLC0415 (import cycle)

    with tenant_session(tenant) as conn:
        return choose(conn, project_id).reason


def allowed(tenant: uuid.UUID, project_id: uuid.UUID) -> bool:
    """Read now: the project's policy may change while a job runs (INPROOM-238)."""
    from app.modules.model_policy import effective  # noqa: PLC0415 (import cycle)

    with tenant_session(tenant) as conn:
        project = conn.execute(select(projects).where(projects.c.id == project_id)).mappings().first()
        if project is None:
            return False
        return embedder_allowed(effective(conn, tenant, project))


def _check_policy(tenant: uuid.UUID, project_id: uuid.UUID) -> None:
    if not allowed(tenant, project_id):
        raise _PolicyStop


def run(tenant: uuid.UUID, project_id: uuid.UUID, embedder: Embedder) -> dict[str, Any]:
    with tenant_session(tenant) as conn:
        items = pending(conn, project_id, embedder.model, JOB_LIMIT + 1)
    more, items = len(items) > JOB_LIMIT, items[:JOB_LIMIT]
    counts: dict[str, Any] = {"model": embedder.model, "embedded": 0, "failed": 0}
    if items:
        ensure_index(embedder.model, embedder.dimensions)

    def send(texts: list[str]) -> tuple[list[list[float]], tuple[uuid.UUID, int] | None]:
        """One request to the provider, on the policy and key decided for that request (INPROOM-269): a
        single-input retry after a rejected batch decides again, so it never uses a withdrawn or old key."""
        _check_policy(tenant, project_id)
        with _keyed(tenant, project_id, embedder) as (keyed, key):
            return keyed.embed(texts, "document"), key

    try:
        for start in range(0, len(items), embedder.batch_size):
            batch = items[start : start + embedder.batch_size]
            texts = [embedded_text(i["context"], i["text"]) for i in batch]
            try:
                vectors, key = send(texts)
                counts["embedded"] += _store(tenant, embedder, batch, vectors, key)
            except EmbeddingRejected:
                for item, single in zip(batch, texts, strict=True):  # isolate the input it rejects
                    try:
                        vectors, key = send([single])
                        counts["embedded"] += _store(tenant, embedder, [item], vectors, key)
                    except EmbeddingRejected as exc:
                        _reject(tenant, project_id, embedder.model, item, exc)
                        counts["failed"] += 1
    except _PolicyStop:
        counts["stopped"], more = "policy", False
    except _KeyStop as exc:
        counts["stopped"], counts["reason"], more = "key", str(exc), False
    counts["more"] = more
    return counts


@contextmanager
def _keyed(tenant: uuid.UUID, project_id: uuid.UUID, embedder: Embedder):
    """The embedder on the project's key for one batch. No usable key stops the run; the secret store being
    down is an outage, retried by the worker."""
    from app.models.contract import ModelError, ModelSecretUnavailable  # noqa: PLC0415 (import cycle)
    from app.modules.embedding_keys import embedder_for  # noqa: PLC0415

    try:
        with embedder_for(tenant, project_id, base=embedder) as (keyed, choice):
            yield keyed, choice.key
    except ModelSecretUnavailable as exc:
        raise EmbeddingUnavailable(exc.detail) from None
    except ModelError as exc:  # revoked, not granted, rejected by the provider, unreadable
        raise _KeyStop(exc.detail) from None


@handler("embed")
def embed(ctx: JobContext) -> dict[str, Any]:
    tenant, project_id = ctx.tenant, ctx.job["project_id"]
    with tenant_session(tenant) as conn:
        status = conn.execute(select(projects.c.status).where(projects.c.id == project_id)).scalar()
    if status in (None, "ARCHIVED"):
        raise SkipJob("project is archived or gone")
    if not allowed(tenant, project_id):
        raise SkipJob("the project's model policy does not allow the configured embedder")
    if reason := key_paused(tenant, project_id):
        raise SkipJob(reason)
    result = run(tenant, project_id, get_embedder())  # outages and rate limits: the worker retries
    with tenant_session(tenant) as conn:
        if result["more"]:
            queue_embed(conn, tenant, project_id, ctx.job["reason"])
        queue.succeed(conn, ctx.job, result)
    return result
