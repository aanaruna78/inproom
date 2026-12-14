# Requirement intake (INPROOM-46)

People in a project turn typed text and documents into a cited, reviewed and approved requirements baseline. A model proposes requirements and findings, and every one of them cites a typed paragraph or a parsed document section. Deterministic rule checks add what a reviewer must look at. Contributors review the result, and an owner approves it. Nothing here writes to Jira: the baseline feeds the [work-item breakdown](breakdown.md) (INPROOM-47).

- Routes: `/v1/projects/{project}/requirements…` ([requirements.py](../../apps/api/app/modules/requirements.py), [requirement_analysis.py](../../apps/api/app/modules/requirement_analysis.py)).
- Analysis: the `requirements` job ([job.py](../../apps/api/app/requirements/job.py)), the evidence and staleness ([analysis.py](../../apps/api/app/requirements/analysis.py)), and the rule checks ([rules.py](../../apps/api/app/requirements/rules.py)).
- The page: Project → Requirements (`/projects/{project}/requirements`).

## The flow

```mermaid
flowchart LR
  T["typed text"] --> D["draft revision n: text + pinned documents (seq, sha256)"]
  U["uploads: sniffed, size-checked, malware-scanned"] --> PD["project documents"] --> D
  D --> Q["POST analyses: queued"]
  Q --> J["requirements job"]
  J -->|"a pinned parse is pending"| W["waiting, re-queued with backoff"]
  W --> J
  J --> M["requirements.analyze@1 on the gateway"]
  M --> K["only cited items kept, uncited flagged"]
  K --> RC["rule checks"]
  RC --> S["succeeded: requirements + findings"]
  S --> RV["review: confirm, edit, reject, add, resolve"]
  RV --> AP["approve: immutable baseline"]
  D -->|"new revision or newer document revision"| ST["the analysis is stale"]
```

- **Drafts.** A draft is text (up to 50,000 characters) plus project documents. Every change is a new immutable revision. Title and text edits, and documents added, replaced or removed, each make one. A revision pins each document's revision `seq` and SHA-256, so an analysis always knows exactly what it read. Edits need `If-Match` on the draft's version. A change reopens an analysed or approved draft to `draft`.
- **Documents.** Files uploaded into a draft become ordinary [project documents](content-store.md), with the same type sniffing, size limit, malware scan, parsing, provenance and retention. Each file gets its own result: `added`, `duplicate` (the same bytes are already in the draft) or `rejected` (with status, code and detail). A file with the same name but other bytes is a second document. Removing a document from a draft keeps it in the project. A document deleted from the project stays listed in the draft as `DELETED` and cannot be linked again.
- **Analysis.** `POST …/analyses {revision}` takes only the current revision (otherwise 409 `REVISION_NOT_CURRENT`) and queues one job. When a linked document was replaced outside the draft (through the project documents route), the request first records a new revision pinning the documents as they are now (audited `requirements.draft.updated`, fields `documents`) and analyses that one, so "Analyse again" always clears staleness (INPROOM-311). A revision with no text and no documents gets 422 `NOTHING_TO_ANALYZE`. A second request while one is queued, waiting or running returns the same analysis, because a partial unique index allows one active analysis per revision.
- **Review.** Items carry `If-Match` versions. An edit keeps `original_text`. A requirement added by hand is `source: user` and counts as reviewed. Findings are resolved or reopened with a note. Only a succeeded, current analysis can be reviewed: otherwise 409 `ANALYSIS_NOT_READY` or `ANALYSIS_STALE`. Each citation links to the page `…/requirements/{draft}/source`, which shows the pinned document revision with the cited section selected and scrolled to (`#anchor`), or the typed paragraph of that draft revision (INPROOM-312).
- **Approval.** `POST …/approve` needs `If-Match` on the draft version. It requires the latest analysis to be succeeded and current, every model item reviewed, at least one requirement not rejected, and no kept requirement or open question citing a source that is hidden now. Otherwise it returns 409 `BASELINE_NOT_READY`, with `missing` listing what is left. The baseline row is insert-only: the application role has no UPDATE on it. It holds the kept requirements with their citations, the unresolved findings as open questions, and a SHA-256 of all of it.

