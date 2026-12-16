# Breakdown review and approval (INPROOM-48)

Before anything is published to Jira (INPROOM-49), a contributor submits the [breakdown](breakdown.md) for approval as the **exact Jira changes** it would cause, and a project admin or product owner accepts it, rejects it, or requests changes. The approval is an [INPROOM-43 proposal](process-approvals.md) bound to the SHA-256 of those changes, and it counts only while it is still true. Nothing here writes to Jira.

- Routes: `/v1/projects/{project}/breakdown/reviews…` ([breakdown_review.py](../../apps/api/app/modules/breakdown_review.py)).
- The payload builder: [payload.py](../../apps/api/app/breakdown/payload.py). The diffs: [review_diff.py](../../apps/api/app/breakdown/review_diff.py).
- The process: the reserved built-in `breakdown-review@1` ([processes/breakdown-review@1.yaml](../../apps/api/processes/breakdown-review@1.yaml)). Reviews started since INPROOM-49 run on `breakdown-review@2`, whose accepted version goes on to the publish stage: see [publishing to Jira](breakdown-publish.md).
- The page: Project → Breakdown → Submit for approval (`/projects/{project}/breakdown/review`), also linked from the project page.

## The flow

```mermaid
flowchart LR
  T["breakdown tree, plan ready"] --> S["POST reviews: exact Jira payloads"]
  S --> P["INPROOM-43 proposal on stage review (SHA-256, pinned sources)"]
  P --> L["tree locked: 409 TREE_IN_REVIEW"]
  L --> D{"POST decision"}
  D -->|"accept"| A["approved"]
  D -->|"request_changes + note + item comments"| E["stage back to prepare: tree editable"]
  D -->|"reject + note"| X["review closed, instance cancelled"]
  E --> S
  L -->|"review time runs out (14 days)"| E
  A -.->|"approved() at use: stale when anything moved"| S
```

- **The process.** `breakdown-review@1` runs prepare (the contributor) → review (an approval with scope `requirement`, quorum 1, approvals expire after 7 days, the stage times out after 14) → approved. `rejected` and `timeout` go back to prepare. It is reserved: the process catalog does not list it, settings refuse to pin it, and the generic process routes can read its instances but never change them (409 `PROCESS_RESERVED`). The breakdown starts it itself.
- **A review** is one row in `breakdown_reviews` per instance, with one open review per tree at a time. Its submissions are the instance's proposals in order: submission *n* is the *n*-th proposal across stage entries (INPROOM-43 numbers versions per stage entry). The row records the current submission, and the stage entry and version of its proposal.

## Submitting

`POST …/breakdown/reviews` (`project.requirements.edit`, Idempotency-Key):

