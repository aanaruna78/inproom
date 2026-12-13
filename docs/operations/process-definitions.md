# Process definitions (INPROOM-41)

SDLC, STLC and every other process are **versioned definitions**, not code (ADR-001). This page covers how to write, check, publish and pin them. Running them is in [process-instances.md](process-instances.md) (INPROOM-42), approving their proposals in [process-approvals.md](process-approvals.md) (INPROOM-43), and their tools in [tool-broker.md](tool-broker.md) (INPROOM-44): a stage calls only the tools it lists.

## Where definitions come from

| Source | Where | Who changes it |
|---|---|---|
| Built-in `sdlc@1`, `stlc@1` | `apps/api/processes/<key>@<version>.yaml` | Developers, by a new file and a release. Read-only by API |
| Tenant processes | Table `process_definitions` (migration 0038) | Tenant admins, by API (`tenant.process.manage`) |

- A published version **never changes**. The application role can only insert and read rows; it cannot update or delete them. To change a process, publish its next version.
- Tenant keys may not reuse a built-in key. To adapt SDLC, copy `sdlc@1.yaml` under your own key, for example `acme-sdlc`.
- Keys belong to one tenant. Another tenant never sees, reads or pins them.

## Writing a definition

The schema is `inproom.process/v1`. Its JSON Schema is `packages/contracts/process-definition.schema.json`, also served at `GET /v1/process-definitions/schema`. A minimal example:

```yaml
schema: inproom.process/v1
key: acme-delivery          # lower case, digits, hyphens; 2-40 characters
version: 1                  # the next version of the key
name: Acme delivery
start: work
end: [finished]
stages:
  - id: work
    name: Do the work
    kind: human             # human | agent | approval
    roles: [developer]      # project roles that may act; project_admin always may
    evidence: [document]    # needed to complete the stage
    tools: [git.read]       # from the tool catalogue
  - id: check
    name: Approve the work
    kind: approval
    approval: {scope: plan, approvers: 2}   # expires_seconds: 60 s to 90 days; default 7 days
    timeout_seconds: 604800
  - id: finished
    name: Finished
    kind: human
    roles: [developer]
transitions:
  - {from: work, to: check, outcome: done}
  - {from: check, to: finished, outcome: approved}
  - {from: check, to: work, outcome: rejected}
  - {from: check, to: work, outcome: timeout}
```

- **Outcomes per kind:**
  - `human`: done, rejected, timeout;
  - `agent`: done, failed, timeout;
  - `approval`: approved, rejected, timeout.

  `timeout` needs `timeout_seconds` on the stage.
- **Agent stages** name a registered task with its version (`agent: {task: knowledge.answer@1, retry: {max_attempts: 2, backoff_seconds: 60}}`). A failure is retried while attempts remain. They cannot require `evidence`: nobody works on an agent stage, so nothing could add it (INPROOM-284).
- **Names that must exist:**
  - roles: the project roles;
  - approval scopes: `requirement`, `plan`, `impact`, `test`, `release`;
  - agent tasks: the task registry;
  - evidence kinds and tools: `app/processes/catalog.py`.
- The transition field is `outcome`, not `on`: YAML 1.1 reads the key `on` as the boolean true.
- **Limits:** 256 KB; one YAML document; no anchors, aliases or tags; 20 levels of nesting; 100 stages; 500 transitions.

## Checks

`POST /v1/process-definitions/validate` with `{"source": "...", "format": "yaml"}` returns `valid` and every problem with its path, for example `stages[3].approval.scope: unknown approval scope budget`. It stores nothing, and any member of the tenant may call it. The same checks run on publish, and on the built-ins when they are first used. The unit tests check them too, so the daily run always does. They cover:

- the structure: unknown fields, types, patterns;
- unique stage ids, and start and end stages that exist;
- the kind and the outcome of every transition, and one transition per stage and outcome;
- reachability: every stage can be reached from `start`, every stage can reach an end, there are no dead ends, and nothing leaves an end stage;
- that the names listed above exist.

## Publishing

```
POST /v1/process-definitions
Idempotency-Key: <unique>
{"source": "<yaml>", "format": "yaml"}
```

| Result | Meaning |
|---|---|
| 201 | Stored as the next version. Audited as `process.published` |
| 200 | The same content was already published as that version: a replay. YAML and JSON with the same content are the same |
| 409 `PROCESS_VERSION_CONFLICT` | The version exists with other content, or is not the next one |
| 409 `PROCESS_KEY_RESERVED` | A built-in key |
| 422 `PROCESS_DEFINITION_INVALID` | `errors[]` with `path` and `message`. Nothing stored |

## Pins and migration

- Project settings have `processes`: the pinned version of each process, by default `{"sdlc": 1, "stlc": 1}`. `process_package` names the **main** process. It must be pinned, and always carries its pinned version.
- A project can be created with a tenant process: `process_package: acme-delivery@1`.
- **Changing a pin** (`PUT /v1/projects/{id}/settings`, `project.settings.update`, audited as a settings version):
  - a newly added key may pin any existing version;
  - a pin moves only **forward**, and each step needs the next version's `migrates_from`:
    ```yaml
    migrates_from:
      from_version: 1
      stages: {work: draft}   # old stage -> new stage; a stage whose id exists in both may be left out
    ```
  - without a valid mapping, or backwards: 422 `PROCESS_MIGRATION_MISSING`, naming the step;
  - an unknown definition, or an unpinned main process: 422 `SETTINGS_INVALID`;
  - a client that does not send `processes` or `process_package` keeps them.
- Work already running stays on its version until a project admin migrates it along the same mapping (`POST …/process-instances/migrate`, see [process-instances.md](process-instances.md)).
- `GET /v1/projects/{id}/processes` (`project.read`) lists the pinned definitions and marks the main one.

## The engine

`app.processes.engine.advance(definition, state, event)` is the only way a process moves. Its rules are the same for every definition, and it never branches on a process key:
- only an active instance of that definition moves;
- the outcome must suit the stage's kind, and the actor must hold one of the stage's roles, an approver role of its scope, or project_admin;
- `done` and `approved` need the stage's evidence, and `approved` needs enough approvals;
- a failing agent stage is retried while attempts remain;
- a timeout or failure with no transition fails the instance; any other missing transition is refused;
- reaching an end stage completes the instance.

## Deploy and roll back

- **Deploy:** `make migrate` (0038). Existing projects read `processes` as the built-in default; nothing is rewritten.
- **Do not roll back to a release before INPROOM-41 once settings have been saved.** Every settings version this release writes, including that of a new project, carries `processes`, and the previous release refuses unknown settings fields, so it could not read those projects' settings. Earlier settings additions such as `model_budget` (INPROOM-256) behave the same way.
- Downgrading 0038 drops tenant process versions. Export them first: `GET …/versions/{v}` returns the source.

## Known limits

- Tool names are checked, not enforced (INPROOM-44).
- Agent stages can only name existing tasks, so the built-ins are mostly human and approval stages.
- A published version cannot be withdrawn, only superseded.
