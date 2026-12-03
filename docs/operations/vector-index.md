# Chunks, embeddings and the vector index (INPROOM-32)

INPROOM splits every document, Confluence page, Jira issue and source file into **citable chunks**, embeds each chunk with the configured model, and answers **semantic search** over them. Only content the project may see is ever returned.

Chunks and vectors are **projections** of the content store (ADR-002). They can be rebuilt at any time, and they are deleted with the content.

## Pipeline

1. **Chunking (`chunks@1`).** This is a pure producer: the same input always gives the same chunks.
   - **Documents** (uploads, Confluence, Jira) are chunked from their READY `parse@2` output, along sections:
     - each chunk carries the heading path as context;
     - about 400 tokens per chunk, with about 15% sentence overlap;
     - a table stays whole when it fits; otherwise it is split by rows, with the header repeated.
   - **Source files** are chunked along their `symbols@1` definitions. A large class is split into its methods, and module code becomes line windows.
   - Every chunk has a **citation** `{kind, source_id, external_id, seq, anchor}`, which resolves through `POST /provenance/resolve`.
   - If a document's parse failed, its chunks are `UPSTREAM_FAILED`. The parse failure is the one to fix (see the parse failures list).
2. **Projection.** READY chunk outputs become rows in `knowledge_chunks`, in the same transaction. Rows leave when their derivative does: superseded, invalidated or purged.
3. **Embedding.**
   - The derive job queues one **embed** job per project, coalesced.
   - The job embeds each distinct chunk text of **visible current** content that has no vector for the active model.
   - Vectors are keyed by **(tenant, model, sha256 of the text)**, so identical text is embedded once per tenant. Vectors are **never** shared across tenants.
   - Each batch commits on its own, so retries never duplicate.
4. **Search.** `POST /v1/projects/{id}/knowledge/search` embeds the query with the **active model** and returns the top-k chunks. It considers only:
   - the **current revision**;
   - of **visible** items (the same rule as every read path: [knowledge-propagation.md](knowledge-propagation.md));
   - with vectors of the **active model**.

## Configuring the embedding provider

