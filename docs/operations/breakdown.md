# Work-item breakdown (INPROOM-47)

People turn an approved requirements baseline ([requirement intake](requirements-intake.md)) into a tree of Epics, Stories and Subtasks, ready to publish to Jira. A model suggests; people decide. Every suggestion cites baseline requirements, and anything it cannot cite is marked as an assumption. Nothing changes in the tree until someone accepts it. In a MIGRATION project, every Epic and Story is matched against the Jira issues that already exist, so nothing is created twice. Nothing here writes to Jira: the write plan is a preview, and publishing is INPROOM-49. Before publishing, the breakdown is submitted for approval as its exact Jira changes: see [breakdown review and approval](breakdown-review.md) (INPROOM-48). Publishing the approved breakdown is [publishing to Jira](breakdown-publish.md) (INPROOM-49). Following requirements to their Jira issues, and settling what people changed there, is [tracing the breakdown](breakdown-trace.md) (INPROOM-50).

- Routes: `/v1/projects/{project}/breakdown…` ([breakdown.py](../../apps/api/app/modules/breakdown.py), [breakdown_runs.py](../../apps/api/app/modules/breakdown_runs.py), [breakdown_match.py](../../apps/api/app/modules/breakdown_match.py)).
- Runs: the `breakdown` job ([job.py](../../apps/api/app/breakdown/job.py)), the model tasks ([generate.py](../../apps/api/app/breakdown/generate.py), [match.py](../../apps/api/app/breakdown/match.py)), validation ([validate.py](../../apps/api/app/breakdown/validate.py)) and the plan ([plan.py](../../apps/api/app/breakdown/plan.py)).
- The page: Project → Breakdown (`/projects/{project}/breakdown`), also linked from an approved baseline.

## The flow

```mermaid
flowchart LR
  B["approved baseline"] --> R["POST runs: generate / expand / regenerate / suggest_missing / match"]
  R --> J["breakdown job: one model call per step"]
  J --> S["suggestions: proposed children, field patches"]
  J -->|"MIGRATION"| M["match step: inventory + knowledge candidates, breakdown.match@1"]
  M --> S
  S --> D["people accept or reject each child and field"]
  D --> T["tree: nodes with revisions"]
  T --> MD["MIGRATION: reuse, update or create anyway"]
  T --> P["write plan preview: actions and blockers, 0 Jira writes"]
  MD --> P
```

- **The tree.** There is one tree per project. Epics hold Stories, and Stories hold Subtasks (otherwise 422 `INVALID_PARENT`). Each node has:
  - an origin: `user`, `ai` or `imported` (reused from Jira);
  - a deterministic `ref` that survives regeneration;
  - the work-item contract: description, user problem, goal, scope, non-goals, dependencies, risks, implementation plan, interfaces, expected results, acceptance criteria, tests by kind, done criteria, evidence needed, open questions, assumptions, confidence and Jira field values;
  - which fields a person wrote (`field_origins`);
  - the author's `original_description`, which never changes.

  Every change is an insert-only revision, with cause `user_create`, `user_edit`, `ai_accept` or `match_decision`. Edits need `If-Match` on the node's version. A 412 answer includes the current node.
- **The target.** The target is the project's Jira source: the migration plan's source in a MIGRATION project, otherwise the only linked Jira source. `PUT …/breakdown/target` changes it and re-pins the schema version the tree is checked against.
- **Validation** is computed on every read, against the target's current schema snapshot: `NO_JIRA_SCHEMA`, `ISSUE_TYPE_MISSING`, `REQUIRED_FIELDS_UNKNOWN` (create metadata could not be read) and `REQUIRED_FIELD_UNFILLED` (with the field). Fields the publisher fills itself (summary, type, project, description, parent, reporter) never count.

## Runs and suggestions

| Action | Needs | Steps |
|---|---|---|
| `generate` | `baseline_id` (and optionally `include_subtasks`) | outline (Epics and Stories), then one detail step per proposed Story |
| `suggest_missing` | `baseline_id` and an existing tree | an outline of only the requirements that no Story or Subtask covers yet |
| `expand` | `node_id` of an Epic or Story (422 `CANNOT_EXPAND` for a Subtask) | detail of the node with children; an expanded Epic's Stories get detailed too |
| `regenerate` | `node_id` (optionally `include_children`) | detail of the node: a field patch |
| `match` | MIGRATION only (409 `NOT_A_MIGRATION_PROJECT`) | match steps of up to 20 Epics and Stories each |