- It builds the payloads from exactly what the plan preview shows (`plan_now`), so a review never submits something the preview does not show. It refuses an empty tree (409 `EMPTY_TREE`), an active run (409 `RUN_IN_PROGRESS`) and a blocked plan (409 `PLAN_BLOCKED`, listing every blocker with its item).
- **Sources:** the proposal pins the document revisions the cited requirements were written from: each anchor's own revision, never the document's current one. When a cited document was replaced (or removed) after its requirements were written, it refuses the submission (409 `SOURCE_CHANGED`, listing each document with its cited and current revision). Update the requirements baseline from the new revision, then regenerate the breakdown. A document replaced after submitting makes the submission stale (INPROOM-43's source check).
- **The payload per item:**
  - `create`: the Jira REST v3 body: project, issue type id, summary, the description in Atlassian Document Format (the work-item contract in order, each entry with "(requirement n)" or "(assumption)"), the parent (the Jira key when the parent exists, otherwise `{"ref"}` for INPROOM-49 to resolve) and the required fields set in `jira_fields`;
  - `update` (a MIGRATION decision): only the changing fields, each as `{current, new}`; `current` is `null` where the inventory does not hold it (the description);
  - `reuse`: the key, and nothing to send.

  Each item also names the requirements it was written from (`source_refs`). The counts are create, update, reuse and fields.
- **The proposal body** is the tree id, the cited baselines (id, draft, revision), the items and the counts. Its target is the Jira source. Its sources pin the uploaded documents the cited requirements come from, at the revisions they were written from (see Sources above). The same content again is the same version (200). New content is the next version (201). Audited as `breakdown.review.submitted`.
- **The lock.** While a submission waits on the review stage, every write to the tree answers 409 `TREE_IN_REVIEW` with the review id: nodes, the target, runs, suggestion decisions and match decisions. The review list shows it as `awaiting_decision`, and the Breakdown page shows a "Locked" banner with no write actions.

## Reading

- `GET …/breakdown/reviews` (`project.read`): the tree's reviews, newest first, with status, `awaiting_decision`, submission, submitter, counts and version.
- `GET …/breakdown/reviews/{review}?version=N` (`project.read`): every submission with its INPROOM-43 assessment (pending, approved, stale, rejected or superseded), the reasons, approvals and votes. For the chosen submission (the latest by default) it returns:
  - the items and counts;
  - **`diff_since_previous`:** the submission against the one before it in this review, by `ref`. After a request for changes this shows exactly the edits;
  - **`diff_since_approved`:** the submission against the last approved review of the tree: added, removed, changed (field by field: the action, the key, the title and each payload field as `fields.<name>`, before and after) or unchanged, with counts. With no earlier approval, everything is added;
  - **`requirement_diff`:** per cited baseline, by requirement number, against the revision the last approval cited (`last_approval`) and against a newer approved revision of the same draft (`newer_revision`);
  - the comments.
- **Hidden sources** (INPROOM-46 rules, through `Seen`). An item written from a requirement whose source the reader may no longer see keeps its ref, kind, action and key, but not its title or payload (`withheld`, with the reason). It is `withheld` in the diffs too. A hidden requirement is listed as withheld, never with its text. A comment on a withheld item has no text. The stored proposal never changes.

## Deciding

`POST …/breakdown/reviews/{review}/decision` (`project.requirements.approve`: project admins and product owners, Idempotency-Key):

- **Body:** `{decision: accept | reject | request_changes, submission, proposal_version, proposal_sha256, note?, comments?: [{ref, text}]}`. The submission number, version and hash are the current submission's, as the review shows them. All three must match: versions restart when a review goes back to editing, so an unchanged resubmission has the same version and hash as the one before it, but a new number. A decision made on an earlier submission answers 409 `APPROVAL_STALE`. A note is required to reject or request changes. Comments name items of that version: at most 100, each up to 2,000 characters.
- **Any decision** is refused when the review does not wait for one (409 `REVIEW_SETTLED`), when the version or hash is not the current one (409 `APPROVAL_STALE`, with the current version and hash), and for whoever submitted it (403 `SELF_APPROVAL_FORBIDDEN`).
- **Accept** is also refused when INPROOM-43 finds the version stale (409 `APPROVAL_STALE`), or when the breakdown no longer matches it (409 `REVIEW_OUTDATED`): the tree is empty, a run is working, the plan is blocked now (Jira changed, the schema changed, a permission was lost, a source was hidden), or the rebuilt payloads or target differ. Otherwise it records an INPROOM-43 approve vote bound to the hash. At the quorum, the review is `approved`.
- **Request changes** records a reject vote with the note and stores the comments. The stage goes back to prepare, the tree is editable again, and the review is `changes_requested`. Resubmitting adds the next submission to the same review.
- **Reject** records a reject vote with the note and comments, cancels the instance and closes the review as `rejected`. The next submission starts a new review.
- Every decision is audited as `breakdown.review.decided`. Every denial is audited (`breakdown.review.decide`, or the permission gate).

## Freshness at use

`approved(conn, actor, project)` returns the tree's approved review and the version it approved only while every rule holds **now**, and INPROOM-49 calls it before publishing. Nothing is cached.

- INPROOM-43's rules (`approvals.require`): the latest version, the hash, the pinned sources unchanged and visible, the approval not expired (7 days), and the approver still allowed to decide `requirement` approvals.
- The breakdown's own rules: the tree, the plan and the payloads rebuild to exactly what was approved.
- Only the tree's newest review counts. Submitting again after an approval opens a new review. From then on, the older approval never counts: not while the new review waits, and not after it is rejected. Only the new review's own acceptance counts (409 `APPROVAL_STALE`, `approval_status: superseded`, with the new review's id).

Otherwise it raises 409 `APPROVAL_STALE` with every reason, audited. The review read shows the same: an approved submission becomes `stale` with "approval stale: …".

## Roles

| Who | May |
|---|---|
| Viewers and every project member | read reviews, submissions, payloads, diffs and comments (hidden-source content withheld) |
| Contributors (`project.requirements.edit`: developers, tech leads, product owners, project admins) | submit |
| Project admins and product owners (`project.requirements.approve`, approval scope `requirement`) | accept, reject or request changes, never on their own submission |

## Error codes

| Code | When | What to do |
|---|---|---|
| 409 `EMPTY_TREE` | nothing to submit | add an Epic |
| 409 `RUN_IN_PROGRESS` | a run is working on the tree | wait for it to finish |
| 409 `PLAN_BLOCKED` | the write plan is blocked (`blockers` lists each, with its item) | fix them, then submit |
| 409 `SOURCE_CHANGED` | a cited document was replaced or removed after its requirements were written (`sources`) | update the baseline, regenerate, submit |
| 409 `TREE_IN_REVIEW` | a write while a submission waits for a decision | wait, or ask the reviewer to request changes |
| 409 `REVIEW_SETTLED` | the review was decided, or its time ran out | reload; submit again when it ran out |
| 409 `APPROVAL_STALE` | another version was reviewed, or the approval no longer holds (`reasons`) | review the current version |
| 409 `REVIEW_OUTDATED` | the breakdown changed since it was submitted (`reasons`) | submit it again |
| 403 `SELF_APPROVAL_FORBIDDEN` | the submitter decides | another approver decides |
| 422 `NOTE_REQUIRED` | reject or request changes without a note | say why |
| 422 `COMMENT_REF_UNKNOWN` | a comment on an item not in the version (`refs`) | comment on items of this version |
| 404 `REVIEW_NOT_FOUND`, `REVIEW_VERSION_NOT_FOUND` | no such review in the project, or no such submission | check the link |
| 409 `PROCESS_RESERVED` | a generic process route changing the review's instance, or starting or pinning `breakdown-review` | use the breakdown review routes |

## Telemetry

- Audit: `breakdown.review.submitted` (submission, version, hash, counts) and `breakdown.review.decided` (decision, submission, version, hash, comment count, resulting status); DENIED events for refused decisions and stale approvals at use.
- The process journal (`process.voted`, moves, `process.cancelled`) and INPROOM-45's evidence chain record the instance.

## Deploy and rollback

- **Migration 0050** adds `breakdown_reviews` (one open review per tree, through a partial unique index) and `breakdown_review_comments` (insert-only), both with forced RLS and no DELETE for the app role. Upgrade with `make migrate`.
- **Rollback** with `alembic downgrade 0049_inventory_security`, together with the code before INPROOM-48 (this code needs both tables). This drops both tables, but the `breakdown-review` process instances and their proposals stay as process history. Export reviews first if they must be kept.
- No model is involved, and nothing is written to Jira.

## Tests

| Suite | What it proves |
|---|---|
| [test_breakdown_payload_unit.py](../../apps/api/tests/test_breakdown_payload_unit.py) | ADF and citations, parents by ref and key, required fields, update and reuse, `source_refs`, determinism |
| [test_breakdown_review_diff_unit.py](../../apps/api/tests/test_breakdown_review_diff_unit.py) | item and requirement diffs, withheld content |
| [test_breakdown_review_integration.py](../../apps/api/tests/test_breakdown_review_integration.py), [test_breakdown_review_migration_integration.py](../../apps/api/tests/test_breakdown_review_migration_integration.py) | submission, idempotency, the lock, the reserved process, MIGRATION updates and reuse |
| [test_breakdown_review_reads_integration.py](../../apps/api/tests/test_breakdown_review_reads_integration.py) | versions and statuses, both item diffs, the requirement diff, hidden sources |
| [test_breakdown_review_decisions_integration.py](../../apps/api/tests/test_breakdown_review_decisions_integration.py) | every decision, self-approval and scope, staleness by edit, blocked plan, hash, expiry, lost role and hidden source |
| [test_breakdown_review_resilience_integration.py](../../apps/api/tests/test_breakdown_review_resilience_integration.py) | concurrent submissions and decisions, retries, a review whose time runs out |
| [test_breakdown_review_security.py](../../apps/api/tests/security/test_breakdown_review_security.py), the role matrix and isolation suites | other projects and tenants, self-approval, scope, instructions in item text as data |
| [breakdown-review.spec.ts](../../apps/web/e2e/breakdown-review.spec.ts) | the browser journey with axe on every state, and no Jira writes |