| Setting | Default | Notes |
|---|---|---|
| `INPROOM_EMBEDDING_PROVIDER` | `local` | `local` (deterministic hashing; no network; lexical quality only) or `openai-compatible` |
| `INPROOM_EMBEDDING_MODEL` | `local-hash-v1` | The **active model**. Changing it is a model switch (see below) |
| `INPROOM_EMBEDDING_DIMENSIONS` | `256` | Must equal what the model returns (otherwise `EMBEDDING_REJECTED`). HNSW supports up to 2000 |
| `INPROOM_EMBEDDING_BASE_URL` | — | For example `https://api.voyageai.com/v1`, `https://api.openai.com/v1`, `http://localhost:11434/v1` (Ollama) |
| `INPROOM_EMBEDDING_API_KEY` | — | A deployment secret. It is sent only as `Authorization: Bearer …`, and never logged or returned |
| `INPROOM_EMBEDDING_ALLOWED_HOSTS` | `api.voyageai.com, api.openai.com` | The egress allowlist for the base URL. Add an explicit origin such as `http://localhost:11434` for a local server |
| `INPROOM_EMBEDDING_LOCATION` | `cloud` | Where an `openai-compatible` embedder runs: `cloud` or `local`. **Security: it decides what `local_only` projects may send.** Never declare a hosted service `local` |
| `INPROOM_EMBEDDING_LOCAL_ALLOWED_HOSTS` | empty | The egress allowlist of a `local` embedder, instead of the one above |
| `INPROOM_EMBEDDING_REGION` | empty | Your label for where the embedder processes data. Projects that set `model_regions` refuse an embedder without one ([model-gateway.md](model-gateway.md#regions-and-the-tenant-default)) |
| `INPROOM_EMBEDDING_INPUT_TYPE` | `false` | `true` sends `input_type: document \| query` (Voyage AI recommends it). Leave it off for APIs that reject unknown fields |
| `INPROOM_EMBEDDING_BATCH_SIZE` / `_TIMEOUT_SECONDS` | `64` / `30` | Per provider call |

**Examples:**
- **Voyage AI:** provider `openai-compatible`, base URL `https://api.voyageai.com/v1`, model `voyage-3.5`, dimensions `1024`, input type `true`.
- **OpenAI:** base URL `https://api.openai.com/v1`, model `text-embedding-3-small`, dimensions `1536`.
- **Ollama (self-hosted, no data leaves your network):**
  - base URL `http://localhost:11434/v1`;
  - model `nomic-embed-text`, dimensions `768`;
  - allowed hosts must include `http://localhost:11434`.

### Vector index per model

Each model has its own partial HNSW cosine index:

```sql
CREATE INDEX IF NOT EXISTS ix_chunk_embeddings_<model> ON chunk_embeddings
  USING hnsw ((embedding::vector(<dimensions>)) vector_cosine_ops) WHERE model = '<model>';
```

The embed job creates it on first use when the database login owns the table, which is the case locally. Where the runtime login is not the owner, run the statement at deploy time as the migration owner. Until it exists, search still works by exact scan, just slower. The index for `local-hash-v1` is created by migration 0023.

## Switching models

1. Set the new model, dimensions and URL, and restart the API and the worker. Search now uses the new model.
2. Run `POST /v1/projects/{id}/knowledge/reindex {"scope": "embeddings", "reason": "…"}` for each project. It returns 202, is coalesced, and is audited as `knowledge.reindex`.
3. Watch `GET /v1/projects/{id}/knowledge/index`: `pending` drops to 0, and `models` lists both models while they coexist. The old model's vectors are never used by search.

> Between steps 1 and 3, search returns fewer results for a project, because only chunks already embedded with the new model match. Plan the switch in a quiet period, or reindex right after restarting.

## Operating

| Route | Use |
|---|---|
| `GET …/knowledge/index` | Active provider, model, version and dimensions; `chunks`, `embedded`, `pending`, `failed`; chunk derivatives by status; vectors per model |
| `GET …/knowledge/index/failures` | Chunks the provider rejected, with a citation, code, detail and attempts |
| `POST …/knowledge/reindex` `{"scope": "embeddings"}` | Clears this project's failures for the active model, and embeds whatever is missing |
| `POST …/knowledge/reindex` `{"scope": "chunks"}` | Rebuilds every chunk derivative (for example after a chunker upgrade). Unchanged text reuses its vector |

**Deletion.** When retention purges content, the tenant's vectors whose text no chunk carries any more are deleted in the same purge (`vectors_deleted` in the `content.purged` event). A vector still used by any project of the tenant stays.

## Failure handling

| Code | Meaning | What happens |
|---|---|---|
| `EMBEDDING_UNAVAILABLE` | Timeout, 5xx, or the provider isn't configured | The embed job retries with backoff, and nothing is recorded against chunks. Search returns `503` with `Retry-After` |
| Rate limited (429) | The provider is throttling | The job waits for `Retry-After` without using an attempt |
| `EMBEDDING_CREDENTIAL_INVALID` | The API key was rejected | Rotate `INPROOM_EMBEDDING_API_KEY`. The job keeps retrying |
| `EMBEDDING_REJECTED` | Another 4xx, a malformed response, or wrong dimensions | The batch is retried input by input. Only the offending chunk is recorded (see failures), and the rest are embedded |
| `UPSTREAM_FAILED` | The document's parse failed | Fix the parse (parse failures list). Chunks follow automatically |

## Troubleshooting

| Symptom | Cause and action |
|---|---|
| Search returns nothing after a model switch | Vectors for the new model don't exist yet. Run a reindex, then watch `pending` |
| `failed` > 0 with "returned N dimensions; configured M" | `INPROOM_EMBEDDING_DIMENSIONS` doesn't match the model. Fix it, then reindex embeddings |
| Search is slow on a large project | The model's HNSW index is missing. Create it at deploy time (see above) |
| Results seem lexical rather than semantic | The `local` provider is active. Configure an `openai-compatible` model |
| A restricted or deleted page never appears | Working as intended: search applies the visibility rule ([knowledge-propagation.md](knowledge-propagation.md)) |

Hybrid retrieval (keyword + semantic, evidence verdicts) builds on this index: [retrieval.md](retrieval.md).

Related: [content-store.md](content-store.md), [provenance.md](provenance.md), [knowledge-propagation.md](knowledge-propagation.md), [code-index.md](code-index.md).

## Project policy (INPROOM-238)

A project with `model_policy: local_only` sends text only to the built-in embedder or to one declared `local`. The policy is read before every batch, so a change takes effect during a run; a batch already sent cannot be recalled. Other policies allow every embedder.

- **After upgrading:** an on-site embedder (Ollama, vLLM) must be declared: `INPROOM_EMBEDDING_LOCATION=local` and its origin in `INPROOM_EMBEDDING_LOCAL_ALLOWED_HOSTS`. Until then `local_only` projects are not embedded.
- Leaving `local_only` queues the embed job. Entering it keeps the vectors that exist: they are shared within the tenant by content.
- The same text in another project that allows cloud models is still sent for that project.
- INPROOM cannot tell where a server really runs; `local` is the operator's word.
- A project with customer model keys follows the key rule below.

## Customer keys (INPROOM-249)

A project with any customer model grant never sends text to a cloud embedder on the deployment's key. Indexing and queries use:

| Embedder | Project has a key granted for `INPROOM_EMBEDDING_MODEL` | Project has other grants only |
|---|---|---|
| Built in (`local` provider) | No key needed | No key needed |
| On-site (`INPROOM_EMBEDDING_LOCATION=local`) | The customer key; if it is revoked, nothing is sent (no fallback to the on-site credentials) | The deployment's on-site credentials |
| Cloud | The customer key, sent only to that provider address | Nothing is sent: indexing pauses, search is keyword-only |

Projects without grants are unchanged. The rule is decided again for every query and before every batch of the embed job, so a grant, rotation or revocation takes effect at once. A grant change or a rotation queues the project's embed job.

- **Grant a key for the embedding model:** store the key for the embedder's provider address ([secrets.md](secrets.md)), then `PUT /v1/model-keys/{id}/grants/{project}` with `{"models": ["<INPROOM_EMBEDDING_MODEL>"]}`. A key for another address is refused with `MODEL_KEY_ORIGIN_MISMATCH`. Grants name models, so `INPROOM_EMBEDDING_MODEL` must not be the name of a model in `INPROOM_MODELS` at another provider address: that configuration is refused with `MODEL_NOT_CONFIGURED`, naming the clash (INPROOM-271). The same name at the same address is allowed, and one key covers both.
- **Without a usable key:** retrieval and answers fall back to keyword candidates (`degraded: ["semantic"]`, `degraded_reason: "key"`). Semantic search and an embeddings reindex return `MODEL_KEY_UNAVAILABLE` (503, audited). The embed job is skipped or stops with `stopped: "key"`.
- **A key the provider rejects, or one that cannot be decrypted:** the key gets `last_rejected_at` (when rejected), queries return `MODEL_CREDENTIAL_INVALID` or `SECRET_INTEGRITY`, and indexing pauses: the index status shows `paused: key` with the reason, and the model list's embedder `reason: key`, until a grant change or a rotation queues the job again (INPROOM-270).
- **Every request decides its key:** a batch, and each single-input retry after the provider rejected a batch (INPROOM-269).
- **Answers** carry `degraded_reason` as retrieval does (INPROOM-272).
- **The secret store is down:** queries fall back (`degraded_reason: "unavailable"`); the embed job is retried by the worker.
- **What you see:** `GET /v1/projects/{id}/knowledge/index` has `embedding_key` (`customer`, `deployment`, `none`, `unavailable`), `paused` (`policy` or `key`) and `paused_reason`. `GET /v1/projects/{id}/models` has `embedder` with its `key` and `reason`.
- **Vectors stay shared within the tenant** by model and text. Text another project has embedded is not sent again, whichever key embedded it. Each vector records `key_id` and `key_version` (null: the deployment's key or none). Revoking a key keeps its vectors.

### Upgrade note

The rule applies from the upgrade on (migration `0037_embedding_keys`). On a **cloud** embedder, projects with grants but no active key for the embedding model lose semantic search until one is granted; their vectors are kept. List them before upgrading, as the database owner (RLS hides other tenants from the application role):

```sql
SELECT p.tenant_id, p.id AS project_id, p.key, p.name
FROM projects p
JOIN model_key_grants g ON g.project_id = p.id
JOIN model_keys k ON k.tenant_id = g.tenant_id AND k.id = g.key_id
WHERE p.status <> 'ARCHIVED'
GROUP BY p.tenant_id, p.id, p.key, p.name
HAVING NOT bool_or(g.model_name = :'embedding_model' AND k.status = 'ACTIVE')
ORDER BY p.tenant_id, p.key;
```

Run it with `psql -v embedding_model=<INPROOM_EMBEDDING_MODEL> -f query.sql`. Tell each tenant admin: grant a key for the embedding model, or accept keyword search. With a built-in or on-site embedder nothing changes.

**Rollback:** downgrading 0037 drops the provenance columns only; the previous release sends such projects' text to the deployment's embedder again.
