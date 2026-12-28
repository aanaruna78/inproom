# Story readiness (INPROOM-52)

Readiness checks whether the stories of a sprint, or of a Jira source's backlog, are ready for a team to start. Every story gets one status, with the reasons and the evidence behind it:
- **Needs review:** a conflict with a project document, a dependency cycle, a blocker that is not done, a blocker the reader cannot see, or a possible dependency. Someone has to decide.
- **Needs clarification:** missing or untestable acceptance criteria, a thin description, no estimate, missing context, or an ambiguity. The product owner can answer it.
- **Ready:** nothing found that stops the team starting.

The status is computed. A product owner or project admin can mark a story ready anyway, with a reason, for the story as it is now. That override lapses as soon as the story changes in Jira.

Readiness reads what the Jira sync keeps and never writes to Jira. It treats Jira links and the parent as dependencies. A dependency the model suggests is only a finding.

- **Job:** the `readiness` job kind ([readiness/run.py](../../apps/api/app/readiness/run.py)), queued by a run.
- **Rules and graph:** [rules.py](../../apps/api/app/readiness/rules.py) and [graph.py](../../apps/api/app/readiness/graph.py).
- **Model check:** [model.py](../../apps/api/app/readiness/model.py) (the `stories.readiness@1` task) and [context.py](../../apps/api/app/readiness/context.py).
- **What a reader sees:** [view.py](../../apps/api/app/readiness/view.py).
- **Routes:** `/v1/projects/{project}/readiness/…` ([modules/readiness.py](../../apps/api/app/modules/readiness.py)).
- **Page:** Project → Readiness (`/projects/{project}/readiness`), also linked from each sprint on the sprint board.
- **Tables** (migration `0057_readiness`), all tenant-scoped under forced row-level security:
  - `readiness_runs`: one row per run;
  - `readiness_results`: one row per story and run, pinned to the record revision it read;
  - `readiness_findings`: each result's findings, with their citations;
  - `readiness_overrides`: overrides, kept when withdrawn or replaced.
  - The migration also adds `kind` and `links` to `jira_issue_facts`, and `links_full_at` to `jira_sprint_reads`.

## What is analysed

