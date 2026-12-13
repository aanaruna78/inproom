# Running processes (INPROOM-42)

A **process instance** is one run of a pinned process definition (see [process-definitions.md](process-definitions.md)), for example one release through STLC. Instances live in PostgreSQL. Their agent steps run as `process` jobs on the existing sync worker ([sync-worker.md](sync-worker.md)), so they survive restarts and deploys. There is no Temporal: see [ADR-004](../development/decisions.md#adr-004).

## Tables (migrations 0039, 0040)

| Table | What it holds | Application role may |
|---|---|---|
| `process_instances` | Key, version, stage, entry, status, attempt, hold, `due_at`, inputs, starter and the starter's tenant roles | insert, read, update |
| `process_steps` | The journal: every start, move, hold, resume, cancel, settle and migrate, with its actor | insert, read |
| `process_evidence` | Evidence attached to a stage entry | insert, read |
| `process_votes` | Approval votes per stage entry, each bound to a proposal version (see [process-approvals.md](process-approvals.md)) | insert, read |
| `process_effects` | The effect ledger: one row per agent action, keyed `instance:entry:attempt:task` | insert, read, update |

All five have forced row-level security by tenant. `entry` counts how many times the instance has entered a stage; every change names the `expected_entry` it was made against, and a stale one gets 409 `PROCESS_STATE_CHANGED`.

Statuses: `active`, `held`, `completed`, `failed`, `cancelled`. Only active instances move. Held ones wait for a person.

## API

Base: `/v1/projects/{project_id}/process-instances`. Every POST needs an `Idempotency-Key`.

| Route | Who |
|---|---|
| `GET` list (filters `status`, `process`; cursor) and `GET /{id}` (with steps, evidence, votes and effects) | `project.read` |
| `POST` start `{process, title, inputs}` | `process.execute` |
| `POST /{id}/evidence`, `/{id}/events`, `/{id}/votes` | `project.read`, then **the stage decides**: its roles, its approval scope's approvers, or project_admin. Agent stages belong to the worker. Votes also need `approval.decide`, name the proposal version and hash they approve, and nobody approves a stage they ended or a version they submitted (`SELF_APPROVAL_FORBIDDEN`): see [process-approvals.md](process-approvals.md) |
| `POST /{id}/hold`, `/resume`, `/cancel`, `/settle`, and `POST /migrate` | `project.settings.update` (project admins) |

- A read-only caller (for example `auditor`) acts on no stage, whatever their project roles.
- Every refusal is audited as `DENIED` (`process.execute` or `approval.decide`).
- Text and JSON that PostgreSQL cannot store (a NUL character, a non-finite number) get 422 before anything is written (INPROOM-290).
- Holds, resumes, cancels, settles and migrations are audited and written to the outbox.

## How agent steps run

Entering an agent stage queues a `process` job. A worker runs it in three phases:
1. **Under the instance row lock:** re-check the starter, then look the action up in the ledger and **record it as `started` before anything is sent**.
2. **Outside any transaction:** call the task as the starter (`models.run_as`), with the task's own timeout.
3. **Under the lock again:** check the lease is still ours, record the result, and move the instance. Both are committed together.

What a job does with an action it finds in the ledger:

| Ledger status | Action |
|---|---|
| none, or `settled` | send |
| `succeeded` or `failed` | reuse the recorded result; do not send |
| `started`, and another worker's lease on this instance is live | retry later (`PROCESS_STEP_BUSY`) |
| `started`, nobody holds it | **hold** the instance with `PROCESS_EFFECT_UNKNOWN`; the ledger row becomes `unknown` |
| `unknown` | wait for a person |

So a crash, a lost lease or a deploy never sends a paid model call twice on its own. A provider error or timeout is a known `failed`. It follows the stage's retries (`agent.retry`), and then its `failed` transition.

The ledger keeps metadata only (call id, status, citation count, error code), never the answer (INPROOM-37 retention).

### Settling an unknown result

The instance is `held` with `hold.code = PROCESS_EFFECT_UNKNOWN`. Check what happened (the model call log by trace id, the provider's console), then:

```
POST /v1/projects/{p}/process-instances/{id}/settle
{"decision": "send_again" | "fail", "reason": "…"}
```

- `send_again`: the worker sends it once more. You accept that it may then have run twice.
- `fail`: the stage ends with `failed`, so the definition's retries or its failed transition apply.

A tool write whose result is unknown is held the same way; settling it moves no stage (see [tool-broker.md](tool-broker.md#settling-an-unknown-write)).

### A known result that cannot move the stage

If the engine refuses to move the stage after its action finished, the result stays recorded and is not sent again. The instance is held with `PROCESS_STAGE_BLOCKED`, and the hold message gives the engine's reason. Since INPROOM-284, publication refuses the one known cause, evidence on an agent stage, but versions published before it can still have it. Migrate the instance to a version that does not need it, or cancel it. `resume` reuses the same result and is held again.

Anything else held: `resume` with a reason, or `cancel`.

### The starter

Agent steps run as the person who started the instance:
- their **tenant roles are a snapshot taken at the start** (`starter_roles`);
- their **project membership is checked now**, at every step.

If they have left the project or lost `process.execute`, the instance is held with `PROCESS_ACTOR_REVOKED`. A project admin can then cancel it, or start a new instance.

### Timers

A stage with `timeout_seconds` sets `due_at`. Each `schedule_tick` queues a job for every due active instance (`enqueue_due_process_timers`; result key `timers`). The timer moves the stage with `timeout` only if nobody moved it first. A person and a timer racing on one entry move it once.

## Migrating running instances

Changing a project's pin never moves running instances. A project admin moves them explicitly:

```
POST /v1/projects/{p}/process-instances/migrate
{"process": "acme-delivery", "instance_ids": [...]}   # or "all": true
```

Each instance moves one version at a time along each version's `migrates_from` mapping. Results per instance:
- `migrated`;
- `unchanged`, when it is already on the pinned version;
- `refused`, when an agent action is in flight (migrate after it finishes), when an action's result is unknown (settle it first), or when no stage mapping exists;
- `not_found`.

Every migration is journalled as a `migrate` step.

An instance whose agent action is in flight is refused, because moving it would run the paid action again under the new entry (INPROOM-283). Retry the migration once the step has finished.

## Data

- Instance `inputs` are stored as process data for the life of the instance, and are passed to agent tasks. Do not put secrets in them.
- Journal, evidence and votes are append-only for the application role.

## Deploy and roll back

- **Deploy:** `make migrate` (0039, 0040). No data is rewritten.
- **Downgrade** of 0040, then 0039, drops all instances and their history. Export what you need first: `GET …/process-instances/{id}`.
- Workers from before this release have no `process` handler. Deploy the API and the workers together.

## Known limits

- Agent stages can only run existing model tasks (`knowledge.answer@1`). No action is marked repeatable, so every unknown result needs a person.
- Approvals bind to proposal versions and count only while fresh (INPROOM-43): see [process-approvals.md](process-approvals.md).
- Tool calls run only through the broker, only on a stage that lists them (INPROOM-44): see [tool-broker.md](tool-broker.md).
- Every tool write leaves a hash-chained evidence chain, kept for the tenant's retention period (INPROOM-45): see [audit-evidence.md](audit-evidence.md).
- Throughput is that of the sync worker. Revisit a workflow engine at scale (ADR-004).
