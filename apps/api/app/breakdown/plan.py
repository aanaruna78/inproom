"""The write-plan preview (INPROOM-313 / story INPROOM-47). Pure over loaded rows: reads and writes nothing.

It says, node by node, what publishing (INPROOM-49) would do: `create` a new issue, `update` or `reuse` an
existing one (MIGRATION decisions, INPROOM-315), with the issue type and the parent's ref, and why it cannot
go ahead yet. Publishing itself never happens here.
"""

import hashlib
from typing import Any

from app.breakdown.validate import issue_type_for

ACTIONS = ("create", "update", "reuse")
NODE_ONLY = {"NO_JIRA_SCHEMA"}  # reported once for the tree, not per node


def make_ref(parent_ref: str | None, kind: str, basis: str) -> str:
    """A node's deterministic draft id: the same parent, kind and basis (the source requirement numbers of a
    generated node, or the node id of a manual one) give the same ref, so a regenerated node keeps its
    mapping to the Jira issue INPROOM-49 creates for it."""
    digest = hashlib.sha256(f"{parent_ref or ''}|{kind}|{basis}".encode()).hexdigest()[:16]
    return f"{kind[0].upper()}-{digest}"


def tree_blockers(target: dict[str, Any] | None, pinned_version: int | None) -> list[dict[str, Any]]:
    if target is None:
        return [{"code": "NO_TARGET", "detail": "Choose the Jira project this tree would be published to"}]
    out = []
    if not target.get("schema"):
        out.append({"code": "SCHEMA_UNAVAILABLE", "detail": "The Jira project's schema was never discovered"})
    if target["status"] != "ACTIVE":
        out.append(
            {
                "code": "SOURCE_PAUSED",
                "detail": f"The Jira source is paused ({target.get('pause_cause') or 'paused'}); "
                "resume it first",
            }
        )
    if target.get("write_mode") == "read_only":
        out.append({"code": "PROJECT_READ_ONLY", "detail": "The project's settings make Jira read-only"})
    if not (target.get("capabilities") or {}).get("permissions", {}).get("CREATE_ISSUES"):
        out.append(
            {
                "code": "NO_WRITE_PERMISSION",
                "detail": "The Jira credential cannot create issues in this project",
            }
        )
    if target.get("schema") and pinned_version != target.get("schema_version"):
        out.append(
            {
                "code": "SCHEMA_CHANGED",
                "detail": f"The Jira schema changed (version {pinned_version} to "
                f"{target.get('schema_version')}) since the tree was last checked; review the nodes and "
                "confirm the target again",
            }
        )
    return out


def node_action(node: dict[str, Any]) -> str:
    decision = (node.get("match") or {}).get("decision")
    if node.get("jira_key") and decision in ("reuse", "update"):
        return decision
    if node.get("published"):  # INPROOM-334: already in Jira from an earlier approval
        return node["published"]["action"]
    return "create"


def issue_key(node: dict[str, Any]) -> str | None:
    """The existing Jira issue a node reuses or updates: the matched one, or the one it was published as."""
    if node_action(node) == "create":
        return None
    return node["published"]["key"] if node.get("published") and not matched(node) else node.get("jira_key")


def matched(node: dict[str, Any]) -> bool:
    return bool(node.get("jira_key")) and (node.get("match") or {}).get("decision") in ("reuse", "update")


def build(
    nodes: list[dict[str, Any]],
    target: dict[str, Any] | None,
    pinned_version: int | None,
    extra: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """`nodes` are in tree order, each with its `validation` already computed (and, in a MIGRATION project,
    its `match_blockers`); `extra` are tree-wide blockers from matching (INPROOM-315)."""
    by_id = {n["id"]: n for n in nodes}
    blockers = tree_blockers(target, pinned_version)
    blockers += [b for b in extra or [] if all(b["code"] != x["code"] for x in blockers)]
    if not nodes:
        blockers.append({"code": "EMPTY_TREE", "detail": "The tree has no Epics, Stories or Subtasks yet"})
    items, counts = [], dict.fromkeys(ACTIONS, 0)
    for n in nodes:
        action = node_action(n)
        counts[action] += 1
        parent = by_id.get(n.get("parent_id"))
        itype = issue_type_for(n["kind"], target) if target and target.get("schema") else None
        mine = [v for v in n.get("validation") or [] if v["code"] not in NODE_ONLY]
        mine += n.get("match_blockers") or []  # INPROOM-315
        mine += n.get("hidden_blockers") or []  # INPROOM-317
        items.append(
            {
                "node_id": n["id"],
                "ref": n["ref"],
                "kind": n["kind"],
                "title": n["title"],
                "action": action,
                "issue_type": itype["name"] if itype else None,
                "parent_ref": parent["ref"] if parent else None,
                "parent_jira_key": (issue_key(parent) or parent.get("jira_key")) if parent else None,
                "jira_key": issue_key(n) or n.get("jira_key"),
                "blockers": mine,
            }
        )
    ready = not blockers and all(not i["blockers"] for i in items)
    return {
        "ready": ready,
        "blockers": blockers,
        "counts": counts,
        "items": items,
        "schema_version": target.get("schema_version") if target else None,
        "jira_writes": 0,  # a preview: nothing is ever written to Jira here
    }
