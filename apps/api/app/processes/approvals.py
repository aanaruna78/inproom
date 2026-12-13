"""Fresh approvals (INPROOM-286 / story INPROOM-43, agreed 2026-12-13).

A vote approves one proposal version, as the voter saw it (its SHA-256). An approval counts only while it is
fresh:
- its proposal is the latest version of that stage entry, and still hashes to its recorded SHA-256;
- every pinned source is still at its pinned revision, and still visible to the project;
- it has not expired (the stage's `approval.expires_seconds`, or 7 days);
- the approver may still decide the stage's scope: their tenant roles at the vote, their membership now, and
  never the proposer.
Everything is computed when it is needed, from the stored rows; nothing is cached or rewritten. A stale
approval stays in the history with its reasons.

`require` is the check before anything acts on an approval: the stage's move on `approved` now, and the tool
broker (INPROOM-44) immediately before it runs a tool for that proposal.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, select

from app import audit
from app.api_errors import ApiError
from app.authz import policy
from app.authz.guard import member_roles
from app.content.visibility import visible
from app.db_schema import process_steps, process_votes, source_objects
from app.processes import proposals


def now() -> datetime:
    return datetime.now(UTC)


def proposal_problems(conn: Connection, row: dict[str, Any], p: dict[str, Any]) -> list[str]:
    """Why approvals of this version cannot count, whoever gave them."""
    problems = []
    last = proposals.latest(conn, row, p["entry"])
    if last is not None and last["id"] != p["id"]:
        problems.append(f"version {last['version']} supersedes version {p['version']}")
    if not proposals.intact(p):
        problems.append(f"version {p['version']} no longer matches its SHA-256")
    return problems + source_problems(conn, row, p)


def source_problems(conn: Connection, row: dict[str, Any], p: dict[str, Any]) -> list[str]:
    pinned = p["sources"]
    if not pinned:
        return []
    o = source_objects.c
    ids = [uuid.UUID(s["object_id"]) for s in pinned]
    current = {
        r.id: r.current_revision_id
        for r in conn.execute(
            select(o.id, o.current_revision_id).where(o.id.in_(ids), visible(conn, row["project_id"]))
        )
    }
    problems = []
    for s in pinned:
        oid = uuid.UUID(s["object_id"])
        if oid not in current:
            problems.append(f"source {oid} is no longer visible to the project")
        elif str(current[oid]) != s["revision_id"]:
            problems.append(f"source {oid} changed after revision {s['revision_id']}")
    return problems


def proposers(conn: Connection, row: dict[str, Any], p: dict[str, Any] | None) -> set[str]:
    """Who may not approve: whoever ended the stage before this approval stage entry, and whoever submitted
    the version. For the current entry that is the instance's proposer; for an earlier entry, the person
    the journal records as moving the instance there."""
    entry = p["entry"] if p else row["entry"]
    if entry == row["entry"]:
        before = row["proposer"]
    else:
        # The last move at or before that entry (a migration keeps the proposer); a system move has none.
        st = process_steps.c
        last = conn.execute(
            select(st.actor, st.system)
            .where(st.instance_id == row["id"], st.entry <= entry, st.kind == "move")
            .order_by(st.entry.desc())
            .limit(1)
        ).first()
        before = last.actor if last and not last.system else None
    return {u for u in (before, p["proposer"] if p else None) if u}


def vote_problems(
    conn: Connection, row: dict[str, Any], scope: str, p: dict[str, Any], vote: dict[str, Any]
) -> list[str]:
    """Why this one approval does not count, beyond its proposal's own problems."""
    problems = []
    who = vote["voter"]
    if vote["proposal_sha256"] != p["sha256"]:
        problems.append(f"{who} approved other content")
    if vote["expires_at"] is None or vote["expires_at"] <= now():
        problems.append(f"the approval by {who} expired")
    roles = frozenset(vote["voter_roles"])
    mine = member_roles(conn, row["tenant_id"], row["project_id"], who)
    is_proposer = who in proposers(conn, row, p)
    decided = policy.decide(roles, mine, "approval.decide", scope=scope, is_proposer=is_proposer)
    if not policy.can_see_project(roles, mine) or not decided.allowed:
        problems.append(f"{who} may no longer decide {scope} approvals")
    return problems


