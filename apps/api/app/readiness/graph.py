"""The dependency graph of one Jira source (INPROOM-355 / story INPROOM-52, agreed 2026-12-28). Pure.

Edges come only from Jira's "Blocks" link type, read from both ends: issue A's outward "blocks B" and B's
inward "is blocked by A" are the same edge A -> B. Other link types are listed as related, never as
dependencies. A dependency the model suggests is a finding (INPROOM-356), never an edge here.

For one story:
- a cycle through it (a strongly connected component over every edge of the source, self-links included)
  needs *review*; the cycle is named by its visible keys, and issues the reader cannot see are only counted;
- each blocker not done needs *review*, saying where it is planned: the same sprint, a later sprint, another
  active sprint, or no sprint (a blocker in the story's own cycle is part of the cycle finding);
- blockers that are withheld (security level) or outside the project's Jira source need *review*, as a count
  and a reason, never their keys.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from app.readiness.rules import Check, Finding

BLOCKS = "blocks"
WHERE = {
    "same_sprint": "in the same sprint",
    "later_sprint": "planned for a later sprint",
    "other_sprint": "in another active sprint",
    "no_sprint": "in no sprint",
}


@dataclass
class Graph:
    known: dict[str, dict[str, Any]]  # issue id -> fact row (issue_id, key, category, sprint_ids, withheld)
    edges: set[tuple[str, str]]  # (blocker, blocked)
    related: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    cyclic: dict[str, frozenset[str]] = field(default_factory=dict)  # issue id -> its component


def build(facts: list[dict[str, Any]]) -> Graph:
    known = {str(f["issue_id"]): f for f in facts}
    edges: set[tuple[str, str]] = set()
    related: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for f in facts:
        if f.get("withheld"):
            continue
        me = str(f["issue_id"])
        for link in f.get("links") or []:
            target = str(link.get("target_id"))
            if str(link.get("type") or "").strip().lower() == BLOCKS:
                edges.add((me, target) if link.get("direction") == "outward" else (target, me))
            else:
                related[me].append(link)
    graph = Graph(known, edges, dict(related))
    graph.cyclic = _cycles(edges)
    return graph


def _cycles(edges: set[tuple[str, str]]) -> dict[str, frozenset[str]]:
    """Every node in a cycle -> its strongly connected component (Tarjan, iterative)."""
    out: dict[str, list[str]] = defaultdict(list)
    for a, b in sorted(edges):
        out[a].append(b)
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    found: dict[str, frozenset[str]] = {}
    counter = 0
    nodes = sorted({n for e in edges for n in e})
    for root in nodes:
        if root in index:
            continue
        work = [(root, 0)]
        while work:
            node, i = work.pop()
            if i == 0:
                index[node] = low[node] = counter
                counter += 1
                stack.append(node)
                on_stack.add(node)
            recurse = False
            children = out.get(node, [])
            while i < len(children):
                child = children[i]
                i += 1
                if child not in index:
                    work.append((node, i))
                    work.append((child, 0))
                    recurse = True
                    break
                if child in on_stack:
                    low[node] = min(low[node], index[child])
            if recurse:
                continue
            if low[node] == index[node]:
                component = []
                while True:
                    top = stack.pop()
                    on_stack.discard(top)
                    component.append(top)
                    if top == node:
                        break
                if len(component) > 1 or (node, node) in edges:
                    members = frozenset(component)
                    for m in component:
                        found[m] = members
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    return found


def _visible(graph: Graph, issue_id: str) -> bool:
    row = graph.known.get(issue_id)
    return row is not None and not row.get("withheld")


def _hidden_reason(graph: Graph, issue_id: str) -> str:
    return "withheld" if issue_id in graph.known else "outside"


def cycle_path(graph: Graph, start: str) -> list[str]:
    """A shortest cycle from `start` back to it, inside its component (breadth first, ids sorted)."""
    members = graph.cyclic.get(start)
    if not members:
        return []
    if (start, start) in graph.edges:
        return [start, start]
    nxt: dict[str, list[str]] = defaultdict(list)
    for a, b in sorted(graph.edges):
        if a in members and b in members:
            nxt[a].append(b)
    came: dict[str, str] = {}
    frontier = [start]
    while frontier:
        following = []
        for node in frontier:
            for child in nxt[node]:
                if child == start:  # node -> start closes the cycle: walk back from node to start
                    back = [node]
                    while back[-1] != start:
                        back.append(came[back[-1]])
                    return [*reversed(back), start]
                if child not in came:
                    came[child] = node
                    following.append(child)
        frontier = following
    return []


def where(blocker: dict[str, Any], scope_sprint: str | None, states: dict[str, str]) -> str:
    sprints = [str(s) for s in blocker.get("sprint_ids") or []]
    if scope_sprint is not None and scope_sprint in sprints:
        return "same_sprint"
    if any(states.get(s) == "future" for s in sprints):
        return "later_sprint"
    if any(states.get(s) == "active" for s in sprints):
        return "other_sprint"
    return "no_sprint"


def _key(graph: Graph, issue_id: str) -> str:
    return str(graph.known[issue_id].get("key") or issue_id)


def check(
    graph: Graph, issue_id: str, key: str, scope_sprint: str | None, states: dict[str, str]
) -> tuple[Check, list[Finding], dict[str, Any]]:
    """The story's dependency check, its findings, and what the detail view lists."""
    findings: list[Finding] = []
    blockers, hidden = [], {"withheld": 0, "outside": 0}
    for blocker in sorted(b for b, x in graph.edges if x == issue_id and b != issue_id):
        if not _visible(graph, blocker):
            hidden[_hidden_reason(graph, blocker)] += 1
            continue
        row = graph.known[blocker]
        done = row.get("category") == "done"
        place = "done" if done else where(row, scope_sprint, states)
        blockers.append(
            {"issue_id": blocker, "key": _key(graph, blocker), "status": row.get("status"), "where": place}
        )
        if not done and blocker not in graph.cyclic.get(issue_id, ()):  # a cycle is reported once, below
            findings.append(
                Finding(
                    "dependencies",
                    "open_blocker",
                    "review",
                    f"Blocked by {_key(graph, blocker)}, which is not done ({WHERE[place]})",
                    [{"type": "issue", "key": _key(graph, blocker), "relation": "is blocked by"}],
                )
            )
    if hidden["withheld"] or hidden["outside"]:
        parts = []
        if hidden["withheld"]:
            parts.append(f"{hidden['withheld']} withheld by their security level")
        if hidden["outside"]:
            parts.append(f"{hidden['outside']} outside this project's Jira source")
        total = hidden["withheld"] + hidden["outside"]
        findings.append(
            Finding(
                "dependencies",
                "hidden_blocker",
                "review",
                f"Blocked by {total} issue(s) you cannot see here ({', '.join(parts)}): check them in Jira",
                [],
            )
        )
    cycle: dict[str, Any] | None = None
    if issue_id in graph.cyclic:
        path = cycle_path(graph, issue_id)
        shown = [_key(graph, n) if _visible(graph, n) else None for n in path]
        unseen = len({n for n in path if not _visible(graph, n)})
        named = " \u2192 ".join(k or "(an issue you cannot see)" for k in shown)
        cycle = {"keys": [k for k in shown if k], "hidden": unseen}
        findings.append(
            Finding(
                "dependencies",
                "cycle",
                "review",
                f"In a dependency cycle: {named}. No issue in it can start first; break one link",
                [
                    {"type": "issue", "key": k, "relation": "blocks"}
                    for k in dict.fromkeys(k for k in shown if k)
                ],
            )
        )
    blocking = [
        {"issue_id": x, "key": _key(graph, x)}
        for b, x in sorted(graph.edges)
        if b == issue_id and x != issue_id and _visible(graph, x)
    ]
    related = [
        {"type": link.get("type"), "key": _key(graph, str(link.get("target_id")))}
        for link in graph.related.get(issue_id, [])
        if _visible(graph, str(link.get("target_id")))
    ]
    detail = {
        "blockers": blockers,
        "blocking": blocking,
        "related": related,
        "parent_key": (graph.known.get(issue_id) or {}).get("parent_key"),
        "cycle": cycle,
        "hidden_blockers": hidden,
    }
    outcome = "failed" if findings else "passed"
    return Check("dependencies", outcome), findings, detail