- **One active run per tree** (409 `RUN_IN_PROGRESS`). Runs take an `Idempotency-Key`. Each job execution makes one model call, as the person who asked for the run, then queues the next step. A retried step supersedes its own pending output, so nothing is duplicated.
- **Evidence** is only what the requester may still see. Requirements citing a hidden source are left out and listed in the run's `progress.excluded`. Nodes and suggestions written from them are shown withheld: no title, and no AI fields. Nor are they sent to the model again: a detail step for such an item makes no call and adds nothing, even when the source was hidden mid-run.
- **Hidden sources on every read and in every model input** (INPROOM-317, INPROOM-318). The tree, suggestions, the write plan and node revisions all withhold what a hidden source wrote. The plan blocks such items with `SOURCE_HIDDEN`. Stored revisions never change. Model inputs follow the same rule: an outline's existing titles, a detail step's parent and siblings, and the items a match step sends.
- **Suggestions.** A `child` is a proposed node: accepting it adds it, and by default its proposed descendants (`include_children`). A child under a proposed parent needs the parent accepted first (`PARENT_NOT_ACCEPTED`). A `patch` holds before and after per field. Accepting it applies the AI fields by default; fields a person wrote change only when named in `fields`. A patch made against an older node version is `stale` and refused (409 `SUGGESTION_STALE`): regenerate to compare with the current version. Decisions need `If-Match` on the suggestion's version, and a decided suggestion is `SUGGESTION_SETTLED`.
- **Only finished work is accepted** (INPROOM-319). A suggestion from a run that is still queued or running cannot be accepted (409 `RUN_NOT_FINISHED`), and the page shows no Accept button for it until the run ends. Rejecting is allowed at any time. A decided suggestion never changes afterwards, even when a step was already waiting on the model.
- **Regeneration reconciles children** (INPROOM-320). With `include_children`, a proposed child whose normalized title matches an existing child is not proposed again. Instead, what changed becomes a field patch on that child, which keeps its id and ref. Only new scope is proposed as a new child.
- **Nested entries are grounded** (INPROOM-321). A proposed Subtask's done criteria are checked like the node's own fields: an id that is not in the evidence fails the answer, and an uncited entry is stored as an assumption.
- **Coverage** of the latest run's baseline counts the requirements a Story or Subtask cites. Epics only group them.

## Removing an item

`POST …/breakdown/nodes/{node}/remove` with `{below, reason}`, If-Match and an Idempotency-Key ([breakdown_remove.py](../../apps/api/app/modules/breakdown_remove.py), INPROOM-344). On the Breakdown page, choose the item and use "Remove it".

- **Everything below it goes too.** `below` names those items, as the person saw them. If the list is different by then, nothing is removed (409 `SUBTREE_CHANGED`, with the current list).
- **Never while a Jira issue would be left behind.** Each published item's issue is read live. It must be missing or moved. If one is still there, nothing is removed (409 `ISSUE_STILL_LINKED`, naming it). If Jira cannot answer, nothing is removed (503). Items never published, or already unlinked, need no check.
- **What stays:** the row, its revisions (the last one has the cause `removed`), decisions, publish history and audit events. `GET …/nodes/{node}/revisions` still answers for a removed item.
- **What changes:** the item leaves the tree, the plan, the next review, the trace, link checks, matching and model context. Its pending suggestions are closed. Any approval from before is stale, and the next review lists the item as removed. A requirement nothing else covers is a gap again.
- **It can be restored.** Removal is the archive: see Moving, copying and restoring.
- **An Epic deleted in Jira whose Stories are still there** cannot be removed. Unlink it, and the next approved review creates it again and moves the Stories under it.

## Moving, copying and restoring

INPROOM-97 ([breakdown_move.py](../../apps/api/app/modules/breakdown_move.py), [breakdown_batch.py](../../apps/api/app/modules/breakdown_batch.py)). Nothing here writes to Jira; refusals are audited (outcome FAILED). Contributors can do all of it.

