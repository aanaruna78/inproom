# Sprint board (INPROOM-51)

A project's sprints, from what the Jira sync keeps:
- progress by status category, with Jira's own status names;
- allocation per assignee, and per team when the source maps a Team field;
- carry-over from earlier sprints;
- how fresh the data is.

The board never calls Jira. It opens while Jira is down and says how old its data is. Issues a reader may not see are only counted, with a reason, and never named.

- **Sync:** the Jira sync handler ([handlers.py](../../apps/api/app/sync/handlers.py)) reads boards, sprints and sprint members ([sprints/sync.py](../../apps/api/app/sprints/sync.py)), and stores one fact row per issue.
- **Routes:** `/v1/projects/{project}/sprints…` ([sprints/board.py](../../apps/api/app/sprints/board.py)), permission `project.read`.
- **Page:** Project → Sprints (`/projects/{project}/sprints`).
- **Tables** (migration `0056_sprints`), all tenant-scoped under forced row-level security:
  - `jira_sprints`: one row per sprint and source;
  - `jira_issue_facts`: one row per issue and source;
  - `jira_sprint_reads`: one row per source, recording the last sprint read and the last full sync.

## Data flow

```mermaid
flowchart LR
  J["Jira agile API: boards, sprints, sprint issues"] --> R["sprint read, in every Jira sync"]
  I["Jira issues, as synced"] --> F["issue facts: type, parent, status, category, assignee, points, team, sprints"]
  R --> S["jira_sprints and jira_sprint_reads"]
  F --> T["jira_issue_facts, withheld rows blanked"]
  S --> A["sprint board API"]
  T --> A
  A --> P["Sprints page"]
  P -->|"Refresh now"| Q["reconcile: queue a sync"]
```

- **The sprint read** happens in every Jira sync, after discovery:
  - it reads the source's boards, then every scrum board's sprints;
  - a sprint that two boards show is kept once, under the board that owns it (`originBoardId`);
  - for each active and future sprint, it reads which issues are in it, from every Jira project.
  - Issues in this project's Jira source are stored on the sprint (`issue_ids`). Issues of other projects are only counted (`outside_count`).
  - Closed sprints are not re-read; their members come from the issue facts.
  - If the read fails, the error is recorded (`error_code`, `error_message`), and the sprints from the last successful read stay. The sync itself does not fail, on incremental and full runs alike (INPROOM-354).
  - Boards are read once per run, here. A full sync's schema discovery reuses what this read listed. When the read was refused, the schema keeps its last boards and sprints, so a refusal is never a schema change. Selecting a source while boards are refused also succeeds: its boards are recorded at the next full sync that can read them. Failures reading the project, permissions, statuses or issues still fail the sync.
  - A sprint no longer in Jira is marked deleted and not shown.
- **Issue facts** are written in the same transaction as the synced issues.
  - An incremental sync updates the issues it read; a full sync rebuilds them all and stamps `facts_full_at`.
  - Until a full sync has run since migration 0056, `facts_ready` is false, and the page asks for a refresh. Refresh then queues a full sync.
- **Withheld issues.** An issue the source's security policy withholds is stored with `withheld = true` and every detail column NULL (a check constraint enforces it).
  - The board counts withheld issues and never names them.
  - A stricter policy blanks the facts at once (`reevaluate_security`), without a new sync.
- **Purging a project** deletes its sprint rows (`purge_project` reports `sprint_rows_deleted`).

## What the board shows

- **Default sprint:** for each scrum board, the newest started active sprint, else the next future one, else the last closed one. Future and closed sprints, and other boards' sprints, can be chosen.
- **Categories.** To do, In progress and Done come from Jira's status category, with each raw status name and its count, so a team's own status (e.g. "Waiting for QA") shows under its category. A closed sprint shows each issue's current status.
- **Allocation:**
  - per assignee, by name, with Unassigned last;
  - per team, when the source maps a Team field (detected at the next full sync, by the Atlassian team type or a custom field named "Team"), with No team last.
  - Each count links to the matching issues. No team is not a filter.
  - Issues without points count as "not estimated".
- **Carry-over:** an issue that was also in an earlier closed sprint of the same board. The issue list names those sprints.
- **Not shown,** as counts only:
  - withheld by the security policy;
  - in the sprint, in another Jira project outside this project's sources;
  - in the sprint in Jira, not synced yet.

  The last two are not read for closed sprints.
- **Freshness:** for the sprint's source, it shows:
  - the source's health;
  - the time of the last successful sync ("issues as of");
  - when the sprint list was last checked, and the last read's error, explained from [errors.py](../../apps/api/app/sync/errors.py);
  - when this sprint's members were last read;
  - when the next sync is due.
- **Refresh now** appears only with `project.source.manage`. It uses the reconcile route, and requests a full sync when the facts are not ready.

## API

| Route | Returns |
|---|---|
| `GET …/sprints` | each Jira source's freshness, and its scrum boards with their sprints and `default_sprint_id` |
| `GET …/sprints/{sprint}` | the sprint, its board, its source's freshness, `issues_read_at`, totals by category, statuses, assignees, teams (`null` when Team is not mapped), `carried_over` and `hidden` |
| `GET …/sprints/{sprint}/issues` | the sprint's visible issues, filtered by `category`, `assignee` or `unassigned`, and `team`; paged by `cursor` (`limit` 1 to 200, default 50), ordered by category, then by Jira issue id |

Each request runs a fixed number of queries, whatever the number of issues.

| Error | When |
|---|---|
| 404 `SPRINT_NOT_FOUND` | the sprint is not one of this project's sources' kept sprints (or was deleted in Jira) |
| 400 `INVALID_CURSOR` | the cursor was not issued by this route |
| 422 `INVALID_QUERY` | both `assignee` and `unassigned` were given |

A reader without `project.read` gets 403. The `authorize` guard audits the denial.

## Telemetry

The sync job's result includes `sprints`:
- `facts`, `facts_deleted`, `sprints` and `sprints_deleted` (rows written);
- `sprint_read`: `ok` or the error code;
- `sprint_read_seconds`.

## Tests

- Unit: [test_sprint_sync_unit.py](../../apps/api/tests/test_sprint_sync_unit.py) covers the fact mapping, dates and team values.
- Integration:
  - [test_sprint_sync_integration.py](../../apps/api/tests/test_sprint_sync_integration.py) covers paging, re-runs and deletions, refused and timed-out reads, the security policy, purge and tenant isolation;
  - [test_sprint_board_integration.py](../../apps/api/tests/test_sprint_board_integration.py) covers the list, summary, issues, filters, cursor and query counts.
- Security: the RBAC matrix and tenant isolation (`sprints` routes).
- Browser: [sprints.spec.ts](../../apps/web/e2e/sprints.spec.ts), against the fake Jira's SPR scenario (`POST /_fake/sprint-scenario`) and agile faults (`POST /_fake/agile-fault`).
