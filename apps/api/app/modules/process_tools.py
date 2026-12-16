"""Process tools API (INPROOM-292 / story INPROOM-44): call a tool for a process instance's current stage, and
list the stage's tools. Every check is the broker's (app/tools/broker.py), immediately before the call.
"""

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Header, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection

from app.api_errors import ApiError
from app.auth import CurrentPrincipal
from app.authz import authorize
from app.connectors.registry import Transports
from app.db import tenant_session
from app.idempotency import request_fingerprint, run_idempotent
from app.modules.process_instances import ONE, PROBLEM, _actor, _key
from app.processes import runtime
from app.tools import broker, registry

router = APIRouter(tags=["process-tools"])
TOOL = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_.]{1,59}$")]


class ProposalRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entry: int = Field(ge=1, description="The approval stage entry of the proposal")
    version: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$", description="Its SHA-256, as approved")
    part: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9_.:-]+$",
        description="One item of the proposal to apply, by its `ref` (INPROOM-330): its own write, ledger "
        "row and receipt. A parent named by `ref` is resolved to the key its own write returned",
    )


class ToolCallIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_entry: int = Field(ge=1, description="The stage entry you act on")
    input: dict[str, Any] = Field(default_factory=dict, description="A read tool's input (see GET …/tools)")
    proposal: ProposalRef | None = Field(
        default=None,
        description="A write tool's approved proposal: the write applies exactly it (INPROOM-293)",
    )


class ToolCallOut(BaseModel):
    tool: str
    kind: Literal["read", "write"]
    scope: str
    stage: str
    entry: int
    result: Any
    proposal: dict[str, int] | None = Field(default=None, description="Writes: the proposal applied")
    ledger: Literal["sent", "reused"] | None = Field(
        default=None, description="Writes: sent now, or the earlier result of the same write reused"
    )
    part: str | None = Field(default=None, description="Writes: the proposal item applied (INPROOM-330)")


class StageTool(BaseModel):
    tool: str
    kind: Literal["read", "write"]
    scope: str
    permission: str
    available: bool
    description: str
    input_schema: dict[str, Any]


class StageTools(BaseModel):
    stage: str
    entry: int
    items: list[StageTool]


@router.post(
    ONE + "/tools/{tool}",
    response_model=ToolCallOut,
    summary=(
        "Run a tool for the current stage entry: it must be on the stage's tools, you must act on the stage, "
        "and its input must stay inside the project's sources. Checked immediately before the call. "
        "Requires Idempotency-Key"
    ),
    responses={s: PROBLEM for s in (400, 403, 404, 409, 422, 429, 502, 503, 504)},
)
def call_tool(
    request: Request,
    principal: CurrentPrincipal,
    transports: Transports,
    project_id: uuid.UUID,
    instance_id: uuid.UUID,
    tool: TOOL,
    payload: Annotated[ToolCallIn, Body()],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    fingerprint = request_fingerprint(
        "POST", request.url.path, [principal.user_id, payload.model_dump(mode="json")]
    )

    t = registry.get(tool)
    if t is not None and t.kind == "write":
        ref = payload.proposal.model_dump(exclude={"part"}) if payload.proposal else None
        part = payload.proposal.part if payload.proposal else None

        def handle_write(conn: Connection) -> tuple[int, dict[str, Any]]:
            # A reserved built-in's writes are its feature's (INPROOM-331: publishing runs them item by item).
            from app.modules.process_instances import reserved_refused

            authorize(conn, principal, request, "project.read", project_id)
            reserved_refused(runtime.load(conn, project_id, instance_id))
            # The write commits its own steps (recorded before sending, result after); this transaction only
            # stores the replayable response.
            out = broker.write(
                request,
                principal,
                project_id,
                instance_id,
                tool,
                ref,
                payload.input,
                payload.expected_entry,
                transports,
                part=part,
            )
            return 200, ToolCallOut(**out).model_dump(mode="json")

        return run_idempotent(principal.tenant_id, _key(idempotency_key), fingerprint, handle_write)

    def handle(conn: Connection) -> tuple[int, dict[str, Any]]:
        if payload.proposal is not None:
            raise ApiError(
                422, "TOOL_INPUT_INVALID", "Invalid tool call", f"{tool} is a read: send no proposal"
            )
        access = authorize(conn, principal, request, "project.read", project_id)
        row = runtime.load(conn, project_id, instance_id)
        actor = _actor(principal, request, access.member_roles)
        out = broker.run(conn, request, actor, row, tool, payload.input, payload.expected_entry, transports)
        return 200, ToolCallOut(**out).model_dump(mode="json")

    return run_idempotent(principal.tenant_id, _key(idempotency_key), fingerprint, handle)


@router.get(
    ONE + "/tools",
    response_model=StageTools,
    summary="The current stage's tools: read or write, scope, the permission each needs, its input schema",
    responses={404: PROBLEM},
)
def list_tools(
    request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, instance_id: uuid.UUID
) -> StageTools:
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        row = runtime.load(conn, project_id, instance_id)
        s = runtime.definition_of(conn, row).stage(row["stage"])
    items = []
    for name in s.tools if s is not None else []:
        t = registry.get(name)
        if t is None:
            continue
        items.append(
            StageTool(
                tool=t.name,
                kind=t.kind,
                scope=t.scope,
                permission=t.permission,
                available=t.available,
                description=t.description,
                input_schema=t.input.model_json_schema(),
            )
        )
    return StageTools(stage=row["stage"], entry=row["entry"], items=items)
