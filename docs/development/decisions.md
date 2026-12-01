# INPROOM — Architecture Decision Register

| ID | Decision | Status | Rationale / validation |
|---|---|---|---|
| ADR-001 | Generic versioned process runtime; SDLC/STLC as process packages | Proposed | Avoid domain hard-coding |
| ADR-002 | Documents and system records canonical; vector/graph/Markdown are projections | **Accepted** 2026-12-01 ([record](#adr-002)) | Provenance, rebuildability, deletion compliance |
| ADR-003 | Hybrid search with project/source ACL enforcement | Proposed | Accuracy and least privilege |
| ADR-004 | Durable workflow (Temporal suggested) | Evaluate | Resume workflows, approvals, retries |
| ADR-005 | PostgreSQL + pgvector initially; graph projection may evolve | **Accepted** 2026-12-01 ([record](#adr-005)) | Cost, simplicity vs graph-query needs |
| ADR-006 | Provider-neutral frontier and local LLM gateway | Proposed | Privacy, portability and budget |
| ADR-007 | User-approved writes to Jira/Confluence by default | Proposed | Human governance and source authority |
| ADR-008 | Deterministic test results and PR checks separate from LLM commentary | Proposed | Trustworthy evidence |
| ADR-009 | SaaS-first with architecture compatible with VPC/on-prem | Evaluate | Commercial deployment flexibility |
| ADR-010 | Kubernetes conditional on scale, not required for first local pilot | Evaluate | Operational simplicity |
| ADR-011 | Encrypted BYOK credentials via key management and tool broker | Proposed | Credential isolation |
| ADR-012 | Immutable approval/audit events, exact proposal-version binding | Proposed | Reproducibility |

## Approval records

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

## Review checklist
Validate deployment and tenancy model, graph implementation, source-version protocol, Jira/Confluence field mappings, Git provider scope, model-provider API terms, data retention/residency, threat model, test sandbox security, quality evaluation, and ownership of production sign-off. Each approved ADR should record date, decision makers, alternatives and operational consequences.