- **Move:** `POST …/nodes/{node}/move` with `{parent_id, before}` and If-Match. An item keeps its kind: a Story goes under another Epic, a Subtask under another Story, an Epic only reorders. Everything below it moves with it. It keeps its `ref`, so a published item's move is a parent change in the next review, and Jira gets it only through an approved publish. A reorder changes only INPROOM's order and leaves an approval valid. A removed parent is refused (422 `INVALID_PARENT`); a parent that is unknown or in another project is 404.
- **Copy:** `POST …/nodes/{node}/copy` with `{parent_id, before, children}` and an Idempotency-Key (201). The copy is a new hand-made draft with new refs and no link to the original's Jira issue. It is refused when any copied item was written from a source the person can no longer see (409 `SOURCE_HIDDEN`).
- **Restore:** `POST …/nodes/{node}/restore` with If-Match. It brings back everything removed together with the item, last among its siblings (revision cause `restored`). Its parent must be in the tree (409 `PARENT_REMOVED`, with `parent_id`: restore that first). A published item was unlinked by its removal, so the next approved review creates a new issue for it. Items removed before migration 0055 come back with what the same person's removal took below them at the time.
- **On the page:** "Move up", "Move down", "Move to" and "Copy" on the chosen item; "Removed items" lists what can be restored. "Removed items" shows 100 a page, with "Next removed items". Ticked items are restored in one bulk request, with one restore per removal (removed-list rows carry `removal_id`), parents first (INPROOM-349).

## Bulk changes

`POST …/breakdown/batch` with `{operations: [...]}`: up to 200 `move`, `edit`, `remove` and `restore` operations, each naming the item's `version`. They run in one transaction with the single-item code. The first refusal undoes everything; its error names the operation (`operation`, counted from 0) and its detail starts "Operation i (op): ". On the page, tick items and use the bar above the tree to move them under one new parent or remove them. Restoring several removed items uses the same route.

## Large trees

- `GET …/breakdown/nodes` ([breakdown_browse.py](../../apps/api/app/modules/breakdown_browse.py)) returns one page (`limit` up to 500, `after` cursor) of one level (`parent`, Epics when left out), a search (`q`: title, ref or Jira key, never a withheld title) or the removed list (`removed=true`). Rows carry `child_count` and `path`. Each page uses a fixed number of queries. `kind=story|subtask` without a parent lists every item of that kind. A bad cursor is 400 `INVALID_CURSOR`; `parent` with `q` or `removed` is 422 `INVALID_QUERY`.
- `GET …/breakdown/nodes/{node}` reads one item with its path.
- `GET …/breakdown?include_nodes=false` returns the tree without its items, with `node_count`.
- **The page:** a tree of up to 200 items opens fully, as before. A larger one shows Epics first, 100 at a time, opens items on demand (200 children at a time, with "Next Stories under …" and "First Stories under …"), offers "Find an item" (50 hits a page, "Next results"), and shows only the write plan's count (the review lists each item).
- **Conflicts:** a 412 on an edit or move shows what the other person changed (field, was, now). "Apply mine on top" retries with the current version; "Keep theirs" discards the change.

## Matching (MIGRATION projects)

