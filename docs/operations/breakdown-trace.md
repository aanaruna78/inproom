# Tracing the breakdown to Jira and back (INPROOM-50)

Follow an approved requirement from the passage it was written from, through its Epics, Stories and Subtasks, to the Jira issues they were [published](breakdown-publish.md) as, and back. When someone edits, deletes or moves one of those issues in Jira, the item shows it and a contributor decides. A person's Jira edit is never silently overwritten, and the breakdown never changes by itself.

- Trace reads: [breakdown_trace.py](../../apps/api/app/modules/breakdown_trace.py). Decisions: [breakdown_links.py](../../apps/api/app/modules/breakdown_links.py).
- The check job and the difference rules: [breakdown/links.py](../../apps/api/app/breakdown/links.py). What INPROOM knows Jira holds: [breakdown/published.py](../../apps/api/app/breakdown/published.py).
- The page: Project → Breakdown → Traceability (`/projects/{project}/breakdown/trace`). The Breakdown page marks items that are changed, missing or moved.

## The flow

```mermaid
flowchart LR
  P["publish run ends"] --> J["check job: read the linked issues live"]
  S["Jira sync found a linked issue changed or gone"] --> J
  C["Check now"] --> J
  J --> D{"same as published or decided?"}
  D -->|"yes"| OK["in_sync"]
  D -->|"no"| X["changed, missing or moved"]
  X -->|"take"| T["the item gets Jira's value"]
  X -->|"keep"| K["the next review proposes ours"]
  X -->|"unlink"| U["the next approved review creates a new issue"]
  X -->|"remove"| R["a missing or moved item leaves the breakdown"]
```

## Routes

| Route | Who | What |
|---|---|---|
| `GET …/breakdown/trace` | readers | Requirements with citations, items, approvals, issues and differences, plus coverage. Filters: `baseline_id`, `requirement`, `jira_key`, `state`. Pages with `limit` and `cursor`. Never calls Jira |
| `POST …/breakdown/trace/check` | contributors | Queues a check of every link (202). Joins one already queued |
| `POST …/breakdown/nodes/{node}/link/decisions` | contributors | `{choice: take or keep, fields: {name: seen_sha256}}` with If-Match |
| `POST …/breakdown/nodes/{node}/link/unlink` | contributors | Only when a live read confirms the issue is missing or moved, with If-Match |

## States

| State | Meaning |
|---|---|
| `unchecked` | Published, not read back yet |
| `in_sync` | Every tracked field is as published or as decided |
| `changed` | Some tracked fields differ. Each is listed with both values |
| `missing` | Jira has no such issue: deleted, or no longer visible to the connection's account |
| `moved` | Jira answers under another key or project. The new key is shown when Jira reveals it, and never followed |
| `withheld` | The issue is under a Jira security level the source does not serve. No value is kept |
| `unlinked` | A person dropped the link |

**Tracked:** the fields INPROOM wrote, the parent and the issue type. Jira's status is shown for information and is never a difference. For an existing issue that was only reused, INPROOM wrote no field, so only its parent, its type, deletion and moves are tracked.

## Decisions

Each decision names the Jira value that was seen by its hash (`seen_sha256`), so it cannot apply to a value nobody looked at. The issue is read from Jira first: if it changed since the last check, nothing is decided, and the page shows the newer value (INPROOM-343). Nothing is sent to Jira. Any approval from before a decision is stale.

- **Take Jira's value:** the item gets it as a human edit, with a revision (`jira_taken`), and there is nothing to send.
  - **Description:** Jira's text cannot be split back into our sections. Jira's description stands and the sections stay as they are. Editing any section later proposes our description again.
  - **Parent:** the item moves under the item published as that issue. If that issue is outside the breakdown, Jira's parent stands and the item stays where it is.
- **Keep ours:** the item is unchanged. The next review shows the Jira value being replaced, and it is sent after approval. If Jira changes again first, that item fails with `JIRA_CONFLICT`.
- **Unlink:** the next approved review creates exactly one new issue. Its published children are moved under the new issue in the same run.

- **Remove the item** instead of unlinking it, when it is no longer wanted: see [Removing an item](breakdown.md#removing-an-item).

An item matched to an existing issue in a MIGRATION project is decided by scanning Jira and matching it again (`MATCH_DECIDES`).

## Coverage

- **No Story or Subtask:** nothing that delivers the requirement was written. An Epic only groups, so it does not count.
- **Not in Jira yet:** it has Stories or Subtasks, and none of them is published.

Gaps are counted on the newest baseline of each draft the breakdown uses. Requirements the reader may not see are counted as withheld, never as gaps.

## What a reader sees

Everything follows what the reader may see at that moment. A requirement citing a hidden source keeps its number and loses its text and citations, and the items written from it are withheld. An issue's values are withheld when its Jira source is classified above the project's limit.

## Errors

| Code | What to do |
|---|---|
| `REMOTE_CHANGED_AGAIN` (409) | Jira changed since the value was shown. The answer has the newer value, and a reload shows it: compare and decide again |
| `NO_DIFFERENCE` (409) | Someone decided already, or Jira matches again. Reload |
| `ISSUE_STILL_LINKED` (409) | The issue is in Jira, so unlinking would create a second one. Check again |
| `LINK_WITHHELD` (409) | The reader may not see this issue's values now |
| `TREE_IN_REVIEW`, `PUBLISH_IN_PROGRESS` (409) | Decide once the review is settled or the run has ended |
| `VALUE_NOT_SUPPORTED` (422) | Jira's value is not plain text that fits the item. Keep ours, or change it in Jira |
| `FIX_IN_JIRA` (422) | Change the issue type back in Jira |
| `TOOL_PROVIDER_UNAVAILABLE` (503) | Jira could not be read. Nothing was decided or unlinked. Try again |

## When checks do not arrive

- **The last check is old:** a check that cannot read Jira keeps the last state and its time. A 429 waits for Retry-After in the queue. Look at the `breakdown_links` jobs in `sync_jobs`, and at the Jira source's health.
- **Every issue stays as it was:** the job skips a paused or disconnected Jira source, and a Jira project the account can no longer read. It never reports those issues as missing.
- **A check was lost:** the daily full Jira sync checks every link again.

## Telemetry

- **Log:** `breakdown.links.checked`, with the number of links per state and of skipped sources.
- **Audit:** `breakdown.link.checked` (only when the state or the differing fields change), `breakdown.link.check_asked`, `breakdown.link.decided` and `breakdown.link.unlinked`. They name fields, never values.