- **A sprint:** every issue in it. **A backlog:** the source's issues that are not done and are in no active or future sprint.
- **Only Story issues** (by the source's issue-type mapping) are analysed. The rest are counted (`not_analysed`).
- Issues withheld by their security level are counted (`hidden`), never named.
- **At most 200 stories per run,** the most recently updated first. The rest are counted (`left_out`).
- The links come from the Jira sync. Until a full sync has stored them (`links_full_at`), a run is refused with 409 `FACTS_NOT_BUILT`. Refresh now on the sprint board runs one.
- A run is pinned to each story's record revision. Asking again while an identical run (the same scope, on the same revisions) is queued or running returns that run.

## The checks

| Check | What it looks at | Leads to |
|---|---|---|
| Acceptance criteria | The mapped criteria field, else an "Acceptance criteria" section of the description. None, or one under 4 words or vague ("fast", "user friendly") with nothing measurable | clarification |
| Description | Under 10 words | clarification |
| Estimate | No story points. "Not checked" when the source maps no points field | clarification |
| Dependencies | "Blocks" links from both ends and the parent. A cycle (reported once), a blocker that is not done (with where it is planned: this sprint, a later one, another active one, none), a blocker the reader cannot see (only counted) | review |
| Links and project documents | The model task, when one is allowed (below) | per finding |

## The model check

`stories.readiness@1` runs for a story when a model route is configured for it and the project allows it:
- **Evidence, numbered and treated as untrusted:**
  - the story's summary, description paragraphs and criteria;
  - the summaries of its visible linked issues and parent;
  - up to 6 project documents (Confluence pages and uploads) that hybrid retrieval finds for the story's summary and criteria, as the requester may read them.
- **No relevant document:** the model is not asked, and the check reads "Not checked" with retrieval's reason.
- **Findings:**
  - `missing_context` and `ambiguity` lead to clarification;
  - `conflict` leads to review, and must cite both the story and the document;
  - `possible_dependency` leads to review. It is only a finding, never a dependency edge.
- **Citations:** every finding cites evidence items. A finding that still cites nothing valid after the repair is dropped and counted (`findings_dropped`).
- **Scrubbing:** everything sent is scrubbed of secrets, and so is every stored detail.
- **Evaluation:** the golden cases are in [evals/stories.readiness@1](../../apps/api/evals/stories.readiness@1/golden.json). The prompt is locked in [prompts.lock.json](../../apps/api/evals/prompts.lock.json). It has not been evaluated on a real model. A route to it, or a prompt change, needs a passing `make eval-models` report.

## Degraded modes

| What happens | The run | The page says |
|---|---|---|
| No model configured or routed, the project's policy refuses it, or the key is missing or unreadable | `succeeded` with `model.rules_only` {code, reason}. Nothing is searched or sent | "Rules only", and why |
| The provider is overloaded or unavailable | The job retries 3 times. Then the remaining stories get the rules only: `partial` with `model.degraded` | "Partly checked", and how many |
| The model budget is spent | The remaining stories get the rules only right away: `partial` | "Partly checked" |
| Any other refusal for one story (refused, invalid output, too large) | That story's context check reads "Not checked", with the reason: `partial` | The check's reason |
| The requester lost the right to run it, or the project was archived | `failed`, `ACCESS_REVOKED` | "The analysis failed" |
| The job gave up (dead) | Settled as `failed` when read or asked again | "The analysis failed" |

A retried job does not ask the model again for stories it already stored.

## Reading a story later

`GET …/readiness/stories/{issue_id}` returns the story's newest result in the project, as the reader sees it now:
- **Stale:**
  - the story is stale when its current record revision differs from the one the run read;
  - it is also stale when a cited document was replaced or is gone (each document citation stores its object and revision).
  - The page offers Analyse again.
- **Hidden:**
  - a finding that cites an issue now withheld or gone, or a document the project may no longer serve, is not shown, only counted;
  - dependencies on such issues likewise;
  - a cycle names only the issues still visible;
  - the stored status still counts them.
- **Gone:** a story that is itself withheld or gone now gets 404.

## Overrides

- **Set:** `PUT …/stories/{issue_id}/override` with `{reason, revision_sha256}`, permission `project.requirements.approve` (product owners and project admins).
  - The hash must be the story's current revision, the one the page showed; otherwise the response is 409 `STORY_CHANGED`.
  - A story whose Jira record is not stored gets 409 `STORY_NOT_STORED`.
  - The same override again changes nothing. A new one replaces the one in force, which is kept as withdrawn.
- **Effect:** the effective status is Ready while the override is in force and the story is unchanged. As soon as the story's revision changes, the override shows as lapsed and the computed status applies. A product owner can mark it ready again for the new revision.
- **Withdraw:** `DELETE …/override` withdraws it (204, also when none is in force).
- **Audit:** `readiness.override.set` (with the revision, reason and computed status) and `readiness.override.withdrawn`. A refused caller gets the usual DENIED audit.

## Roles

| Action | Permission | Roles |
|---|---|---|
| Read runs, stories and details | `project.read` | every member |
| Analyse | `project.requirements.edit` | project admin, product owner, tech lead, developer |
| Override and withdraw | `project.requirements.approve` | product owner, project admin |

## API

| Route | What |
|---|---|
| `POST …/readiness/runs` | `{sprint_id}` or `{source_id, backlog: true}`. 202 with the run. Idempotent with `Idempotency-Key`. Errors: 409 `FACTS_NOT_BUILT`, 422 `SCOPE_REQUIRED`, 404 `SPRINT_NOT_FOUND` / `SOURCE_NOT_FOUND`, 409 `PROJECT_ARCHIVED` |
| `GET …/readiness/runs` | Newest first, paged. Filters: `scope`, `sprint_id`, `source_id` |
| `GET …/readiness/runs/{run}` | Status, counts, model mode, error |
| `GET …/readiness/runs/{run}/stories` | Review, then clarification, then ready, by key. Paged, with a `status` filter. Stories withheld since the run are counted (`hidden`) |
| `GET …/readiness/stories/{issue}` | The detail: checks, findings, dependencies, staleness, the override, hidden counts, `jira_base_url` |
| `PUT` / `DELETE …/readiness/stories/{issue}/override` | Override and withdraw |

## Telemetry

- **Log line `readiness.run`** for every settled run:
  - `status`, `scope`, `model_mode` (`model`, `rules_only` or `degraded`) and `model_code`, `seconds`;
  - the counts: stories by status (`review`, `clarification`, `ready`), `in_scope`, `not_analysed`, `hidden`, `left_out`, `model_calls`, `findings_dropped`, `context_not_checked`;
  - for a failed run, its `code`.
  - It never carries story text.
- **Job lines:** `sync.job` with `source_kind: readiness`. The result is `{stories, written, status}`, `{retry, status}`, `{failed}` or `{skipped}`.
- **Audit events:**
  - on the `readiness_run` target: `readiness.run.queued`, then (by the system) `readiness.run.succeeded`, `.partial` (both with the counts and the model mode) or `.failed` (with the code);
  - on the `readiness_story` target: `readiness.override.set` and `readiness.override.withdrawn`.
- **Model calls:** `stories.readiness@1` on the gateway, as the requester, with its own budget and policy.

## Deploy and rollback

- **Migration 0057** adds the four `readiness_*` tables with forced RLS, the `readiness` job kind, and the fact and read columns above. Upgrade with `make migrate`. A full sync (Refresh now) then stores the links, and readiness can run.
- **Downgrading 0057** drops the readiness tables and the new columns.
- **Removing a Jira source** from a project removes its readiness runs, results, findings and overrides.

## Tests

- **Unit:**
  - [test_readiness_unit.py](../../apps/api/tests/test_readiness_unit.py): the rules and the graph;
  - [test_readiness_model_unit.py](../../apps/api/tests/test_readiness_model_unit.py): evidence, scrubbing, the citation check, accept, error classes, the golden runner;
  - [test_readiness_view_unit.py](../../apps/api/tests/test_readiness_view_unit.py): hiding, staleness, overrides.
- **Integration:**
  - [test_readiness_integration.py](../../apps/api/tests/test_readiness_integration.py): runs, scope, coalescing, retries, paging, purge;
  - [test_readiness_model_integration.py](../../apps/api/tests/test_readiness_model_integration.py): the model check and its degraded modes;
  - [test_readiness_detail_integration.py](../../apps/api/tests/test_readiness_detail_integration.py): detail, staleness, overrides, hiding.
- **Security:** the role matrix and tenant isolation cover every readiness route ([readiness_routes.py](../../apps/api/tests/security/readiness_routes.py)).
- **Browser:** [readiness.spec.ts](../../apps/web/e2e/readiness.spec.ts) covers analysing a sprint, the groups, a conflict and a cycle, and an override that lapses, with Axe at each state.
