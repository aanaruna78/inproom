# Publishing the breakdown to Jira (INPROOM-49)

A project admin or product owner publishes the [approved breakdown](breakdown-review.md) to Jira: exactly the approved items, each one once, parents first. Every check runs before anything is written. Each item is one [tool broker](tool-broker.md) write, with its own ledger row, evidence chain and receipt. A retry, a duplicate request, a restart or a resume never sends a done item again, and nothing a person changed in Jira is overwritten.

- Routes: `/v1/projects/{project}/breakdown/publish…` ([breakdown_publish.py](../../apps/api/app/modules/breakdown_publish.py)).
- The job: `breakdown_publish` ([publish_job.py](../../apps/api/app/breakdown/publish_job.py)). The Jira write adapter: [jira_write.py](../../apps/api/app/tools/jira_write.py).
- The process: the reserved built-in `breakdown-review@2` ([processes/breakdown-review@2.yaml](../../apps/api/processes/breakdown-review@2.yaml)): prepare → review → **publish** (product owners; tool `jira.write`) → published.
- The page: Project → Breakdown → Review → Publish (`/projects/{project}/breakdown/publish`).

## The flow

```mermaid
flowchart LR
  A["approved review (breakdown-review@2, stage publish)"] --> P{"POST publish: preflight"}
  P -->|"any check fails"| R["409 PUBLISH_PREFLIGHT_FAILED, nothing written"]
  P -->|"all pass"| N["run + items (tree order), tree locked"]
  N --> J["job: next item whose parent is done"]
  J --> B["broker write: one item"]
  B -->|"done"| J
  B -->|"refused"| F["failed, children blocked"]
  B -->|"rate limit or unavailable"| W["waiting until retry_at"]
  B -->|"unknown, not found by lookup"| H["held: an admin settles it"]
  B -->|"gate: stale approval, lost rights"| S["stopped"]
  W --> J
  H -->|"settle found or not_sent"| J
  J -->|"nothing left"| E["finished (all done ends the publish stage)"]
```

## Preflight

`POST …/breakdown/publish` (`project.requirements.approve`: project admins and product owners; Idempotency-Key) with `{review_id, submission, proposal_sha256, skip}`. Each check below must pass before anything is written. Otherwise the answer is 409 `PUBLISH_PREFLIGHT_FAILED`, with `checks` listing each check, whether it passed, and why not:

| Check | Fails when | What to do |
|---|---|---|
| `approval` | The approval is not fresh now (`breakdown_review.approved`: a newer review, an edit, a source change, expiry, the approvers' rights), or the request names another review, submission or hash | Review the current version and accept it; publish what the review shows |
| `process` | The review ran on `breakdown-review@1` (approved before publishing existed), the instance is held, or it is not on the publish stage | Submit again and have it accepted; settle the hold; reload |
| `write_mode` | The project is `read_only` or `draft_only` | Set the write mode to `approved_writes` |
| `approval_policy` | `approvals.required_scopes` does not include `requirement` | Add `requirement` to the project's required approval scopes |
| `skip` | A skipped ref is not an item of this approval | Skip only listed items |
| `connection`, `jira_project` | The Jira connection cannot be used, or the project cannot be read | Fix the connection on the Jira source page |
| `issue_types` | A create uses an issue type the project no longer has | Fix the Jira project, or rebuild the breakdown and submit again |
| `required_fields` | Jira now requires a create field an item does not set | Fill it in the breakdown and submit again |
| `jira_permissions` | The connection's account lacks `CREATE_ISSUES` (creates) or `EDIT_ISSUES` (updates) | Ask a Jira admin |

Then the run is created, or the review's run is resumed (below). A new run refuses an approval that would create an item already in Jira from an earlier run (409 `ITEM_ALREADY_PUBLISHED`). The answer is 202 with the receipt, audited as `breakdown.publish.started` or `breakdown.publish.resumed`. A retry with the same Idempotency-Key answers the same. Concurrent requests make one run (one open run per review, under the tree lock).

## Items and states

The run lists every approved item in tree order: `ref`, `parent_ref`, `node_id`, `action` (create, update or reuse), `state`, `jira_key`, `link`, `code`, `reason`, `details`, `retry_at` and `attempts`.

| State | Meaning |
|---|---|
| `pending` | Not sent yet |
| `skipped` | Left out by the publisher, or under a skipped parent. Never sent |
| `done` | In Jira: created, updated or reused. The node gets `published_key` |
| `waiting` | Jira rate-limited it or was unavailable: sent again at `retry_at` |
| `failed` | Jira refused it, for good: `code` and `reason` say why. A conflict has `details.conflicts` |
| `blocked` | Its parent failed or is blocked (`PARENT_FAILED`): never sent until the parent is done |
| `held` | Jira may or may not have it: a project admin settles it |

Run statuses: `running`, `waiting`, `held`, `stopped` (with `error`), `finished`, `finished_with_failures`. A finished run whose every item is done ends the publish stage. A run with skips leaves the stage open, so a later run can send the rest.

The tree is locked while a run is `running`, `waiting` or `held`: every write to it, and a new submission, answers 409 `PUBLISH_IN_PROGRESS`. The receipt is `GET …/breakdown/publish/{run}` (readers). Items written from sources the reader cannot see are withheld. `GET …/breakdown/publish` lists the runs, newest first.

## The job

`breakdown_publish` runs at most 50 items per job and enqueues itself for the rest. Each step, under the run lock:

1. It stops the run (`ACCESS_REVOKED`) if the publisher may no longer publish (their project roles are checked again every step), and with `APPROVAL_STALE` if a newer review of the tree exists.
2. It carries skips and blocks down to children, then picks the next item whose parent is done. While an item is held, or waits for its `retry_at`, nothing else is sent.
3. It sends the item through the broker as the publisher (`part` = the item's ref). The broker checks every gate again (write mode, the INPROOM-43 approval with its sources, expiry and approvers' rights, the stage and its tool), writes the ledger row and evidence, sends, and records the result. A child names its parent by `ref`; the broker resolves it to the key the parent's succeeded write returned.

Outcomes:

- **Done:** the key and link are stored, and the node's `published_key` is set. This key is not approved content, so it never makes the approval stale.
- **Refused** (`TOOL_WRITE_FAILED` with the adapter's code): the item fails and its children are blocked. The rest go on.
- **Not sent** (429, 503, or Jira unreachable before sending): the item waits. `retry_at` is Jira's Retry-After, or else a backoff of 30, 60, 120, 240 and 480 seconds. **The whole run waits with it**, because every item goes to one Jira project with one rate limit: nothing else is sent before `retry_at` (INPROOM-336). The job is queued for then; the worker never sleeps. After 5 waits the item fails as `JIRA_UNAVAILABLE`.
- **In progress** (another send of the same write is under way): the item waits too.
- **Unknown** (a read timeout, a dropped connection, or 500, 502 or 504 after sending): the broker looks the item up by its write key (the `inproom.operation` issue property). If found, it is done (`found_by_lookup`). If not, the item and the run are held, and the instance is held (`PROCESS_EFFECT_UNKNOWN`).
- **Gate** (a stale approval, writes disabled, lost rights, a held instance, …): the run stops with the reason. The item stays pending, so a resume after fixing it sends it.

Telemetry: a `breakdown.publish.item` log line per item (run, item, action, outcome, code, latency_ms), and `breakdown.publish.finished` with the counts (`n_created`, `n_updated`, `n_reused`, `n_failed`, `n_waiting`, `n_held`, …). There is also `breakdown.publish.stopped`.

## Resuming

`POST …/breakdown/publish` again for the same review resumes its run: failed, blocked, waiting and held items become pending again, and done items are kept. An item that failed for good is sent as a **new write** (its own ledger key, `…:<ref>~2`), because Jira refused the first one and nothing was written. A changed `skip` applies to the items not yet done. Skipping an item already in Jira is refused (409 `ITEM_ALREADY_PUBLISHED`). A finished run with the same skips answers 200 and changes nothing.

## Settling a held item

`POST …/breakdown/publish/{run}/items/{ref}/settle` (`project.settings.update`: project admins) with `{outcome, jira_key?, reason}`:

- **`found`** with `jira_key`: the key is checked in Jira. It must exist under that key (not moved), be in the target project, and have the approved issue type and summary for a create (for an update or reuse, it must be the approved issue). Otherwise the answer is 409 `SETTLE_KEY_MISMATCH` with why. Then the effect is settled as succeeded with that key (on both ledgers), the item is done, and the run goes on.
- **`not_sent`**: the effect is settled as "send again" (INPROOM-44). The item is pending and is sent once more.

Either way the instance hold is released and the job is enqueued. Audited as `breakdown.publish.settled`, with a `settled` record on the item's evidence chain. Settling anything but a held item answers 409 `PUBLISH_NOTHING_TO_SETTLE`.

## Publishing again after edits

A review submitted after some of the tree is in Jira knows which nodes are there (INPROOM-334). A node an earlier approval created or updated is:

- a **reuse** of its issue when it is as it was published (nothing is sent; the issue is checked);
- an **update** of its issue when it was edited since, with only the changed fields. Each field's current value is the one that was published, so a person's edit in Jira since then is a `JIRA_CONFLICT`, never overwritten. What was published is every earlier create and update applied in order (INPROOM-338), so a field no later update touched keeps its published value. A field taken out of the node is cleared in Jira. A field set for the first time is a conflict if Jira already holds a value, including one Jira filled by default: skip the item, or take the field out of the node.

What a person decided about a change made in Jira counts too, and so does the parent: see [tracing the breakdown](breakdown-trace.md) (INPROOM-50).

New nodes are created under their parents' real keys. So after a partial publish, correct the failed nodes, submit, approve and publish: the done items are reused and only the rest is sent. The approval being used is checked against the tree without its own run's publishing, so publishing never makes it stale midway.

## Conflicts and MIGRATION

- **Reuse** checks that the issue is still there, in the project, as one of the issue types its kind maps to: a deleted issue gives `ISSUE_NOT_FOUND`, a moved one gives `ISSUE_MOVED` (a moved key is never followed), and one whose type changed (an Epic that became a Story) gives `ISSUE_TYPE_CHANGED` (INPROOM-337). Its children are blocked. An update makes the same checks first.
- **Update** sends only the approved fields, with their new values. If any of them changed in Jira after approval (the live value differs from the value the approval saw), or the issue's `updated` time is later than the one the approval saw at all, to the millisecond (INPROOM-335), nothing is sent. The item fails with `JIRA_CONFLICT`, and `details.conflicts` holds `{field: {approved_current, live, new}}`. Its children are blocked; the rest go on. Edit the breakdown and submit it again, or resume with the item skipped.

## Audit and evidence

- Audit: `breakdown.publish.started`, `.resumed`, `.item` (each outcome), `.settled`, `.stopped` and `.finished`. Denials are audited by the broker and approvals.
- Evidence ([audit and evidence](audit-evidence.md)): one chain per item write (`write:<proposal>:jira.write:<ref>`, with `~N` for a later attempt): the proposal and approval as used, the send, then the result (or the settlement). `GET …/evidence/{chain}` recomputes its integrity.

## Errors

| Code | Status | Meaning |
|---|---|---|
| `PUBLISH_PREFLIGHT_FAILED` | 409 | A check failed; nothing was written (`checks`) |
| `ITEM_ALREADY_PUBLISHED` | 409 | A skip of a done item, or an approval from before INPROOM-334 that would create a published item again |
| `PUBLISH_IN_PROGRESS` | 409 | The tree is being published: no edits or submissions |
| `PUBLISH_RUN_NOT_FOUND`, `PUBLISH_ITEM_NOT_FOUND` | 404 | No such run or item in this project |
| `PUBLISH_NOTHING_TO_SETTLE` | 409 | The item is not held, or its write is not the unknown one |
| `SETTLE_KEY_MISMATCH` | 409 | The key is not this item in Jira |
| `SETTLE_KEY_REQUIRED` | 422 | `found` needs `jira_key` |
| `TOOL_PROVIDER_UNAVAILABLE` | 503 | Jira could not be reached to check a settle |
| `PROCESS_RESERVED` | 409 | The generic tool route never writes for the breakdown's process |

Item codes: `JIRA_CONFLICT`, `JIRA_FIELD_INVALID`, `JIRA_FORBIDDEN`, `ISSUE_MOVED`, `ISSUE_NOT_FOUND`, `ISSUE_TYPE_CHANGED`, `PARENT_FAILED`, `JIRA_UNAVAILABLE`, `TOOL_PROVIDER_UNAVAILABLE`, `TOOL_WRITE_IN_PROGRESS` and `PROCESS_EFFECT_UNKNOWN`. Run stops: `APPROVAL_STALE`, `ACCESS_REVOKED` and the broker's gate codes.

## Limits

- Jira Cloud only: descriptions are Atlassian Document Format (`JIRA_SERVER_UNSUPPORTED` otherwise).
- At most 500 skips per request. Each job runs at most 50 items, then enqueues itself again.
