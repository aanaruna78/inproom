"""One engine path for every process (INPROOM-273 / story INPROOM-41).

`advance(definition, state, event)` gives the next state of a process instance, or refuses with a reason;
`migrate(state, old, new)` moves a state along a version's stage mapping. Both are pure and know no process
by name: SDLC, STLC and tenant processes all run through them. Durable instances, timers and holds that call
them come with INPROOM-42.
"""

from dataclasses import dataclass, replace
from typing import Literal

from app.authz.policy import APPROVER_SCOPES, PROJECT_ADMIN
from app.processes.schema import OUTCOMES, Definition

Status = Literal["active", "completed", "failed"]


class Refused(Exception):  # noqa: N818 - a refusal is an answer, not a fault
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code, self.detail = code, detail


@dataclass(frozen=True)
class State:
    process: str  # key@version
    stage: str
    status: Status = "active"
    attempt: int = 1  # of the current agent stage


@dataclass(frozen=True)
class Event:
    outcome: str
    roles: frozenset[str] = frozenset()  # the actor's project roles; empty for the system (agents, timers)
    evidence: frozenset[str] = frozenset()  # evidence kinds attached
    approvals: int = 0  # distinct approvals collected for an approval stage
    system: bool = False  # raised by the runtime: an agent's result or a timer


def start(d: Definition) -> State:
    return State(process=d.ref, stage=d.start)


def _may_act(d: Definition, stage_id: str, event: Event) -> bool:
    s = d.stage(stage_id)
    assert s is not None
    if event.system:
        return s.kind == "agent" or event.outcome == "timeout"
    if PROJECT_ADMIN in event.roles:
        return True
    if s.kind == "approval" and s.approval:
        return bool(event.roles & (APPROVER_SCOPES.get(s.approval.scope, frozenset()) | set(s.roles)))
    return s.kind == "human" and bool(event.roles & set(s.roles))


def advance(d: Definition, state: State, event: Event) -> State:
    """The state after `event`, or Refused. Rules, the same for every definition:
    - only an active instance of this definition moves;
    - the outcome must be one the stage's kind can end with, and the actor must be allowed to raise it;
    - leaving with done or approved needs the stage's evidence, and approved needs enough approvals;
    - an agent stage that fails is retried while attempts remain;
    - with no transition for a timeout or a failure, the instance fails; for anything else it is refused;
    - reaching an end stage completes the instance."""
    if state.process != d.ref:
        raise Refused("PROCESS_VERSION_MISMATCH", f"the instance follows {state.process}, not {d.ref}")
    if state.status != "active":
        raise Refused("PROCESS_NOT_ACTIVE", f"the instance is {state.status}")
    s = d.stage(state.stage)
    if s is None:
        raise Refused("PROCESS_STAGE_UNKNOWN", f"{d.ref} has no stage {state.stage}")
    if event.outcome not in OUTCOMES[s.kind]:
        allowed = ", ".join(sorted(OUTCOMES[s.kind]))
        raise Refused("PROCESS_OUTCOME_INVALID", f"{s.id} is a {s.kind} stage: it ends with {allowed}")
    if event.outcome == "timeout" and s.timeout_seconds is None:
        raise Refused("PROCESS_OUTCOME_INVALID", f"{s.id} has no timeout")
    if not _may_act(d, s.id, event):
        raise Refused("PROCESS_ACTOR_NOT_ALLOWED", f"this actor may not end {s.id} with {event.outcome}")
    if event.outcome in ("done", "approved"):
        if missing := sorted(set(s.evidence) - event.evidence):
            raise Refused("PROCESS_EVIDENCE_MISSING", f"{s.id} needs evidence: {', '.join(missing)}")
        if s.approval and event.approvals < s.approval.approvers:
            raise Refused("PROCESS_APPROVALS_MISSING", f"{s.id} needs {s.approval.approvers} approvals")
    if event.outcome == "failed" and s.agent and state.attempt < s.agent.retry.max_attempts:
        return replace(state, attempt=state.attempt + 1)
    target = d.next(s.id, event.outcome)
    if target is None:
        if event.outcome in ("timeout", "failed"):
            return replace(state, status="failed")
        raise Refused("PROCESS_TRANSITION_MISSING", f"{s.id} has no transition on {event.outcome}")
    return replace(state, stage=target, attempt=1, status="completed" if target in d.end else "active")


def migrate(state: State, old: Definition, new: Definition) -> State:
    """The same instance on `new`, along new.migrates_from (validated at publish). Refused when the mapping
    does not come from `old` or leaves the current stage without a place."""
    if state.process != old.ref:
        raise Refused("PROCESS_VERSION_MISMATCH", f"the instance follows {state.process}, not {old.ref}")
    m = new.migrates_from
    if m is None or new.key != old.key or m.from_version != old.version:
        raise Refused("PROCESS_MIGRATION_MISSING", f"{new.ref} declares no mapping from {old.ref}")
    target = m.stages.get(state.stage, state.stage)
    if new.stage(target) is None:
        raise Refused("PROCESS_MIGRATION_MISSING", f"{new.ref} has no place for stage {state.stage}")
    status = state.status if state.status != "active" else ("completed" if target in new.end else "active")
    return State(process=new.ref, stage=target, status=status, attempt=1)
