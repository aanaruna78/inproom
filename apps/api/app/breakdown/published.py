"""What earlier publishing put in Jira, node by node (INPROOM-334 / story INPROOM-49).

A later review of a partly or fully published tree must not create a published node again: it reuses the
issue when the node is as it was published, or updates it with only the fields that changed. A changed
field's current value is what was published, so a human edit made in Jira since then is a conflict
(INPROOM-330) and is never overwritten.

`load` reads the publish history: for each node, every done create and update, oldest first, each applied to
the state the ones before it left (INPROOM-338: an update holds only the fields it changed, so the newest one
alone does not say what Jira holds). `exclude` leaves out one proposal's own runs, so the approval being used
is rebuilt exactly as it was submitted: what its own run publishes never makes it stale midway.
"""

from typing import Any

from sqlalchemy import Connection, and_, not_, select

from app.db_schema import breakdown_publish_items, breakdown_publish_runs, process_proposals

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
    conn: Connection, nodes: list[dict[str, Any]], actions: tuple[str, ...], exclude: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Every done item of those nodes, oldest first, with its approved `item` and where it was sent."""
    ids = [n["id"] for n in nodes if n.get("published_key")]
    if not ids:
        return []
    i, r = breakdown_publish_items.c, breakdown_publish_runs.c
    stmt = (
        select(i.node_id, i.run_id, i.jira_key, r.instance_id, r.proposal_entry, r.proposal_version)
        .select_from(breakdown_publish_items.join(breakdown_publish_runs, r.id == i.run_id))
        .where(i.node_id.in_(ids), i.state == "done", i.action.in_(actions))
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


def load(
    conn: Connection, nodes: list[dict[str, Any]], exclude: dict[str, Any] | None = None
) -> dict[Any, dict[str, Any]]:
    """{node_id: {key, content}} for the nodes some publishing created or updated. `exclude`: a proposal
    row (instance_id, entry, version) whose own runs do not count."""
    out: dict[Any, dict[str, Any]] = {}
    for x in _history(conn, nodes, ("create", "update"), exclude):
        before = out.get(x["node_id"])
        same = before is not None and before["key"] == x["jira_key"]  # another issue: nothing carries over
        content = apply(before["content"] if before and same else {}, x["item"])
        out[x["node_id"]] = {"key": x["jira_key"], "content": content}
    return out


def issued(conn: Connection, nodes: list[dict[str, Any]]) -> dict[Any, dict[str, Any]]:
    """INPROOM-339: for every node in Jira, {key, source_id, content, parent, type}: the issue, the Jira
    project source it was published to, and what INPROOM wrote. `parent` (a key) and `type` (an id) are only
    there when INPROOM created the issue; `content` is empty for an issue that was only reused."""
    content = load(conn, nodes)
    out: dict[Any, dict[str, Any]] = {}
    i = breakdown_publish_items.c
    for x in _history(conn, nodes, ("create", "update", "reuse"), None):
        key, item = x["jira_key"], x["item"]
        before = out.get(x["node_id"])
        row = before if before and before["key"] == key else {"key": key, "content": {}}
        row = row | {"source_id": x["source_id"]}
        if item["action"] == "create":
            parent = item["fields"].get("parent") or {}
            if "ref" in parent:  # created in the same run: its real key is that item's
                parent = {
                    "key": conn.execute(
                        select(i.jira_key).where(i.run_id == x["run_id"], i.ref == parent["ref"])
                    ).scalar_one_or_none()
                }
            row |= {"parent": parent.get("key"), "type": (item["fields"].get("issuetype") or {}).get("id")}
        if (known := content.get(x["node_id"])) and known["key"] == key:
            row["content"] = known["content"]
        out[x["node_id"]] = row
    return out
