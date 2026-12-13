"""Process definitions as data (INPROOM-273 / story INPROOM-41, ADR-001).

A definition (`inproom.process/v1`) describes a process such as SDLC or STLC: stages, who acts on each, the
evidence needed to leave it, agent contracts, approvals, timeouts, tool allowlists, and transitions on
outcomes. Nothing in the engine knows a process by name: SDLC and STLC are two definitions among others.

This module is the structure. Its JSON Schema is published as
packages/contracts/process-definition.schema.json (scripts/export_openapi.py writes and checks it).
Meaning (reachability, known names) is in `validate`.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA = "inproom.process/v1"
STAGE_ID = r"^[a-z][a-z0-9_]{0,39}$"
KEY = r"^[a-z][a-z0-9-]{1,39}$"
DEFAULT_APPROVAL_EXPIRY_S = 7 * 86400  # agreed 2026-12-13 (INPROOM-43)
MAX_STAGES, MAX_TRANSITIONS = 100, 500

StageKind = Literal["human", "agent", "approval"]
Outcome = Literal["done", "approved", "rejected", "timeout", "failed"]
# What each kind of stage can end with. `timeout` needs `timeout_seconds` on the stage.
OUTCOMES: dict[str, frozenset[str]] = {
    "human": frozenset({"done", "rejected", "timeout"}),
    "agent": frozenset({"done", "failed", "timeout"}),
    "approval": frozenset({"approved", "rejected", "timeout"}),
}
StageId = Annotated[str, Field(pattern=STAGE_ID)]
Name = Annotated[str, Field(min_length=1, max_length=120)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class Retry(_Strict):
    max_attempts: int = Field(default=1, ge=1, le=10, description="Attempts in all, the first included")
    backoff_seconds: int = Field(default=30, ge=0, le=3600, description="Wait before each further attempt")


class AgentContract(_Strict):
    task: str = Field(
        max_length=80, description="A registered agent task with its version, e.g. knowledge.answer@1"
    )
    retry: Retry = Retry()


class Approval(_Strict):
    scope: str = Field(
        max_length=40, description="An approval scope: requirement, plan, impact, test, release"
    )
    approvers: int = Field(default=1, ge=1, le=5, description="Distinct approvals needed")
    expires_seconds: int | None = Field(
        default=None,
        ge=60,
        le=90 * 86400,
        description="How long an approval counts (INPROOM-43). Default 7 days",
    )

    @property
    def expiry(self) -> int:
        return self.expires_seconds or DEFAULT_APPROVAL_EXPIRY_S


class Stage(_Strict):
    id: StageId
    name: Name
    kind: StageKind
    roles: list[Annotated[str, Field(max_length=40)]] = Field(
        default=[],
        max_length=10,
        description="Project roles that may act on the stage (project_admin always may)",
    )
    evidence: list[Annotated[str, Field(max_length=40)]] = Field(
        default=[], max_length=10, description="Evidence kinds required to complete or approve the stage"
    )
    agent: AgentContract | None = Field(default=None, description="Required for agent stages, only for them")
    approval: Approval | None = Field(default=None, description="Required for approval stages, only for them")
    timeout_seconds: int | None = Field(default=None, ge=60, le=90 * 86400)
    tools: list[Annotated[str, Field(max_length=60)]] = Field(
        default=[],
        max_length=20,
        description="Tools the stage may use, from the catalogue (enforced by INPROOM-44)",
    )


class Transition(_Strict):
    from_: StageId = Field(alias="from")
    to: StageId
    outcome: Outcome  # not `on`: YAML 1.1 reads that key as the boolean true


class Migration(_Strict):
    from_version: int = Field(ge=1, description="The version this one replaces")
    stages: dict[StageId, StageId] = Field(
        default={}, description="Old stage -> new stage. A stage whose id exists in both may be left out"
    )


class Definition(_Strict):
    schema_: Literal["inproom.process/v1"] = Field(alias="schema")
    key: str = Field(pattern=KEY)
    version: int = Field(ge=1, le=100_000)
    name: Name
    description: str = Field(default="", max_length=2000)
    start: StageId
    end: list[StageId] = Field(min_length=1, max_length=10)
    stages: list[Stage] = Field(min_length=1, max_length=MAX_STAGES)
    transitions: list[Transition] = Field(default=[], max_length=MAX_TRANSITIONS)
    migrates_from: Migration | None = None

    @property
    def ref(self) -> str:
        return f"{self.key}@{self.version}"

    def stage(self, stage_id: str) -> Stage | None:
        return next((s for s in self.stages if s.id == stage_id), None)

    def next(self, stage_id: str, outcome: str) -> str | None:
        return next((t.to for t in self.transitions if t.from_ == stage_id and t.outcome == outcome), None)


def json_schema() -> dict:
    schema = Definition.model_json_schema(by_alias=True)
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["$id"] = "https://inproom.dev/schemas/process-definition/v1"
    schema["title"] = "INPROOM process definition (inproom.process/v1)"
    return schema
