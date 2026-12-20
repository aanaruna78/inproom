"""What earlier publishing put in Jira, node by node (INPROOM-334 / story INPROOM-49).

A later review of a partly or fully published tree must not create a published node again: it reuses the
issue when the node is as it was published, or updates it with only the fields that changed. A changed
field's current value is what was published, so a human edit made in Jira since then is a conflict
(INPROOM-330) and is never overwritten.

`load` reads the publish history and what people decided about Jira's changes (INPROOM-340): for each node,
every done create and update and every decision, oldest first, each applied to the state the ones before it
left (INPROOM-338: an update holds only the fields it changed, so the newest one alone does not say what Jira
holds). `exclude` leaves out one proposal's own runs, so the approval being used
is rebuilt exactly as it was submitted: what its own run publishes never makes it stale midway.
"""

from typing import Any

from sqlalchemy import Connection, and_, not_, select

from app.db_schema import (
    breakdown_link_decisions,
    breakdown_nodes,
    breakdown_publish_items,
    breakdown_publish_runs,
    process_proposals,
)

# create body fields that are the publisher's own, not the node's content
NOT_CONTENT = frozenset({"project", "issuetype", "parent"})


def apply(before: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """The published field values after one more approved create or update. A create starts afresh; an update
    changes only its own fields, and a null one cleared its field."""
    fields = item.get("fields") or {}
    if item["action"] == "create":
        return {k: v for k, v in fields.items() if k not in NOT_CONTENT}
    # the item's title is the summary either way: changed by this update, or already so
    after = before | {"summary": item["title"]} | {k: (c or {}).get("new") for k, c in fields.items()}
    return {k: v for k, v in after.items() if v is not None}


def _history(
    conn: Connection, nodes: list[dict[str, Any]], exclude: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Every done item of those nodes, oldest first, with its approved `item` and where it was sent."""
    ids = [n["id"] for n in nodes if n.get("published_key")]
    if not ids:
        return []
    i, r = breakdown_publish_items.c, breakdown_publish_runs.c
    stmt = (
        select(
            i.node_id, i.run_id, i.jira_key, i.updated_at, r.instance_id, r.proposal_entry, r.proposal_version
        )
        .select_from(breakdown_publish_items.join(breakdown_publish_runs, r.id == i.run_id))
        .where(i.node_id.in_(ids), i.state == "done")
        .order_by(i.updated_at, i.id)
    )
    if exclude is not None:
        stmt = stmt.where(
            not_(
                and_(
                    r.instance_id == exclude["instance_id"],
                    r.proposal_entry == exclude["entry"],
                    r.proposal_version == exclude["version"],
                )
            )
        )
    rows = [dict(x) for x in conn.execute(stmt).mappings()]
    pp = process_proposals.c
    proposals: dict[tuple[Any, int, int], tuple[dict[str, Any], dict[str, Any]]] = {}
    for proposal in {(x["instance_id"], x["proposal_entry"], x["proposal_version"]) for x in rows}:
        inst, entry, version = proposal
        found = conn.execute(
            select(pp.body, pp.target).where(
                pp.instance_id == inst, pp.stage == "review", pp.entry == entry, pp.version == version
            )
        ).one()
        items = {str(x.get("node_id")): x for x in found.body.get("items") or []}
        proposals[proposal] = (items, found.target or {})
    out = []
    for x in rows:
        items, target = proposals[(x["instance_id"], x["proposal_entry"], x["proposal_version"])]
        item = items.get(str(x["node_id"]))
        if item is not None and x["jira_key"]:
            out.append(x | {"item": item, "source_id": target.get("source_id")})
    return out


def _decisions(conn: Connection, nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What people decided about differences found in Jira (INPROOM-340), oldest first."""
    d = breakdown_link_decisions.c
    ids = [n["id"] for n in nodes if n.get("published_key")]
    stmt = select(breakdown_link_decisions).where(d.node_id.in_(ids), d.choice.in_(("take", "keep")))
    return [dict(x) for x in conn.execute(stmt.order_by(d.created_at, d.id)).mappings()] if ids else []


def _states(
    conn: Connection, nodes: list[dict[str, Any]], exclude: dict[str, Any] | None = None
) -> dict[Any, dict[str, Any]]:
    """What each node's issue holds as far as INPROOM knows, from every publishing and decision in time order:
    {key, source_id, written, content, taken} and, when known, `parent` (a key) and `type` (an id). A decision
    makes the Jira value the person saw the known one. `taken`: {field: our value} where Jira's was taken."""
    i = breakdown_publish_items.c

    def key_of(run_id: Any, parent: dict[str, Any] | None) -> str | None:
        if not parent or "ref" not in parent:
            return (parent or {}).get("key")
        return conn.execute(  # created in the same run: its real key is that item's
            select(i.jira_key).where(i.run_id == run_id, i.ref == parent["ref"])
        ).scalar_one_or_none()

    events = [(x["updated_at"], 0, x) for x in _history(conn, nodes, exclude)]
    events += [(x["created_at"], 1, x) for x in _decisions(conn, nodes)]
    out: dict[Any, dict[str, Any]] = {}
    for _, decided, x in sorted(events, key=lambda e: e[:2]):
        state = out.get(x["node_id"])
        if decided:
            if state is None or state["key"] != x["jira_key"]:
                continue
            if x["field"] == "parent":
                state["parent"] = (x["seen"] or {}).get("key")
            elif x["seen"] is None:
                state["content"].pop(x["field"], None)
            else:
                state["content"][x["field"]] = x["seen"]
            state["taken"].pop(x["field"], None)
            if x["choice"] == "take":
                state["taken"][x["field"]] = x["ours"]
            continue
        if state is None or state["key"] != x["jira_key"]:  # another issue: nothing carries over
            state = {"key": x["jira_key"], "written": False, "content": {}, "taken": {}}
            out[x["node_id"]] = state
        state["source_id"] = x["source_id"]
        item = x["item"]
        if item["action"] == "reuse":
            continue
        fields = dict(item.get("fields") or {})
        if item["action"] == "create":
            state |= {"taken": {}, "parent": key_of(x["run_id"], fields.get("parent"))}
            state["type"] = (fields.get("issuetype") or {}).get("id")
        elif moved := fields.pop("parent", None):
            state["parent"] = key_of(x["run_id"], moved["new"])
            state["taken"].pop("parent", None)
        state["content"] = apply(state["content"], item | {"fields": fields})
        state["written"] = True
        for name in fields:
            state["taken"].pop(name, None)
        out[x["node_id"]] = state
    return out


def decided_since(conn: Connection, project_id: Any, at: Any) -> bool:
    """Whether someone decided about a Jira change in this project after `at`."""
    d = breakdown_link_decisions.c
    stmt = select(d.id).where(d.project_id == project_id, d.created_at > at).limit(1)
    return conn.execute(stmt).first() is not None


def removed_since(conn: Connection, project_id: Any, at: Any) -> bool:
    """Whether an item of this project's breakdown was removed after `at` (INPROOM-344)."""
    n = breakdown_nodes.c
    stmt = select(n.id).where(n.project_id == project_id, n.removed_at > at).limit(1)
    return conn.execute(stmt).first() is not None


def load(
    conn: Connection, nodes: list[dict[str, Any]], exclude: dict[str, Any] | None = None
) -> dict[Any, dict[str, Any]]:
    """The states of the nodes some publishing created or updated. `exclude`: a proposal row (instance_id,
    entry, version) whose own runs do not count."""
    return {k: v for k, v in _states(conn, nodes, exclude).items() if v["written"]}


def issued(conn: Connection, nodes: list[dict[str, Any]]) -> dict[Any, dict[str, Any]]:
    """INPROOM-339: the states of every node in Jira. `content` is empty for an issue that was only reused."""
    return _states(conn, nodes)