## Roles

| Permission | Project roles | What it allows |
|---|---|---|
| `project.read` | everyone in the project, auditors | read drafts, revisions, analyses, notes and baselines |
| `project.requirements.edit` | project admin, product owner, tech lead, developer | create and edit drafts, upload, link, replace and remove documents, analyse, review, add notes |
| `project.requirements.approve` | project admin, product owner | approve a baseline |

A developer may upload into a draft. The file becomes a project document even though developers cannot use the plain project upload route (`project.content.upload`). Auditors are read-only. Analyses run as the person who asked for them: their tenant roles from that time, and their project membership when the job runs. See the [RBAC matrix](../security/rbac-matrix.md).

## Limits and settings

| Setting | Default | Effect |
|---|---|---|
| `INPROOM_CONTENT_MAX_BYTES` | 25 MiB | Per file. One byte over is 413 `DOCUMENT_TOO_LARGE` |
| `INPROOM_REQUIREMENTS_MAX_FILES` | 20 | Files per upload request (422 `TOO_MANY_FILES`) |
| `INPROOM_REQUIREMENTS_PARSE_WAIT_SECONDS` | 900 | How long an analysis waits for pending parses before `PARSE_TIMEOUT` |
| `INPROOM_CLAMAV_ADDRESS` | unset | `host:port` of clamd. Unset means uploads are recorded as `scan: not_scanned` |
| `INPROOM_CLAMAV_TIMEOUT_SECONDS` | 30 | Connect and read timeout for clamd |

Analysis bounds: at most 400 evidence items (typed paragraphs and parsed sections, each section cut to 6,000 characters). They are sent in batches of 80 per model call. Past 400, an `open_question` finding says how many were left out.

### Malware scanning

When `INPROOM_CLAMAV_ADDRESS` is set, every upload is streamed to clamd with `zINSTREAM` in 64 KiB chunks, before anything is stored. This covers both the draft upload and the project document routes. The caller is authorized first, so nothing of a refused caller is read or scanned.

