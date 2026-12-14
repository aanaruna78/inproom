"""What a reader may see of the breakdown now (INPROOM-314 / story INPROOM-47).

A node or suggestion written from baseline requirements is withheld when any of those requirements cites a
source the reader may no longer see (the same rule as every other content read, INPROOM-309/310): its title
and AI-written fields are hidden, with the reason; what a person wrote stays. The stored rows never change.
"""

import uuid
from typing import Any

from sqlalchemy import Connection

WITHHELD_TITLE = "Withheld: a source it was written from is no longer visible"


class Seen:
    def __init__(self, conn: Connection, project: dict[str, Any]):
        self.conn, self.project = conn, project
        self.cache: dict[str, tuple[list[dict[str, Any]], dict[int, str]]] = {}
        self._jira_over: tuple[str, str] | None | bool = False  # not looked up yet

    def baseline(self, baseline_id: Any) -> tuple[list[dict[str, Any]], dict[int, str]]:
        """(visible requirements, {n: reason} of the hidden ones)."""
        from app.breakdown.job import baseline_requirements

        key = str(baseline_id)
        if key not in self.cache:
            visible, excluded = baseline_requirements(self.conn, self.project, uuid.UUID(key))
            self.cache[key] = (visible, {e["n"]: e["reason"] for e in excluded})
        return self.cache[key]

    def why_not(self, refs: list[dict[str, Any]]) -> str | None:
        for r in refs or []:
            reason = self.baseline(r["baseline_id"])[1].get(r["requirement_n"])
            if reason:
                return reason
        return None

    def node(self, body: dict[str, Any], origins: dict[str, str]) -> dict[str, Any]:
        reason = self.why_not(body.get("source_refs") or [])
        if not reason:
            return body | {"withheld": False, "withheld_reason": None}
        kept = {k: v for k, v in (body.get("fields") or {}).items() if origins.get(k) == "user"}
        title = body["title"] if body.get("origin") == "user" else WITHHELD_TITLE
        return body | {"fields": kept, "title": title, "withheld": True, "withheld_reason": reason}

    def payload(self, payload: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        reason = self.why_not(payload.get("source_refs") or [])
        if not reason:
            return payload, None
        hidden = {k: payload[k] for k in ("kind", "source_refs", "human_fields", "basis") if k in payload}
        return hidden | {"title": WITHHELD_TITLE}, reason

    def jira_restricted(self) -> tuple[str, str] | None:
        """(classification, cap) when the migrated Jira source is classified above the project's cap
        (INPROOM-322): its issues are then neither candidates nor shown in matches."""
        if self._jira_over is False:
            from app.content import policies
            from app.modules.migration import plan_of

            plan = plan_of(self.conn, self.project["id"])
            self._jira_over = (
                policies.exceeds(self.conn, "jira", plan["jira_source_id"], self.project["id"])
                if plan is not None and plan["jira_source_id"] is not None
                else None
            )
        return self._jira_over  # type: ignore[return-value]

    def match(self, m: dict[str, Any] | None) -> dict[str, Any] | None:
        """A stored match as the reader may see it: no Jira issue content while the source is over the cap."""
        if not m or not self.jira_restricted():
            return m
        kept = {k: m[k] for k in ("classification", "decision", "matched_at") if k in m}
        return kept | {
            "jira_key": None,
            "issue": None,
            "candidates": [],
            "reasons": [],
            "differences": [],
            "withheld": True,
        }