def has_counted_vote(
    conn: Connection, row: dict[str, Any], scope: str, p: dict[str, Any], voter: str
) -> bool:
    """A rejection, or an approval that is still fresh: the voter has decided this version. An approval
    that expired, or that the voter could no longer give, lets them approve the same version again. The
    caller holds the instance lock, so two votes by one person cannot both pass this check."""
    v = process_votes.c
    stmt = select(v.voter, v.decision, v.expires_at, v.proposal_sha256, v.voter_roles).where(
        v.proposal_id == p["id"], v.voter == voter
    )
    for vote in (dict(r) for r in conn.execute(stmt).mappings()):
        if vote["decision"] == "reject" or not vote_problems(conn, row, scope, p, vote):
            return True
    return False


def policy_stage(conn: Connection, row: dict[str, Any], p: dict[str, Any]) -> Any:
    """The proposal's stage as its own definition version defines it (INPROOM-291). Definitions are
    immutable, so a later version's quorum, scope or expiry never reinterprets earlier votes, and a
    migration never approves an earlier entry's proposal."""
    from app.processes import runtime  # late: runtime calls this module

    return runtime.definition_of(conn, row | {"process_version": p["process_version"]}).stage(p["stage"])


def assess(conn: Connection, row: dict[str, Any], stage: Any, p: dict[str, Any]) -> dict[str, Any]:
    """The approval status of one version: superseded, rejected, approved, stale or pending, with reasons."""
    v = process_votes.c
    stmt = (
        select(v.voter, v.decision, v.comment, v.at, v.expires_at, v.proposal_sha256, v.voter_roles)
        .where(v.proposal_id == p["id"])
        .order_by(v.id)
    )
    votes = [dict(r) for r in conn.execute(stmt).mappings()]
    shared = proposal_problems(conn, row, p)
    needed = stage.approval.approvers if stage is not None and stage.approval else 1
    scope = stage.approval.scope if stage is not None and stage.approval else None
    if scope is None:
        shared.append(f"stage {p['stage']} is no longer an approval stage")
    shown, fresh, lapsed = [], [], []
    for vote in votes:
        own = vote_problems(conn, row, scope, p, vote) if scope and vote["decision"] == "approve" else []
        reasons = shared + own
        if vote["decision"] == "approve":  # one person counts once, however often they approved
            target = lapsed if reasons else fresh
            if vote["voter"] not in target:
                target.append(vote["voter"])
        shown.append(
            {k: vote[k] for k in ("voter", "decision", "comment", "at", "expires_at")}
            | {"fresh": not reasons, "reasons": reasons}
        )
    lapsed = [who for who in lapsed if who not in fresh]  # approved again since: they count
    if any("supersedes" in r for r in shared):
        status = "superseded"
    elif any(vote["decision"] == "reject" for vote in votes):
        status = "rejected"
    elif shared:
        status = "stale"
    elif len(fresh) >= needed:
        status = "approved"
    elif lapsed:
        status = "stale"
    else:
        status = "pending"
    reasons = shared + [
        r for s in shown if s["decision"] == "approve" for r in s["reasons"] if r not in shared
    ]
    if status == "pending":
        reasons = [f"{len(fresh)} of {needed} approvals"]
    return {"status": status, "reasons": reasons, "approvals": fresh, "needed": needed, "votes": shown}


def require(conn: Connection, actor: Any, row: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    """The approved version and its hash, or APPROVAL_STALE with every reason (audited as denied)."""
    a = assess(conn, row, policy_stage(conn, row, p), p)
    if a["status"] != "approved":
        detail = "; ".join(a["reasons"])[:500] or a["status"]
        audit.record_denied(
            actor.principal,
            "approval.require",
            "process_instance",
            str(row["id"]),
            trace_id=actor.trace_id,
            reason=f"version {p['version']} is {a['status']}: {detail}"[:500],
            project_id=row["project_id"],
        )
        raise ApiError(
            409,
            "APPROVAL_STALE",
            "Fresh approval needed",
            f"Version {p['version']} is {a['status']}: {detail}",
            approval_status=a["status"],
            reasons=a["reasons"],
        )
    return {
        "proposal_id": p["id"],
        "version": p["version"],
        "sha256": p["sha256"],
        "approvers": a["approvals"],
    }
