# INPROOM — Architecture Decision Register

| ID | Decision | Status | Rationale / validation |
|---|---|---|---|
| ADR-001 | Generic versioned process runtime; SDLC/STLC as process packages | **Accepted** 2026-12-04 ([record](#adr-001)) | Avoid domain hard-coding |
| ADR-002 | Documents and system records canonical; vector/graph/Markdown are projections | **Accepted** 2026-12-01 ([record](#adr-002)) | Provenance, rebuildability, deletion compliance |
| ADR-003 | Hybrid search with project/source ACL enforcement | **Accepted** 2026-12-02 ([record](#adr-003)) | Accuracy and least privilege |
| ADR-004 | Durable workflow: PostgreSQL runtime now; revisit Temporal at scale | **Accepted** 2026-12-12 ([record](#adr-004)) | Resume workflows, approvals, retries |
| ADR-005 | PostgreSQL + pgvector initially; graph projection may evolve | **Accepted** 2026-12-01 ([record](#adr-005)) | Cost, simplicity vs graph-query needs |
| ADR-006 | Provider-neutral frontier and local LLM gateway | Proposed | Privacy, portability and budget |
| ADR-007 | User-approved writes to Jira/Confluence by default | Proposed | Human governance and source authority |
| ADR-008 | Deterministic test results and PR checks separate from LLM commentary | Proposed | Trustworthy evidence |
| ADR-009 | SaaS-first with architecture compatible with VPC/on-prem | Evaluate | Commercial deployment flexibility |
| ADR-010 | Kubernetes conditional on scale, not required for first local pilot | Evaluate | Operational simplicity |
| ADR-011 | Encrypted BYOK credentials via key management and tool broker | Proposed | Credential isolation |
| ADR-012 | Immutable approval/audit events, exact proposal-version binding; hash-chained evidence of external changes, kept for the tenant's retention period | **Accepted** 2026-12-13, amended 2026-12-13 ([record](#adr-012)) | Reproducibility, auditability |

## Approval records

### ADR-001
A generic versioned process runtime; SDLC and STLC are process packages.

- **Accepted:** 4 December 2026, after QA passed INPROOM-41. **Approved by:** Arunachalam.
- **Built in:** E06-S01, INPROOM-41 (INPROOM-273 to 276; QA fixes INPROOM-277 and 278). See [process definitions](../operations/process-definitions.md).
- **Consequences:**
  - SDLC and STLC are the built-in definitions `sdlc@1` and `stlc@1`, YAML files validated like any other. The engine (`advance`, `migrate`) never branches on a process key.
  - Tenant admins publish their own definitions as immutable versions. A published version is never changed, only superseded.
  - Projects pin a version of each process. A pin moves only forward, along a declared `migrates_from` stage mapping.
  - Definitions are validated by a JSON Schema plus meaning checks: names, outcomes, reachability and limits.
  - Running definitions durably, with instances, timers and moving running work to a new version, was built in INPROOM-42 (ADR-004). Enforcing tool allowlists is left to INPROOM-44.
- **Alternatives:** none is recorded as evaluated in this repository.

### ADR-002
Documents and system records are canonical; vector, graph and Markdown are projections.

- **Accepted:** 1 December 2026. **Approved by:** Arunachalam.
- **Built in:** E03 (INPROOM-27 to 31) and E04 (INPROOM-32 to 36).
- **Consequences:**
  - Chunks, vectors and the graph can be rebuilt from the stored source revisions, and are deleted with them.
  - Every answer, node and snapshot line cites a stored revision. Visibility is decided when it is read, so withdrawn content disappears from all projections at once.
  - A purge is final: what was purged cannot be rebuilt from INPROOM.
  - Two things are stored data, not rebuildable projections: curators' graph reviews and manual edges, and published memory snapshots. Both still follow the visibility rule, and purging an item deletes its snapshot lines.
- **Alternatives:** none is recorded as evaluated in this repository.

### ADR-003
Hybrid search with project and source access enforcement.

- **Accepted:** 2 December 2026. **Approved by:** Arunachalam.
- **Built in:** E04: hybrid retrieval, keyword plus semantic, fused by rank (INPROOM-33), on chunks and vectors (INPROOM-32). One visibility rule for every read path (INPROOM-31), also applied by code search, the graph and memory snapshots.
- **Consequences:**
  - A search returns only visible, current content. Restricted, deleted, paused, excluded, over-classification, other-project and other-tenant content never appears.
  - The access filters run inside each candidate query, so withheld content cannot take a result's place or show through a ranking.
  - Another tenant's or project's search is a 404, like every project route.
  - Without good evidence, a search says so (`insufficient`) rather than returning weak matches. Model tasks do not answer then.
  - Later features, such as agents (E07 to E15), must retrieve through these read paths and must not query the content tables around them.
- **Alternatives:** none is recorded as evaluated in this repository.

### ADR-004
Durable workflows run on PostgreSQL and the existing worker now; Temporal is revisited at scale.

- **Accepted:** 12 December 2026, with INPROOM-42 delivered and in QA (QA sign-off pending). **Approved by:** Arunachalam.
- **Built in:** E06-S02, INPROOM-42 (INPROOM-279 to 282). See [running processes](../operations/process-instances.md).
- **Consequences:**
  - Instances, their journal, evidence, votes and effect ledger are PostgreSQL tables with tenant row-level security. The journal, evidence and votes are insert-only for the application role.
  - Agent steps and timers are `process` jobs on the sync worker's leased queue. Every move takes the instance's row lock and names the entry it was made against, so concurrent moves cannot both succeed.
  - Every external action is recorded before it is sent and its result is committed with the move, under a re-checked lease. A finished action is reused, never resent. An action whose result is unknown holds the instance until a project admin settles it, so a paid model call is never made twice on its own.
  - Running instances stay on their version until a project admin migrates them.
  - No workflow engine to operate, and one database to back up, restore and secure.
- **Alternatives:** Temporal was the register's suggestion. It was neither built nor benchmarked here. No load test of the process runtime is recorded.
- **Review when:** process steps outgrow what the sync worker and one PostgreSQL database can run, or workflows need features this runtime does not have (for example long-running external activities with signals, or cross-service orchestration).

### ADR-005
PostgreSQL + pgvector initially; the graph projection may evolve.

- **Accepted:** 1 December 2026. **Approved by:** Arunachalam.
- **Built in:** vectors in pgvector with one HNSW index per model (INPROOM-32), keyword search in PostgreSQL full-text search (INPROOM-33), the graph in PostgreSQL tables (INPROOM-34).
- **Consequences:**
  - One database to operate, and the same tenant row-level security for content, vectors and graph. Original bytes are in the object store.
  - Purging content removes its vectors, graph rows and snapshot lines in the same purge.
  - Switching the embedding model needs a reindex; until it finishes, search returns less.
- **Alternatives:** a dedicated vector or graph database was neither built nor benchmarked. No load test at production size is recorded.
- **Review when:** graph queries or vector volume outgrow PostgreSQL. ADR-002 keeps that move possible, because the projections can be rebuilt.

### ADR-012
Approvals and audit events are immutable, and an approval binds to one exact proposal version.

- **Accepted:** 13 December 2026, with INPROOM-43 delivered and in QA (QA retest of INPROOM-291 pending). **Approved by:** Arunachalam.
- **Built in:** E06-S03, INPROOM-43 (INPROOM-285 to 287; QA fixes INPROOM-288 to 291). See [approvals](../operations/process-approvals.md).
- **Consequences:**
  - A proposal is an immutable version, with its sources pinned to exact revisions and a SHA-256 of its canonical content, as PostgreSQL stores it. A vote names the version and the hash its approver reviewed.
  - Proposals, votes, the process journal and audit events are insert-only for the application role, with tenant row-level security. Nothing is rewritten; a stale approval stays in the history with its reasons.
  - An approval counts only while it is fresh: the latest version and intact; its sources unchanged and visible; not expired (7 days by default, or the stage's setting); and the approver still allowed and not a proposer. It is judged by the policy of the definition version it was submitted under, so a migration never approves earlier work.
  - `approvals.require` checks freshness again immediately before anything acts on an approval (the stage move now; the tool broker in INPROOM-44), and audits refusals.
  - The cost: a changed source or a new version needs fresh approvals, and approvals that expire must be given again.
- **Alternatives:** signing approvals with a key management service was not chosen, so approvals keep working during a KMS outage; integrity rests on the insert-only tables and the recomputed hash. A tamper-evident chain over audit events was not built.
- **Review when:** approvals must be verifiable outside the database (for example by an external auditor), or a regulation asks for signed approval records.
- **Amended:** 13 December 2026, after QA signed off INPROOM-45. **Approved by:** Arunachalam.
  - **Built in:** E06-S05, INPROOM-45 (INPROOM-299 to 301; QA fixes INPROOM-302 to 304). See [audit evidence](../operations/audit-evidence.md).
  - **Evidence of external changes:** every tool write leaves an append-only evidence chain. It covers the proposal, the approval as used (approvers, votes, quorum, scope and project rules), each send with its before receipt, each result with its after receipt or error, and each settlement. Each row carries the SHA-256 of its canonical content and the previous row's hash, one chain per write. This replaces "a tamper-evident chain over audit events was not built" for external changes; audit events themselves stay insert-only rows, not chained.
  - **Integrity on every read:** queries and exports recompute each chain and reconcile it with the effect ledger: outcome, send count, receipt, error and settlement. A write with no evidence is reported, not hidden. Problems are listed, never repaired.
  - **Secrets:** they are scrubbed before anything is stored. A secret becomes `[redacted:<12 hex of its SHA-256>]`, and scrubbing is idempotent, so the same secret keeps one marker everywhere. Approved proposal bodies are stored as approved.
  - **Retention:** each tenant keeps evidence and audit events for 1 to 10 years, 7 by default. A daily purge, the only delete path, removes finished chains and events older than that. It never removes a chain whose write is still open, never removes anything less than a year old, and audits every purge. This is the one exception to "nothing is rewritten".
  - **Access:** reading and exporting need `audit.read`: project admins and auditors for a project, tenant admins and auditors for the tenant. Exports are NDJSON over at most 93 days, with a hash-covered trailer, and are audited at the start and the end.
  - **Still not chosen:** signing with a key management service, or anchoring chains outside the database. An owner with database access could rewrite a whole chain consistently, and an export kept elsewhere, with its trailer hash, is the external check. Review this when evidence must be verifiable without trusting the database.

## Review checklist
Validate deployment and tenancy model, graph implementation, source-version protocol, Jira/Confluence field mappings, Git provider scope, model-provider API terms, data retention/residency, threat model, test sandbox security, quality evaluation, and ownership of production sign-off. Each approved ADR should record date, decision makers, alternatives and operational consequences.