- **Candidates** are present inventory issues of a compatible type: epics for an Epic, standard issues for a Story. Issues under the parent's matched Jira issue come first. Within each group, hybrid knowledge-search hits over the synced Jira issues come first (keyword, plus semantic when the model policy and the embedder allow it), then title overlap. One candidate per key, at most 10.
- **Secured issues never appear.** The scan records each issue's Jira security level. An issue whose level the source's security policy does not serve (INPROOM-188), or whose synced copy is not visible, is never a candidate, never sent to the model, and refused as a decision's key.
- **The classification cap applies** (INPROOM-322). While the migrated Jira source is classified above the project's cap, matching has no candidates and makes no model call. The plan shows `CLASSIFICATION_EXCEEDS_PROJECT`, reuse and update decisions are refused (`UNKNOWN_JIRA_ISSUE`), and stored matches are shown without issue details. Matching works again once the policy or the cap allows the source.
- **`breakdown.match@1`** classifies each item as `reuse`, `update` (with the fields that differ), `create` or `conflict`. A deterministic pre-check overrides it: an exact normalized-title match is never `create`, it becomes `conflict`. A batch with no candidates makes no model call. Stored matches carry the candidates, the reasons and the issue as the inventory had it.
- **Unverified.** When matching cannot be trusted, items are stored as `unverified` with the reasons, and no model call is made. That happens with a stale inventory, a paused source or no write permission.
- **Decisions** (`POST …/nodes/{node}/match`, `If-Match` on the node's version):

| Decision | Effect |
|---|---|
| `reuse` + `jira_key` | The node is that issue (origin `imported`). The publisher creates only its new children, under the real Jira parent (plan items carry `parent_jira_key`) |
| `update` + `jira_key` | The node is that issue; its scope changes (`changes` lists the differing fields) |
| `create_anyway` + `reason` | A new issue after all. A later decision gives the node its earlier origin back |

Reuse and update pin the issue's `updated` from the inventory. The codes are `JIRA_KEY_REQUIRED`, `UNKNOWN_JIRA_ISSUE` (unknown, incompatible type, or secured), `REASON_REQUIRED` and `CANNOT_MATCH` (Subtasks follow their Story). A whole-tree `match` run takes nodes never matched, unverified, or resembling an issue without a decision (409 `NOTHING_TO_MATCH` otherwise). Send `node_id` to match one node again.

## The write plan (preview)

`GET …/breakdown/plan` lists, per node, the action (`create`, `update` or `reuse`), the Jira issue type, the parent and the blockers. It always reports `jira_writes: 0`.

| Blocker | Scope | What to do |
|---|---|---|
| `NO_TARGET`, `SCHEMA_UNAVAILABLE` | tree | Link a Jira project, then discover its schema |
| `SOURCE_PAUSED` | tree | Resume, include or reconnect the Jira source |
| `PROJECT_READ_ONLY` | tree | Set the project's Jira write mode in its settings |
| `NO_WRITE_PERMISSION` | tree | Grant the credential Create Issues, then discover again |
| `SCHEMA_CHANGED` | tree | Review the nodes' checks, then confirm the target again (`PUT target`) |
| `EMPTY_TREE` | tree | Add or accept nodes |
| `INVENTORY_STALE` | tree (MIGRATION) | Scan Jira again. Causes: no confirmed baseline, a failed, outdated or old scan, a scan without security levels, Jira changes synced after the scan, or a target other than the migrated project |
| `CLASSIFICATION_EXCEEDS_PROJECT` | tree (MIGRATION) | Adjust the Jira source's policy or the project's classification cap, then match again |
| `SOURCE_HIDDEN` | node | The item was written from a source you may no longer see: restore access, or regenerate it from the current baseline |
| `MATCH_REQUIRED` | node (MIGRATION) | Run matching, after fixing what makes it unverified |
| `MATCH_DECISION_REQUIRED` | node (MIGRATION) | Reuse, update or create anyway |
| `REMOTE_CHANGED` | node (MIGRATION) | The reused or updated issue changed or disappeared in Jira: review it, then decide again |
| Validation codes | node | Fill the required Jira fields, or rediscover the schema |

## Roles

| Permission | Project roles | What it allows |
|---|---|---|
| `project.read` | everyone in the project, auditors | read the tree, revisions, runs and the plan |
| `project.requirements.edit` | project admin, product owner, tech lead, developer | add and edit nodes, change the target, start runs, decide suggestions and matches |

Runs act as the person who asked. A person who loses edit rights mid-run fails the run with `ACCESS_REVOKED`. See the [RBAC matrix](../security/rbac-matrix.md).

## Error codes

| Code | Status | What to do |
|---|---|---|
| `BREAKDOWN_NODE_NOT_FOUND`, `BREAKDOWN_RUN_NOT_FOUND`, `BASELINE_NOT_FOUND`, `JIRA_SOURCE_NOT_FOUND` | 404 | Check the id. Ids from another project or tenant are 404 too |
| `PRECONDITION_REQUIRED`, `PRECONDITION_FAILED` | 428, 412 | Send `If-Match`. On 412, reload and redo |
| `PROJECT_ARCHIVED` | 409 | Restore the project; the tree stays readable |
| `NOTHING_TO_BREAK_DOWN`, `NODE_REQUIRED`, `CANNOT_EXPAND`, `RUN_IN_PROGRESS`, `RUN_NOT_FINISHED` | 409, 422 | See Runs and suggestions |
| `SUBTREE_CHANGED`, `ISSUE_STILL_LINKED`, `LINK_WITHHELD`, `TOOL_PROVIDER_UNAVAILABLE` | 409, 503 | See Removing an item. Nothing was removed |
| `PUBLISH_UNSETTLED` | 409 | The item may be in Jira: its last write has no known result. Publish again, or settle it on the Publish page, then remove it |
| `PARENT_NOT_ACCEPTED`, `SUGGESTION_SETTLED`, `SUGGESTION_STALE`, `SOURCE_HIDDEN`, `UNKNOWN_FIELD`, `NOTHING_TO_CHANGE` | 409, 422 | Accept the parent first, reload, regenerate, or generate again with the current sources |
| `INVALID_PARENT`, `INVALID_POSITION`, `PARENT_REMOVED`, `NOT_REMOVED`, `INVALID_CURSOR`, `INVALID_QUERY` | 400, 409, 422 | See Moving, copying and restoring, and Large trees. In a bulk change, `operation` names the refused one; nothing was applied |
| `NOT_A_MIGRATION_PROJECT`, `NOTHING_TO_MATCH`, `CANNOT_MATCH`, `JIRA_KEY_REQUIRED`, `UNKNOWN_JIRA_ISSUE`, `REASON_REQUIRED` | 409, 422 | See Matching |
| Run `error.code`: `ACCESS_REVOKED`, `PROJECT_ARCHIVED`, `NOTHING_TO_BREAK_DOWN`, `MODEL_*` | on the run | Restore access, restore the project, or follow the [model gateway](model-gateway.md)'s action. Then start the run again: completed steps' suggestions stay |

## Telemetry

- **Audit events.**
  - `breakdown_node` targets: `breakdown.node.created`, `breakdown.node.updated`, `breakdown.node.removed` (one per item, naming the item it went with) and `breakdown.match.decided`. `breakdown.target.updated` is recorded on the tree.
  - `breakdown_run` targets: `breakdown.run.queued`, then, recorded by the system as the job, `breakdown.run.succeeded` or `breakdown.run.failed` (outcome FAILED, with the code).
  - `breakdown.suggestion.decided` for each accept or reject.
- **Job lines.** `sync.job` with `source_kind: breakdown` and the run id as `source_id`. The result is `{step, added}`, `{succeeded}`, `{failed}` or `{skipped}`.
- **Model calls.** `breakdown.outline@1`, `breakdown.detail@1` and `breakdown.match@1` on the gateway, as the requester. The run's `calls` lists each step's call id.

## Deploy and rollback

- **Migration 0048** adds the five `breakdown_*` tables with forced RLS, and the `breakdown` job kind. **Migration 0049** adds `migration_issues.security_level` and the `match` run action. Upgrade with `make migrate`, then rescan migration projects: an inventory scanned before 0049 counts as stale for matching.
- **Migration 0054** adds `removed_at`, `removed_by` and `removed_reason` to `breakdown_nodes`. Downgrading it puts removed items back in the tree.
- **Rollback** with `alembic downgrade 0048` (keeps past match runs as history, refuses new ones) or `0047` (drops the tree and everything in it: export first).
- **Without a model,** runs fail with `MODEL_NOT_CONFIGURED`. The tree, manual nodes, edits, decisions and the plan still work.
- **Prompts** are locked in `evals/prompts.lock.json`. A prompt change needs a passing `make eval-models` report.

## Tests

| Suite | What it proves |
|---|---|
| `tests/test_breakdown_unit.py`, `tests/test_breakdown_match_unit.py` | Refs, validation, plan building, candidate ranking, the title pre-check, the answer checks |
| `tests/test_breakdown_tree_integration.py` | Nodes, revisions, parents, schema checks, plan blockers |
| `tests/test_breakdown_remove_integration.py` | Removing an item and what is below it: live Jira checks, the confirmed list, stale approvals, coverage, suggestions, retries |
| `tests/test_breakdown_move_integration.py`, `tests/test_breakdown_restore_integration.py`, `tests/test_breakdown_browse_integration.py` | Moves, copies, restore, the bulk route, paged reads and search (with 1,530 items and a query count) |
| `tests/test_breakdown_generation_integration.py` | Generate, expand, regenerate with human edits, failures, retries, hidden sources, roles |
| `tests/test_breakdown_migration_integration.py` | Matching, decisions, stale inventory, remote changes, paused source, permission, secured issues |
| `tests/test_breakdown_resilience_integration.py` | Outages, timeouts, malformed answers, a worker stopped mid-run, a step finished by another execution, a source hidden mid-run, concurrent edits, duplicate requests, suggest-missing told what is already proposed |
| `tests/test_breakdown_qa_fixes_integration.py`, `tests/test_breakdown_classification_integration.py` | QA fixes INPROOM-317 to 322: hidden sources in the plan, revisions and model inputs; acceptance only after the run; reconciled children; grounded nested criteria; the classification cap in matching |
| `tests/security/test_breakdown_security.py` | Cross-project and cross-tenant parents, runs, baselines and decisions; prompt injection; secrets scrubbed before the model |
| `tests/security/test_rbac_matrix.py`, `test_tenant_isolation.py` | Every route, every actor, every tenant |
| `apps/web/e2e/breakdown.spec.ts` | The browser journeys, with axe (WCAG 2.1 AA) in each state |
| `apps/web/e2e/breakdown-hierarchy.spec.ts` | Move, conflict, restore and bulk move by hand; 1,530 items opened lazily and searched, with axe |
