"""What earlier publishing put in Jira, node by node (INPROOM-334 / story INPROOM-49).

A later review of a partly or fully published tree must not create a published node again: it reuses the
issue when the node is as it was published, or updates it with only the fields that changed. A changed
field's current value is what was published, so a human edit made in Jira since then is a conflict
(INPROOM-330) and is never overwritten.

`load` reads the publish history: for each node, the newest done create or update, and its approved item
from that run's proposal. `exclude` leaves out one proposal's own runs, so the approval being used is
rebuilt exactly as it was submitted: what its own run publishes never makes it stale midway.
"""

from typing import Any

from sqlalchemy import Connection, and_, not_, select

from app.db_schema import breakdown_publish_items, breakdown_publish_runs, process_proposals

# create body fields that are the publisher's own, not the node's content
NOT_CONTENT = frozenset({"project", "issuetype", "parent"})


def content(item: dict[str, Any]) -> dict[str, Any]:
    """The field values an approved create or update item left in Jira."""
    fields = item.get("fields") or {}
    if item["action"] == "create":
        return {k: v for k, v in fields.items() if k not in NOT_CONTENT}
    # an update: the summary is the item's title either way (changed or already so); then the new values
    return {"summary": item["title"]} | {k: (c or {}).get("new") for k, c in fields.items()}


def load(
    conn: Connection, nodes: list[dict[str, Any]], exclude: dict[str, Any] | None = None
) -> dict[Any, dict[str, Any]]:
    """{node_id: {key, content}} for the nodes some publishing created or updated. `exclude`: a proposal
    row (instance_id, entry, version) whose own runs do not count."""
    ids = [n["id"] for n in nodes if n.get("published_key")]
    if not ids:
        return {}
    i, r = breakdown_publish_items.c, breakdown_publish_runs.c
    stmt = (
        select(i.node_id, i.ref, i.jira_key, r.instance_id, r.proposal_entry, r.proposal_version)
        .select_from(breakdown_publish_items.join(breakdown_publish_runs, r.id == i.run_id))
        .where(i.node_id.in_(ids), i.state == "done", i.action.in_(("create", "update")))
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
    newest: dict[Any, Any] = {}
    for row in conn.execute(stmt).mappings():
        newest[row["node_id"]] = row  # ordered oldest first: the last one wins
    if not newest:
        return {}
    pp = process_proposals.c
    wanted = {(row["instance_id"], row["proposal_entry"], row["proposal_version"]) for row in newest.values()}
    bodies: dict[tuple[Any, int, int], dict[str, Any]] = {}
    for inst, entry, version in wanted:
        body = conn.execute(
            select(pp.body).where(
                pp.instance_id == inst, pp.stage == "review", pp.entry == entry, pp.version == version
            )
        ).scalar_one_or_none()
        bodies[(inst, entry, version)] = {
            str(x.get("node_id")): x for x in (body or {}).get("items") or [] if x.get("node_id")
        }
    out: dict[Any, dict[str, Any]] = {}
    for node_id, row in newest.items():
        item = bodies[(row["instance_id"], row["proposal_entry"], row["proposal_version"])].get(str(node_id))
        if item is not None and row["jira_key"]:
            out[node_id] = {"key": row["jira_key"], "content": content(item)}
    return out