| clamd says | API answer |
|---|---|
| `stream: OK` | stored, `scan: clean` |
| `… FOUND` | 422 `DOCUMENT_INFECTED`, nothing stored, audited as a DENIED `content.upload` with the signature |
| size limit exceeded | 413 `SCAN_LIMIT_EXCEEDED` (raise clamd's `StreamMaxLength`, or split the file) |
| no answer, timeout, anything else | 503 `SCANNER_UNAVAILABLE`, `retryable`, `Retry-After: 30` |

A scanner outage blocks uploads. It never stores unscanned files as clean.

## Analysis states

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> waiting : a pinned parse is pending
  waiting --> waiting : re-queued, 5 s doubling to 60 s
  waiting --> failed : PARSE_TIMEOUT
  queued --> running
  waiting --> running : every parse settled
  running --> succeeded : results and rule findings stored once
  running --> failed : the model call failed, access revoked, archived
```

- **Staleness** is computed when an analysis is read. An analysis is stale when its revision is not the draft's current one, or when a pinned document has a newer revision. That includes a revision made through the project documents route, outside the draft. A stale analysis cannot be reviewed or approved, and the page shows a banner with "Analyse again".
- **Exactly once.** The job writes results, findings, the analysis status and its own completion in one transaction, under the analysis row lock and the job lease. A worker that stops mid-analysis leaves `running`. The lease expires, the job is re-queued, and the rerun calls the model again and stores once. A job that finds its analysis already settled finishes as `already settled`.
- **Withheld citations and content.** Citations are stored with a short quote (up to 300 characters) taken when the analysis ran. Whether a cited document may be shown is decided by the same rule as every content read (`access_reason`: deleted, excluded, uploads not allowed, classified above the project's cap) plus the revision's purge (INPROOM-310). On every read (analyses, the approve answer, `GET baseline`, `GET baselines`) a hidden citation becomes `{kind, withheld: true, reason}`, and an item or finding citing it shows `withheld: true` with its `text`, `original_text` or `detail` as null, because that text was written from the hidden source (INPROOM-309). A baseline says `withheld: true` when any entry is; its stored rows and `sha256` never change. Raising the cap or restoring access shows everything again.
- **Superseded pins.** If a pinned revision was replaced after the analysis was queued and its parse is gone, the analysis does not wait: a `source_inaccessible` finding says so and the analysis is stale; analyse again.

## The model task: `requirements.analyze@1`

- **Input.** Numbered evidence `{id, heading, text}` as JSON inside the user message, which the system prompt says is untrusted data. Everything is scrubbed of secrets first, as for `knowledge.answer@1` ([model gateway](model-gateway.md)).
- **Output.** `requirements: [{text, kind, confidence, cites}]` and `findings: [{kind, detail, cites}]`.
  - The first answer must cite every requirement, and both sides of a conflict. Otherwise the gateway asks for one repair.
  - After the repair, uncited items are dropped and reported as `uncited` findings. They are never stored as requirements.
  - Cites out of range, blank text or a NUL are never accepted. Twice means `MODEL_OUTPUT_INVALID`.
- **Running it.** It runs as a job, not through `POST …/models/tasks/{task}`, which answers 404 for it, and process definitions cannot use it. It shares that route's checks: the project's model policy, routes and the evaluation gate, budgets, keys, and the `model_calls` ledger.
- **Prompt baseline.** Recorded in `apps/api/evals/prompts.lock.json` without a real-model report. The golden set is `apps/api/evals/requirements.analyze@1/golden.json`. A route naming the task (`INPROOM_MODEL_ROUTES`) needs a passing `make eval-models` report.

## Rule checks

| Finding | When |
|---|---|
| `insufficient_detail` | No documents and fewer than 25 words of text. The draft is still analysed |
| `missing_acceptance_criteria` | A functional requirement with no measurable limit or given/when/then, and no cited "acceptance" section |
| `vague_wording` | Fast, user-friendly, intuitive, robust, scalable, etc., TBD… (each word quoted) |
| `duplicate` | The same normalized text, or at least 0.85 token overlap |
| `missing_constraint` | Nothing in the whole draft about performance, security, availability, data and privacy, or compliance (one finding per category) |
| `low_confidence` | Each requirement the model marked low |
| `parse_failed` | A pinned document whose parse failed, with its code (for example `PDF_ENCRYPTED`, `NO_TEXT_LAYER`, `PARSE_LIMIT_EXCEEDED`) |
| `source_inaccessible` | A pinned document deleted, purged, excluded, unreadable, replaced since it was pinned, from uploads the settings turn off, or classified above the project's cap. Its text is never sent to the model |
| `uncited` | Model output without a citation, dropped |

The model's own findings are `ambiguity`, `conflict`, `duplicate`, `missing_constraint` and `open_question`. Each must cite evidence, otherwise it becomes `uncited`.

## Error codes

| Code | Status | What to do |
|---|---|---|
| `REQUIREMENT_DRAFT_NOT_FOUND`, `DOCUMENT_NOT_FOUND`, `REVISION_NOT_FOUND`, `ANALYSIS_NOT_FOUND`, `REQUIREMENT_NOT_FOUND`, `FINDING_NOT_FOUND`, `BASELINE_NOT_FOUND` | 404 | Check the id. Ids from another project or tenant are 404 too |
| `PROJECT_ARCHIVED` | 409 | Restore the project. Its drafts stay readable |
| `TOO_MANY_FILES` | 422 | Send at most `requirements_max_files` per request |
| `UNSUPPORTED_MEDIA_TYPE`, `EMPTY_UPLOAD`, `DOCUMENT_TOO_LARGE` | per file | PDF, DOCX, Markdown, HTML or text, not empty, within the size limit. A file that parses to no text fails later with `EMPTY_DOCUMENT` (a `parse_failed` finding) |
| `DOCUMENT_INFECTED`, `SCAN_LIMIT_EXCEEDED`, `SCANNER_UNAVAILABLE` | 422, 413, 503 | See Malware scanning |
| `PRECONDITION_REQUIRED`, `PRECONDITION_FAILED` | 428, 412 | Send `If-Match`. Reload and redo on 412: someone changed it |
| `REVISION_NOT_CURRENT`, `NOTHING_TO_ANALYZE` | 409, 422 | Analyse the current revision. Add text or documents |
| `ANALYSIS_NOT_READY`, `ANALYSIS_STALE`, `BASELINE_NOT_READY` | 409 | Wait for the analysis, analyse again, or finish the review (`missing` lists what is left) |
| `TEXT_REQUIRED` | 422 | An edit needs the new text |
| Analysis `error.code`: `ACCESS_REVOKED`, `PROJECT_ARCHIVED`, `PARSE_TIMEOUT`, `MODEL_*` | on the analysis | Restore access, restore the project, fix or remove the documents (Sources page), or the model's own action ([model gateway](model-gateway.md)). Then analyse again |
| Job `PARSE_PENDING` | job line | None: the analysis is waiting for parsing |

## Telemetry

- **Audit events.**
  - `requirement_draft` targets: `requirements.draft.created` and `.updated`; `requirements.document.added`, `.replaced` and `.removed`; `requirements.analysis.queued`; `requirements.item.reviewed`, `requirements.finding.resolved`, `requirements.note.added` and `requirements.baseline.approved`.
  - `requirement_analysis` targets, recorded by the system as the job: `requirements.analysis.succeeded` (counts, call ids, redactions) and `requirements.analysis.failed` (with outcome FAILED and the code).
  - Uploads: `content.upload` and `content.replace` on the document, including `scan`.
- **Job lines.** `sync.job` with `source_kind: requirements`, the analysis id as `source_id`, and a result of `{requirements, findings, calls, items, redactions}`, `{waiting, retry_after}`, `{failed}` or `{skipped}`.
- **Model calls.** Each batch is one `model_calls` row set with `task: requirements.analyze@1`. Log lines never hold the text.

## Deploy and rollback

- **Migration 0047** adds eight tables (seven `requirement_*` and `extracted_requirements`) with forced RLS, and adds `requirements` to the job kinds. Upgrade with `make migrate`.
- **Rollback** with `alembic downgrade 0046`. This drops the tables and everything in them, so export what you need first. It also deletes every job and sync state of kind `requirements`, then narrows the kind check again.
- **Without a model,** analyses fail with `MODEL_NOT_CONFIGURED`. Drafts, uploads and review of earlier analyses still work.
- **Without clamd,** uploads are `not_scanned`. With clamd configured but down, uploads answer 503 until it is back.

## Tests

| Suite | What it proves |
|---|---|
| `tests/test_requirements_intake_integration.py` | Drafts, revisions, uploads, links, replace and remove, scanning, roles |
| `tests/test_requirements_analysis_integration.py` | Cited analysis on a fake model on a socket, waiting, failures, reruns, staleness, review, approval, withheld citations |
| `tests/test_requirements_rules_unit.py`, `tests/test_scan_unit.py` | Rule checks, the task check, cite mapping, clamd protocol |
| `tests/test_requirements_resilience_integration.py` | Parse failures, a worker stopped mid-analysis, model trouble, idempotent replays, races, revoked access, archiving, hostile files |
| `tests/security/test_requirements_security.py` | Every role, auditors, ids from elsewhere, prompt injection, secret scrubbing, no Jira write |
| `tests/security/test_rbac_matrix.py`, `test_tenant_isolation.py` | Every route, every actor, every tenant |
| `apps/web/e2e/requirements.spec.ts` | The browser journey, with axe (WCAG 2.1 AA) in each state |
