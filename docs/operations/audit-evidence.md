# Audit evidence (INPROOM-45)

Every external change a process makes through the [tool broker](tool-broker.md) leaves an **evidence chain**: who proposed it, who approved it under which rules, what was sent, what came back, and any settlement. Chains and the audit log can be queried and exported by `audit.read` holders. Each tenant decides how long both are kept, and a daily job purges what is older.

## The chain model (migration 0045)

`evidence_records` holds one chain per tool write, keyed by the write's ledger key `write:{proposal id}:{tool}` (the `process_effects.key`), with one row per step:

| Column | Meaning |
|---|---|
| `seq` | 1, 2, 3… within the chain; unique per (tenant, chain) |
| `kind` | `proposal`, `approval`, `sent`, `result` or `settled` |
| `actor` | Who did the step (see Actors) |
| `payload` | The step's facts, scrubbed (see Redaction) |
| `prev_sha256` | The previous row's `sha256`; 64 zeros for the first row |
| `sha256` | SHA-256 of canonical JSON of `{chain, seq, kind, actor, payload, prev_sha256, recorded_at}` |

The application role may only `SELECT` and `INSERT`, under forced row-level security. Nothing in the application updates or deletes a row. The only delete path is the retention purge.

```mermaid
flowchart LR
  P["proposal: entry, version, sha256, body"] --> A["approval: approvers, votes, quorum, scope, project rules"]
  A --> S["sent: actor, tool, target, key, send number, before receipt"]
  S --> R["result: succeeded, failed, not_sent or unknown, after receipt or error"]
  R -->|"not_sent: sent again"| S
  R -->|"unknown: held"| T["settled: send_again or fail, with reason"]
  T -->|"send_again"| S
```

- `proposal` and `approval` are written on the first send. Every send adds `sent`, and its outcome adds `result`.
- A sender that stopped is recorded as a `result` with `unknown` and `SENDER_STOPPED` when the next call finds it. The effect ledger records the same error.
- A reused result or an Idempotency-Key replay adds nothing.
- Each step is committed in its own transaction, before the send for `sent` and after it for `result`. If the ledger cannot be written before sending, nothing is sent, and the answer is 503 `EVIDENCE_WRITE_FAILED` with `retryable: true`. If it cannot be written after sending, the answer is 503 with `retryable: false`. The write stays `started` and is then held for settling. It is never sent again on its own.

## Actors

- **A person:** `user`, tenant roles, and project roles.
- **An agent step:** `stage`, `task`, `on_behalf_of` (the person who started it), and its latest model call (call id, task, prompt version, model).
- **The system:** `system` with a reason, for example the stopped-sender hold.

## Redaction

Scrubbing happens before anything is stored (`app/evidence/redact.py`). It applies to evidence rows, `process_effects` results and errors, settlement reasons, and every audit `reason`. Approved proposal bodies are kept exactly as approved.

- **Secret-like keys:** a value under a key such as token, secret, password, authorization, cookie, api key, private key, client secret, credentials, session id or signature is replaced whole.
- **Secrets inside text:** bearer and basic credentials, JWTs, private keys, AWS key ids, GitHub, Slack, OpenAI and Anthropic style keys, Google and Atlassian keys, and passwords in URLs are replaced where they occur, so the rest of the text stays readable.
- **The replacement:** `[redacted:<first 12 hex of the secret's SHA-256>]`. The same secret always gets the same marker, so two records can be matched without showing the secret. Scrubbing is idempotent: a whole, well-formed marker is kept, so a value scrubbed by the broker and again by the ledger keeps its original secret's marker in the effect ledger, the evidence and the export (INPROOM-304).
- **Storability:** NUL characters become U+FFFD, and non-finite numbers become strings.

A secret that matches none of these rules is stored. To cover a new provider's token format, add a pattern to `_PATTERNS` with a unit case in `tests/test_evidence_unit.py`.

## Integrity

Every read and export recomputes the chain (`ledger.integrity`) and returns `integrity: {ok, problems}`. Problems are listed, never hidden:

| Problem | What it means | What to do |
|---|---|---|
| `row N: altered (its hash does not match its content)` | The row was changed after it was written | Treat it as a security incident: compare it with an earlier export and the database audit log |
| `row N: broken link (it does not follow row N-1)` | A row was replaced, or rows were reordered | As above |
| `row N: expected sequence M (a row is missing or extra)` | A row was deleted or inserted | As above |
| `row N: X cannot follow Y` | Steps are out of order | As above |
| `missing result: the last send has no result, and the write is S` | The sender stopped after sending, and the write is no longer in flight | Check the target system, and settle if the instance is held ([tool-broker.md](tool-broker.md#settling-an-unknown-write)) |
| `mismatch: the last result is X, the effect ledger says Y` | Evidence and `process_effects` disagree | Check the target system. The effect ledger is what the broker acts on |
| `mismatch: N sent rows, the effect ledger counts M sends` | A send was not recorded, or was recorded twice | As above |
| `mismatch: the last result's receipt differs from the effect ledger's result` / `…error differs from the effect ledger's error` | The provider's receipt or error recorded in the evidence is not the one the effect ledger holds (INPROOM-302) | As for altered: one of the two ledgers was changed |
| `mismatch: settled as D, the effect ledger says S` / `…error is not SETTLED_AS_FAILED` | A settlement the effect ledger does not reflect: `send_again` leaves the write `settled`, `fail` leaves it `failed` with `SETTLED_AS_FAILED` | As for altered |
| `no write in the effect ledger matches this chain` | Evidence without its write | As for altered |
| `the write has no evidence` | A tool write in the effect ledger whose chain is wholly missing (INPROOM-303) | Usually a write from before 0045. Otherwise, as for altered |

A chain whose last row is `sent` while its write is still `started` and within its timeout is in flight. That is not a problem.

**Writes with no evidence are listed too.** Lists, details and exports start from both ledgers. A tool write with no evidence at all appears as a chain with no rows, its status, and `the write has no evidence`, dated by its last activity (finished, else sent, else created). A write older than the tenant's retention cutoff is left out: its chain was purged by retention, which keeps the effect ledger. A write is shown only in its instance's project.

**Receipts are compared as stored.** Both ledgers are scrubbed with the same idempotent scrub, so a receipt holding a secret matches across them.

## Routes and exports (`app/modules/audit_evidence.py`)

| Method | Path | Who |
|---|---|---|
| GET | `/v1/projects/{id}/evidence` | `audit.read` on the project: project admins, tenant admins, auditors |
| GET | `/v1/projects/{id}/evidence/{chain}` | as above (404 `EVIDENCE_NOT_FOUND`) |
| GET | `/v1/projects/{id}/evidence/export` | as above |
| GET | `/v1/projects/{id}/audit-events`, `…/audit-events/export` | as above |
| GET | `/v1/evidence/export`, `/v1/audit-events`, `/v1/audit-events/export` | tenant `audit.read`: tenant admins and auditors |
| GET | `/v1/tenant/audit-retention` | tenant `audit.read` |
| PUT | `/v1/tenant/audit-retention` | tenant admins (`tenant.audit_retention.manage`) |

- **Lists:** chain summaries can be filtered by `instance`, `tool`, `outcome`, `from` and `to`. Events can be filtered by `action` (exact, or `prefix.*`), `outcome`, `actor`, `from` and `to`. Both are newest first, with `limit` up to 100 and a signed `next_cursor`. A cursor is bound to its scope and kind; a tampered or foreign one gets 422 `CURSOR_INVALID`.
- **Exports:**
  - The format is NDJSON (`application/x-ndjson`, `X-Export-Id` header), read in one read-only, repeatable-read snapshot in pages of 500.
  - The stream is a header line `{export, scope, kind, from, to, generated_at}`, then one chain (with its integrity) or one event per line, then a trailer `{export, count, sha256}`. The trailer's hash covers every line before it. A file without a trailer was cut off.
  - `from` and `to` are required, need a time zone, and may be at most 93 days apart. Anything else gets 422 `EXPORT_RANGE_INVALID`, which explains the limits.
  - The start of every export is audited as `audit.export`, and the end as `audit.exported` with the count and hash. An export that shows only `audit.export` did not finish.
- **Authorization runs first,** so a caller without access learns nothing from validation errors. Every denial is audited.

## Retention and the purge (migration 0046)

```mermaid
flowchart LR
  T["scheduler tick"] --> J["audit_purge job per tenant, daily"]
  J --> S["tenant_audit_settings: retention_years (default 7)"]
  S --> C["cutoff = now minus retention"]
  C --> F["purge_audit_evidence (SECURITY DEFINER)"]
  F --> E["finished chains whose last row is older: deleted"]
  F --> K["open chains (started, unknown, not_sent, settled to resend): kept"]
  F --> A["audit events older than the cutoff: deleted"]
  F --> L["audit.purged: counts, cutoff, years"]
```

- **The setting:** `tenant_audit_settings.retention_years`, from 1 to 10. With no row, the default is 7, and `GET` answers `"default": true`. A value outside 1 to 10, a non-integer, or any other key gets 422 `RETENTION_INVALID`. A change is audited as `audit.retention_changed` with its from and to values. Setting the same value again records nothing.
- **The schedule:**
  - The worker's tick calls `enqueue_due_audit_purges`, which queues one coalesced `audit_purge` job per tenant every `audit_purge_interval_seconds` (default 86 400). `source_id` is the tenant id, and there is no project.
  - The job computes the cutoff as now minus the tenant's years. 29 February becomes the 28th in a year without one.
  - It calls `purge_audit_evidence(tenant, cutoff)`, audits `audit.purged` with the counts, and finishes, all in one transaction.
- **`purge_audit_evidence`** is a `SECURITY DEFINER` function and the only path that deletes evidence or audit events:
  - it deletes a chain only when its **last** row is older than the cutoff, and its write is not open. Open means `started`, `unknown`, `not_sent`, or `settled` waiting to be sent again;
  - it deletes the tenant's audit events older than the cutoff;
  - it refuses a cutoff less than a year ago (the shortest retention), whoever calls it;
  - it touches only the tenant it is given.

  The tables it touches carry owner-only `sync_maintenance` policies, as in 0007.
- **Lowering retention** takes effect at the next daily run, and the deleted rows cannot be recovered. Export first if they may be needed.

## Telemetry

- **Audit events:** `audit.export`, `audit.exported`, `audit.retention_changed` and `audit.purged` (payload: years, cutoff, chains, records, events), plus `DENIED` events for refused reads. The tool write events are listed in [tool-broker.md](tool-broker.md#telemetry).
- **Logs:**
  - `inproom.tools` logs `evidence write failed` (before sending) and `evidence write failed after sending` (with the key) at error level.
  - `inproom.sync` logs one line per `audit_purge` job, with its counts.
- **Alert on:**
  - any `evidence write failed after sending`;
  - any `audit_purge` job that fails twice in a row;
  - any chain whose integrity reports `altered`, `broken link` or `expected sequence`.

## Common situations

- **An auditor needs a quarter's evidence.** Call `GET /v1/evidence/export?from=…&to=…`, at most 93 days per file. Keep each file's trailer hash with it.
- **An export file seems short.** Check its last line for the trailer, and look for the matching `audit.exported` event.
- **A tenant needs a longer retention for a legal hold.** A tenant admin sets up to 10 years. Longer holds need an export.
- **A purge removed nothing.** Every chain is newer than the cutoff, or still open. The `audit.purged` reason gives the counts and the cutoff.

## Deploy and roll back

- **Deploy:** run `make migrate` (0045, then 0046), then restart the API and the workers together. Older workers have no `audit_purge` handler. Existing writes have no evidence: their integrity reports `the write has no evidence`.
- **Roll back 0046:** drops the retention functions, the maintenance policies, queued `audit_purge` jobs, the job kind and `tenant_audit_settings`. Purged rows stay purged.
- **Roll back 0045:** drops `evidence_records`, so export it first.

## Tests

- `tests/test_evidence_unit.py`: hashing, integrity rules and redaction patterns.
- `tests/test_evidence_ledger_integration.py`: every outcome's chain, before receipts, secrets in storage, ledger failures and agent actors.
- `tests/test_audit_evidence_api_integration.py`: queries, cursors, exports, ranges and who may read.
- `tests/test_audit_retention_integration.py`: the setting, the purge (open chains spared, per-tenant years, the daily job, no other delete path), tampering seen through the API and the export, a crash after sending, two calls at once and a replay, and secrets absent from the database, the exports and the logs.
- The role matrix and tenant-isolation suites cover every route.
- The contract is `packages/contracts/openapi.json`, and the web types are `apps/web/lib/api-schema.d.ts`.
