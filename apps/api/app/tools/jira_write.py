"""The Jira write adapter (INPROOM-330 / story INPROOM-49, agreed 2026-12-16).

It applies ONE item of an approved breakdown proposal (INPROOM-48's payload), which the broker hands over
with its parent resolved to a real Jira key:
- `create`: POST /issue with the approved fields, and the broker's write key as the entity property
  `inproom.operation`, so an unknown result can be looked up without a second copy;
- `update`: the live issue first. If a field the approval saw differs now, or the issue changed after the
  inventory time the approval saw, it is refused as JIRA_CONFLICT with the live and approved values: a human
  edit is never overwritten. Otherwise PUT /issue/{key} with only the approved new values;
- `reuse`: nothing is written; the issue must still be in the target project, and (reuse and update) one of
  the issue types the approved kind maps to, or it is refused as ISSUE_TYPE_CHANGED.

A write is sent once and never retried here. 429, 503 and an unreachable Jira are not sent (NotSent, with
Retry-After); any other failure after sending (a read timeout, a dropped connection, 500/502/504) is unknown,
and the broker asks `lookup`. Jira's JQL cannot search entity properties set over REST (only properties an
installed app declares are indexed), so `lookup` searches candidates by summary and creation time and then
reads each one's `inproom.operation`: only an exact key match counts.
Jira Cloud only: the descriptions are Atlassian Document Format (REST v3).
"""

from datetime import datetime
from typing import Any

import httpx

from app.api_errors import ApiError
from app.connectors.base import ProviderError, RateLimited
from app.tools import writes
from app.tools.reads import Call

PROPERTY = "inproom.operation"
MAX_CANDIDATES = 20


def _retry_after(response: httpx.Response) -> int | None:
    value = response.headers.get("retry-after")
    try:
        return max(1, int(value)) if value else None
    except ValueError:
        return 60


