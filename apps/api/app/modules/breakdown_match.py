"""A person's match decision on a breakdown node (INPROOM-315 / story INPROOM-47), MIGRATION projects only.

Matching (`match` runs, and the match step of every generation run in a MIGRATION project) only proposes. A
node that resembles an existing Jira issue (`reuse`, `update` or `conflict`) cannot be written as a new issue
until a contributor decides:

- `reuse`: the node is that issue (origin `imported`); publishing creates only its approved new children.
- `update`: the node is that issue and its scope changes; the differences matching found are recorded.
- `create_anyway`: a new issue after all, with the reason.

Reuse and update pin the issue's `updated` from the inventory; the write plan is blocked with REMOTE_CHANGED
when Jira changes it afterwards, and the person matches again. Every decision is a node revision
(`match_decision`) and audited as `breakdown.match.decided`.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, update

from app.api_errors import conflict, unprocessable
from app.auth import CurrentPrincipal
from app.authz import authorize
from app.breakdown import match as mt
from app.breakdown.seen import Seen
from app.db import tenant_session
from app.db_schema import breakdown_nodes
from app.modules.breakdown import (
    BASE,
    EDIT,
    PROBLEM,
    Node,
    _record,
    _stale,
    _writable,
    ensure_editable,
    load_node,
    load_tree,
    node_body,
    target_of,
    write_revision,
)
from app.modules.settings import parse_if_match

router = APIRouter(tags=["breakdown"])


class MatchDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["reuse", "update", "create_anyway"]
    jira_key: Annotated[str, Field(min_length=1, max_length=100)] | None = None  # reuse / update
    reason: Annotated[str, Field(max_length=2000)] | None = None  # create_anyway


@router.post(
    BASE + "/nodes/{node_id}/match",
    response_model=Node,
    summary="Decide a node's match with existing Jira issues: reuse, update or create anyway (MIGRATION). "
    "Contributors",
    responses={403: PROBLEM, 404: PROBLEM, 409: PROBLEM, 412: PROBLEM, 422: PROBLEM, 428: PROBLEM},
)
def decide_match(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    node_id: uuid.UUID,
    payload: Annotated[MatchDecision, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
):
    expected = parse_if_match(if_match, "node")
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        _writable(access.project)
        ensure_editable(conn, project_id)
        project = access.project
        if project["mode"] != "MIGRATION":
            raise conflict(
                "NOT_A_MIGRATION_PROJECT", "Only MIGRATION projects match against existing Jira issues"
            )
        row = load_node(conn, project_id, node_id, lock=True)
        tree = load_tree(conn, project_id)
        target = target_of(conn, project, tree["jira_source_id"] if tree else None)
        seen = Seen(conn, project)
        _stale(row, expected, target, seen)
        if row["kind"] == "subtask":
            raise unprocessable("CANNOT_MATCH", "Subtasks follow their Story; decide on the Story")
        before: dict[str, Any] = row["match"] or {}
        # reuse makes the node `imported`; any later decision gives it back the origin it had before
        prior = (before.get("origin_before") if row["origin"] == "imported" else row["origin"]) or "ai"
        origin = "imported" if payload.decision == "reuse" else prior
        decided: dict[str, Any] = {
            "decision": payload.decision,
            "origin_before": prior,
            "decided_by": principal.user_id,
            "decided_at": datetime.now(UTC).isoformat(),
        }
        if payload.decision == "create_anyway":
            reason = (payload.reason or "").strip()
            if not reason:
                raise unprocessable("REASON_REQUIRED", "Say why a new issue is needed after all")
            jira_key = None
            decided |= {"reason": reason, "issue_updated_at": None}
        else:
            if not payload.jira_key:
                raise unprocessable("JIRA_KEY_REQUIRED", f"{payload.decision} needs the Jira issue's key")
            issue = next(
                (r for r in mt.allowed_rows(conn, project, row["kind"]) if r["key"] == payload.jira_key), None
            )
            if issue is None:
                raise unprocessable(
                    "UNKNOWN_JIRA_ISSUE",
                    f"{payload.jira_key} is not a present {row['kind']}-compatible issue of the migrated "
                    "Jira project that you may see",
                )
            jira_key = issue["key"]
            decided |= {
                "issue_updated_at": issue["updated_at"],
                "issue": mt.candidate_body(0, issue),
                "changes": before.get("differences", [])
                if payload.decision == "update" and before.get("jira_key") == issue["key"]
                else [],
            }
        match = {
            "classification": before.get("classification", "unmatched"),
            "jira_key": before.get("jira_key"),
            "candidates": before.get("candidates", []),
            "reasons": before.get("reasons", []),
            "differences": before.get("differences", []),
            "model": before.get("model"),
            "matched_at": before.get("matched_at"),
            "issue": before.get("issue"),
        } | decided
        conn.execute(
            update(breakdown_nodes)
            .where(breakdown_nodes.c.id == node_id)
            .values(
                match=match,
                jira_key=jira_key,
                origin=origin,
                revision=row["revision"] + 1,
                version=row["version"] + 1,
                updated_by=principal.user_id,
                updated_at=func.now(),
            )
        )
        row = load_node(conn, project_id, node_id)
        write_revision(conn, principal, row, "match_decision")
        _record(
            conn,
            principal,
            request,
            "breakdown.match.decided",
            project_id,
            "breakdown_node",
            node_id,
            {
                "decision": payload.decision,
                "jira_key": jira_key,
                "classification": match["classification"],
                "revision": row["revision"],
            },
        )
        body = node_body(row, target, seen)
    response.headers["ETag"] = f'"{body["version"]}"'
    return body