def _jira_message(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return f"Jira answered HTTP {response.status_code}"
    errors = [f"{k}: {v}" for k, v in (data.get("errors") or {}).items()]
    parts = list(data.get("errorMessages") or []) + errors
    return "; ".join(str(p) for p in parts)[:300] or f"Jira answered HTTP {response.status_code}"


def text_of(value: Any) -> Any:
    """A comparable form of a Jira field value: ADF as its text, an object as its id, key, value or name."""
    if isinstance(value, dict):
        if value.get("type") == "doc" or "content" in value:
            out: list[str] = []

            def walk(n: Any) -> None:
                if isinstance(n, dict):
                    if n.get("type") == "text":
                        out.append(str(n.get("text", "")))
                    for c in n.get("content") or []:
                        walk(c)

            walk(value)
            return " ".join(" ".join(out).split())
        for k in ("id", "key", "accountId", "value", "name"):
            if k in value:
                return str(value[k])
        return value
    if isinstance(value, list):
        return [text_of(v) for v in value]
    if isinstance(value, str):
        return " ".join(value.split())
    return value


def _when(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).replace("Z", "+00:00")
    if len(s) > 5 and s[-5] in "+-" and s[-3] != ":":  # Jira's +0000
        s = s[:-2] + ":" + s[-2:]
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def is_empty(value: Any) -> bool:
    return text_of(value) in (None, "", [], {})


def conflicts(item: dict[str, Any], live: dict[str, Any]) -> dict[str, Any]:
    """The approved update's fields that changed in Jira since the approval saw them. Empty: none did."""
    out: dict[str, Any] = {}
    fields = live.get("fields") or {}
    for name, change in sorted((item.get("fields") or {}).items()):
        seen, now = change.get("current"), fields.get(name)
        if name == "parent":  # Jira answers with the whole parent issue: its key says which
            now = {"key": now["key"]} if now else None
        # null is "not known" (a matched issue's field outside the inventory), unless it is known to be empty
        # (a published issue's field never published, INPROOM-338): then a live value is someone's edit
        if seen is None and change.get("current_empty"):
            differs = not is_empty(now)
        else:
            differs = seen is not None and text_of(now) != text_of(seen)
        if differs:
            out[name] = {"approved_current": seen, "live": now, "new": change.get("new")}
    seen_at, live_at = _when(item.get("seen_updated")), _when(fields.get("updated"))
    if seen_at and live_at and live_at > seen_at:  # INPROOM-335: any later instant, milliseconds too
        out["updated"] = {"approved_current": item["seen_updated"], "live": fields.get("updated")}
    return out


class JiraWrite:
    timeout_s = 30

    # ------------------------------------------------------------------ plumbing
    @staticmethod
    def _open(call: Call, target: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        """The provider for the target's selected Jira project, and that source. Nothing is sent yet."""
        from app.connectors.registry import jira_for
        from app.db import tenant_session
        from app.modules.connections import credential_of, load_connection
        from app.modules.jira_sources import _source

        try:
            with tenant_session(call.principal.tenant_id) as conn:
                source = _source(conn, call.principal, call.project_id, target["source_id"])
                cid = source["connection_id"]
                row = load_connection(conn, call.principal, call.request, cid, "project.read")
                token = credential_of(conn, call.principal, row)
            provider = jira_for(row, token, call.transports)
        except ApiError as exc:
            raise writes.NotSent(f"the Jira connection cannot be used: {exc.detail}") from None
        if not provider.cloud:
            provider.close()
            raise writes.Refused(
                "JIRA_SERVER_UNSUPPORTED",
                "Publishing needs Jira Cloud (descriptions are Atlassian Document Format)",
            )
        return provider, source

    @staticmethod
    def _read(fn: Any, *args: Any) -> Any:
        """A read before anything is sent: a failure means nothing was written."""
        try:
            return fn(*args)
        except RateLimited as exc:
            raise writes.NotSent("Jira rate limit reached", retry_after=exc.retry_after) from None
        except ProviderError as exc:
            raise writes.NotSent(f"Jira could not be read before writing: {exc}") from None

    @staticmethod
    def _send(provider: Any, method: str, path: str, body: dict[str, Any]) -> httpx.Response:
        try:
            r = provider.write(method, path, body)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise writes.NotSent(f"Jira could not be reached ({type(exc).__name__})") from None
        # any other transport error or timeout propagates: it may have been applied (unknown)
        status = r.status_code
        if status == 429:
            raise writes.NotSent("Jira rate limit reached", retry_after=_retry_after(r) or 60)
        if status == 503:
            raise writes.NotSent("Jira is unavailable", retry_after=_retry_after(r))
        if status >= 500:
            raise RuntimeError(f"Jira answered HTTP {status}: whether it was applied is unknown")
        if status in (401, 403):
            raise writes.Refused("JIRA_FORBIDDEN", f"Jira refused the credential: {_jira_message(r)}")
        if status == 404:
            raise writes.Refused("ISSUE_NOT_FOUND", _jira_message(r))
        if status >= 400:
            raise writes.Refused("JIRA_FIELD_INVALID", _jira_message(r))
        if status >= 300:
            raise writes.Refused("JIRA_REDIRECT", "Jira answered with a redirect, which is never followed")
        return r

    @staticmethod
    def _link(provider: Any, key: str) -> str:
        return f"{provider.base_url.rstrip('/')}/browse/{key}"

    def _live(self, provider: Any, source: dict[str, Any], item: dict[str, Any], fields: list[str]) -> dict:
        live = self._read(provider.get_issue, item["key"], [*fields, "project", "issuetype", "updated"])
        if live is None:
            raise writes.Refused(
                "ISSUE_NOT_FOUND", f"{item['key']} is not in Jira any more (deleted, or not visible)"
            )
        project = ((live.get("fields") or {}).get("project") or {}).get("key")
        if live.get("key") != item["key"] or (project and project != source["jira_key"]):
            raise writes.Refused(
                "ISSUE_MOVED", f"{item['key']} moved to {live.get('key')} (project {project}): match it again"
            )
        # INPROOM-337: an Epic that became a Story is not the parent that was approved
        itype = (live.get("fields") or {}).get("issuetype") or {}
        allowed = item.get("issue_type_ids")
        if allowed and str(itype.get("id")) not in allowed:
            approved = item.get("issue_type") or item.get("kind")
            raise writes.Refused(
                "ISSUE_TYPE_CHANGED",
                f"{item['key']} is a {itype.get('name') or 'different type'} in Jira now, not the approved "
                f"{approved}: match it again, or skip it",
                details={"approved": approved, "live": itype.get("name"), "live_id": itype.get("id")},
            )
        return live

    # ------------------------------------------------------------------ the contract
    def send(self, call: Call, tool: str, target: dict[str, Any], body: Any, key: str) -> dict[str, Any]:
        if not isinstance(body, dict) or body.get("action") not in ("create", "update", "reuse"):
            raise writes.Refused("JIRA_ITEM_REQUIRED", "jira.write applies one breakdown item (a part)")
        provider, source = self._open(call, target)
        try:
            if body["action"] == "reuse":
                live = self._live(provider, source, body, ["summary"])
                link = self._link(provider, live["key"])
                return {"action": "reuse", "key": live["key"], "id": str(live.get("id")), "link": link}
            if body["action"] == "update":
                live = self._live(provider, source, body, list(body.get("fields") or {}))
                if found := conflicts(body, live):
                    raise writes.Refused(
                        "JIRA_CONFLICT",
                        f"{body['key']} was edited in Jira after the approval: "
                        + ", ".join(sorted(found))
                        + ". Edit the breakdown and submit it again, or skip the item",
                        details={"conflicts": found},
                    )
                new = {k: v.get("new") for k, v in (body.get("fields") or {}).items()}
                self._send(provider, "PUT", f"/issue/{body['key']}", {"fields": new})
                return {
                    "action": "update",
                    "key": body["key"],
                    "id": str(live.get("id")),
                    "link": self._link(provider, body["key"]),
                    "fields": sorted(new),
                }
            r = self._send(
                provider,
                "POST",
                "/issue",
                {
                    "fields": body["fields"],
                    "properties": [{"key": PROPERTY, "value": {"key": key, "ref": body.get("ref")}}],
                },
            )
            created = r.json()
            return {
                "action": "create",
                "key": created["key"],
                "id": str(created.get("id")),
                "link": self._link(provider, created["key"]),
            }
        finally:
            provider.close()

    def lookup(
        self, call: Call, tool: str, target: dict[str, Any], body: Any, key: str
    ) -> dict[str, Any] | None:
        """After an unknown result: the write's result if Jira holds it, else None (then the broker holds)."""
        provider, source = self._open(call, target)
        try:
            if body.get("action") == "update":
                live = provider.get_issue(body["key"], list(body.get("fields") or {}))
                fields = (live or {}).get("fields") or {}
                wanted = (body.get("fields") or {}).items()
                if live and all(text_of(fields.get(k)) == text_of(v.get("new")) for k, v in wanted):
                    return {
                        "action": "update",
                        "key": body["key"],
                        "id": str(live.get("id")),
                        "link": self._link(provider, body["key"]),
                        "fields": sorted(body.get("fields") or {}),
                        "found_by_lookup": True,
                    }
                return None
            if body.get("action") != "create":
                return None
            summary = str((body.get("fields") or {}).get("summary") or "")
            phrase = summary.replace("\\", "\\\\").replace('"', '\\"')
            jql = (
                f'project = "{source["jira_key"]}" AND summary ~ "{phrase}" AND created >= -2d '
                "ORDER BY created DESC"
            )
            page = provider.search_issues(jql, ["summary", "created"], None, MAX_CANDIDATES)
            for issue in page.issues[:MAX_CANDIDATES]:
                value = provider.issue_property(issue["key"], PROPERTY)
                if isinstance(value, dict) and value.get("key") == key:
                    return {
                        "action": "create",
                        "key": issue["key"],
                        "id": str(issue.get("id")),
                        "link": self._link(provider, issue["key"]),
                        "found_by_lookup": True,
                    }
            return None
        finally:
            provider.close()
