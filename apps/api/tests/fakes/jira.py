"""A small fake of the Jira Cloud / Data Center REST APIs (INPROOM-130).

In-process via `transport()` (httpx.MockTransport) for API tests, or as a real HTTP server via
`python -m tests.fakes.jira --port 18091` for browser E2E. State is plain data so tests can revoke access,
change the schema and inject failures. REST v3 (Cloud, Basic email:token) and v2 (Data Center, Bearer PAT)
are served from the same state.
"""

import base64
import copy
import json
import re
import zlib
from dataclasses import dataclass, field
from typing import Any

import httpx

ALL_PERMS = {
    "BROWSE_PROJECTS",
    "CREATE_ISSUES",
    "EDIT_ISSUES",
    "LINK_ISSUES",
    "TRANSITION_ISSUES",
    "ADD_COMMENTS",
}
BROWSE_ONLY = {"BROWSE_PROJECTS"}

# Fake credentials (shaped like Atlassian API tokens; never real).
EMAIL = "bot@acme.example"
VALID_TOKEN = "ATATT3xFfGF0VALID00000000000000000000000000000000000000000000000000000000=AB12CD34"
READONLY_TOKEN = "ATATT3xFfGF0READONLY000000000000000000000000000000000000000000000000000=EF56AB78"
BAD_TOKEN = "ATATT3xFfGF0NOPE00000000000000000000000000000000000000000000000000000000=00000000"
DC_PAT = "NjQ2MzA0ODcwNzYzOkFAKEDATACENTERPATaBcDeFgHiJkLmNoPqRsTuVwXyZ012"

STORY_POINTS = "customfield_10016"
SPRINT = "customfield_10020"
EPIC_LINK = "customfield_10014"
ACCEPTANCE = "customfield_10050"
TEAM = "customfield_10060"


def _status(sid: str, name: str, category: str) -> dict[str, Any]:
    return {"id": sid, "name": name, "statusCategory": {"key": category}}


TODO = _status("1", "To Do", "new")
DOING = _status("3", "In Progress", "indeterminate")
REVIEW = _status("10001", "In Review", "indeterminate")
DONE = _status("10002", "Done", "done")
VERIFIED = _status("10003", "Verified", "done")


@dataclass
class FakeProject:
    id: str
    key: str
    name: str
    issue_types: list[dict[str, Any]]
    statuses: dict[str, list[dict[str, Any]]]  # issue type id -> statuses
    boards: list[dict[str, Any]] = field(default_factory=list)
    issues: list[dict[str, Any]] = field(default_factory=list)
    # INPROOM-313: extra fields Jira requires on create, per issue type id (beyond the standard ones)
    required_fields: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


@dataclass
class FakeUser:
    email: str
    account_id: str
    access: dict[str, set[str]]  # project key -> granted permissions
    valid: bool = True


class FakeJira:
    def __init__(self) -> None:
        self.projects: dict[str, FakeProject] = {}
        self.fields: list[dict[str, Any]] = []
        self.link_types: list[dict[str, Any]] = []
        self.sprints: dict[int, list[dict[str, Any]]] = {}  # board id -> sprints
        self.users: dict[str, FakeUser] = {}  # token -> user
        self.failures: list[str] = []  # next responses: "timeout" | "500" | "ratelimit" | "redirect"
        self.search_calls = 0
        self.fail_searches_from: int | None = None  # search call number from which searches answer 503
        self.calls: list[tuple[str, str]] = []
        self.createmeta_down = False  # INPROOM-313: create metadata answers 503 while set
        # INPROOM-330: writes. Every applied create/update, in order, and faults for the next matching writes.
        self.writes: list[dict[str, Any]] = []
        self.faults: list[dict[str, Any]] = []
        self.moved: dict[str, str] = {}  # old key -> new key (Jira answers a moved issue under its new key)
        self._next_id = 30000
        # INPROOM-351: (path regex, "403" | "503" | "timeout") for the next matching agile requests
        self.agile_faults: list[tuple[str, str]] = []
        self._minute = 0

    # ---- writes (INPROOM-330)
    def fault(
        self,
        method: str,
        path: str,
        mode: str,
        retry_after: int | None = None,
        times: int = 1,
        after: int = 0,
    ) -> None:
        """The next `times` requests matching `method` and the `path` regex (after /rest/api/N) fail, once
        `after` matching requests have passed: mode "429" | "503" | "500" | "400" | "connect" (nothing sent)
        | "timeout" (before applying) | "apply_then_timeout" (applied, then the answer is lost)."""
        for n in range(times):
            fault = {"method": method, "path": path, "mode": mode, "retry_after": retry_after}
            self.faults.append(fault | {"after": after if n == 0 else 0})

    def _now(self) -> str:
        self._minute += 1
        return f"2026-12-16T{9 + self._minute // 60:02d}:{self._minute % 60:02d}:00.000+0000"

    def find(self, key: str) -> tuple[FakeProject, dict[str, Any]] | None:
        key = self.moved.get(key, key)
        for project in self.projects.values():
            for issue in project.issues:
                if issue["key"] == key:
                    return project, issue
        return None

    def edit(self, key: str, **fields: Any) -> None:
        """A human edits the issue in Jira: its fields change and `updated` moves on."""
        _, issue = self.find(key) or (None, None)
        assert issue is not None, key
        issue["fields"].update(fields)
        issue["fields"]["updated"] = self._now()

    def move(self, key: str, to_project: str) -> str:
        project, issue = self.find(key) or (None, None)
        assert project is not None and issue is not None, key
        target = self.projects[to_project]
        project.issues.remove(issue)
        new_key = f"{target.key}-{len(target.issues) + 900}"
        issue["key"] = new_key
        target.issues.append(issue)
        self.moved[key] = new_key
        return new_key

    def delete(self, key: str) -> None:
        project, issue = self.find(key) or (None, None)
        assert project is not None and issue is not None, key
        project.issues.remove(issue)

    def created(self) -> list[dict[str, Any]]:
        return [w for w in self.writes if w["method"] == "POST"]

    def _take_fault(self, method: str, rest: str) -> dict[str, Any] | None:
        for i, f in enumerate(self.faults):
            if f["method"] == method and re.fullmatch(f["path"], rest):
                if f.get("after"):
                    f["after"] -= 1
                    return None
                return self.faults.pop(i)
        return None

    def _write(self, request: httpx.Request, rest: str, user: FakeUser) -> httpx.Response | None:
        method = request.method
        m = re.fullmatch(r"/issue/([^/]+)(/properties/([^/]+))?", rest)
        if not ((method == "POST" and rest == "/issue") or (m and method in ("GET", "PUT"))):
            return None
        fault = self._take_fault(method, rest)
        mode = fault["mode"] if fault else None
        if mode == "connect":
            raise httpx.ConnectError("fake connection refused", request=request)
        if mode == "timeout":
            raise httpx.ReadTimeout("fake timeout before applying", request=request)
        if mode in ("429", "503", "500", "400"):
            headers = {"retry-after": str(fault["retry_after"])} if fault.get("retry_after") else {}
            return self._json(int(mode), {"errorMessages": [f"fake {mode}"]}, headers)
        if method == "POST":
            response = self._create(json.loads(request.content or b"{}"), user)
        elif m and m.group(2):
            response = self._property(m.group(1), m.group(3), user)
        elif method == "GET":
            response = self._get_issue(m.group(1), request.url.params, user)
        else:
            response = self._update(m.group(1), json.loads(request.content or b"{}"), user)
        if mode == "apply_then_timeout":
            raise httpx.ReadTimeout("fake timeout after applying", request=request)
        return response

    def _can(self, user: FakeUser, project: FakeProject, perm: str) -> bool:
        granted = user.access.get(project.key, set())
        return "BROWSE_PROJECTS" in granted and perm in granted

    def _create(self, body: dict[str, Any], user: FakeUser) -> httpx.Response:
        fields = dict(body.get("fields") or {})
        key = (fields.get("project") or {}).get("key")
        project = self.projects.get(key or "")
        if project is None or "BROWSE_PROJECTS" not in user.access.get(project.key, set()):
            return self._json(400, {"errors": {"project": "valid project is required"}})
        if not self._can(user, project, "CREATE_ISSUES"):
            return self._json(403, {"errorMessages": ["You do not have permission to create issues"]})
        itype = next(
            (t for t in project.issue_types if t["id"] == (fields.get("issuetype") or {}).get("id")), None
        )
        errors: dict[str, str] = {}
        if itype is None:
            errors["issuetype"] = "valid issue type is required"
        if not str(fields.get("summary") or "").strip():
            errors["summary"] = "You must specify a summary of the issue."
        parent = fields.get("parent")
        if parent is not None:
            found = self.find(parent.get("key", ""))
            if found is None or found[0] is not project:
                errors["parent"] = "Could not find the parent issue"
        elif itype is not None and itype.get("subtask"):
            errors["parent"] = "Sub-tasks must be created with a parent"
        for required in project.required_fields.get((itype or {}).get("id", ""), []):
            if fields.get(required["fieldId"]) in (None, "", []):
                errors[required["fieldId"]] = f"{required['name']} is required."
        if errors:
            return self._json(400, {"errorMessages": [], "errors": errors})
        self._next_id += 1
        issue_key = f"{project.key}-{len(project.issues) + 1}"
        while self.find(issue_key):
            issue_key = f"{project.key}-{int(issue_key.rsplit('-', 1)[1]) + 1}"
        now = self._now()
        stored = fields | {
            "project": {"id": project.id, "key": project.key},
            "issuetype": {"id": itype["id"], "name": itype["name"]},
            "status": TODO,
            "created": now,
            "updated": now,
            "labels": fields.get("labels") or [],
            "issuelinks": [],
        }
        if parent is not None:
            stored["parent"] = {"key": self.find(parent["key"])[1]["key"]}
        issue = {"id": str(self._next_id), "key": issue_key, "fields": stored}
        issue["properties"] = {p["key"]: p["value"] for p in body.get("properties") or []}
        project.issues.append(issue)
        self.writes.append({"method": "POST", "key": issue_key, "fields": copy.deepcopy(fields)})
        return self._json(
            201, {"id": issue["id"], "key": issue_key, "self": f"/rest/api/3/issue/{issue['id']}"}
        )

    def _visible(self, key: str, user: FakeUser) -> tuple[FakeProject, dict[str, Any]] | None:
        found = self.find(key)
        if found is None or "BROWSE_PROJECTS" not in user.access.get(found[0].key, set()):
            return None
        return found

    def _get_issue(self, key: str, params: httpx.QueryParams, user: FakeUser) -> httpx.Response:
        found = self._visible(key, user)
        if found is None:
            return self._json(
                404, {"errorMessages": ["Issue does not exist or you do not have permission to see it."]}
            )
        project, issue = found
        wanted = [w for w in params.get("fields", "*all").split(",") if w]
        fields = issue["fields"] | {"project": {"id": project.id, "key": project.key}}
        if "*all" not in wanted:
            fields = {k: v for k, v in fields.items() if k in wanted}
        return self._json(200, {"id": issue["id"], "key": issue["key"], "fields": fields})

    def _property(self, key: str, name: str, user: FakeUser) -> httpx.Response:
        found = self._visible(key, user)
        props = (found[1].get("properties") or {}) if found else {}
        if found is None or name not in props:
            return self._json(404, {"errorMessages": ["The property was not found"]})
        return self._json(200, {"key": name, "value": props[name]})

    def _update(self, key: str, body: dict[str, Any], user: FakeUser) -> httpx.Response:
        found = self._visible(key, user)
        if found is None:
            return self._json(
                404, {"errorMessages": ["Issue does not exist or you do not have permission to see it."]}
            )
        project, issue = found
        if not self._can(user, project, "EDIT_ISSUES"):
            return self._json(403, {"errorMessages": ["You do not have permission to edit issues"]})
        fields = body.get("fields") or {}
        if "summary" in fields and not str(fields["summary"] or "").strip():
            return self._json(400, {"errors": {"summary": "You must specify a summary of the issue."}})
        issue["fields"].update(fields)
        issue["fields"]["updated"] = self._now()
        self.writes.append({"method": "PUT", "key": issue["key"], "fields": copy.deepcopy(fields)})
        return httpx.Response(204)

    # ---- setup helpers
    def add_user(self, token: str, email: str, access: dict[str, set[str]]) -> FakeUser:
        self.users[token] = FakeUser(
            email, f"acc-{len(self.users) + 1}", {k: set(v) for k, v in access.items()}
        )
        return self.users[token]

    def revoke(self, token: str, key: str) -> None:
        self.users[token].access.pop(key, None)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # ---- request handling
    @staticmethod
    def _json(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
        return httpx.Response(
            status, content=json.dumps(body), headers={"content-type": "application/json"} | (headers or {})
        )

    def _user(self, request: httpx.Request) -> FakeUser | None:
        auth = request.headers.get("authorization", "")
        if auth.startswith("Basic "):
            try:
                email, _, token = base64.b64decode(auth[6:]).decode().partition(":")
            except ValueError:
                return None
            user = self.users.get(token)
            return user if user and user.email == email and user.valid else None
        user = self.users.get(auth.removeprefix("Bearer "))
        return user if user and user.valid else None

    @staticmethod
    def _page(values: list[Any], params: httpx.QueryParams) -> dict[str, Any]:
        start, size = int(params.get("startAt", "0")), int(params.get("maxResults", "50"))
        chunk = values[start : start + size]
        return {
            "values": chunk,
            "startAt": start,
            "maxResults": size,
            "total": len(values),
            "isLast": start + len(chunk) >= len(values),
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if self.failures:
            failure = self.failures.pop(0)
            if failure == "timeout":
                raise httpx.ReadTimeout("fake timeout", request=request)
            if failure == "500":
                return self._json(503, {"errorMessages": ["unavailable"]})
            if failure == "ratelimit":
                return self._json(429, {"errorMessages": ["rate limited"]}, {"retry-after": "42"})
            if failure == "redirect":
                return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data"})
        user = self._user(request)
        if user is None:
            return self._json(401, {"errorMessages": ["Unauthorized"]})
        browsable = {k: p for k, p in self.projects.items() if "BROWSE_PROJECTS" in user.access.get(k, set())}
        params = request.url.params

        api = re.fullmatch(r"/rest/api/[23](/.*)", path)
        if api:
            return self._api(request, api.group(1), user, browsable, params)
        if path.startswith("/rest/agile/"):
            hit = next((f for f in self.agile_faults if re.fullmatch(f[0], path)), None)
            if hit:
                self.agile_faults.remove(hit)
                if hit[1] == "timeout":
                    raise httpx.ReadTimeout("fake timeout", request=request)
                return self._json(int(hit[1]), {"errorMessages": ["agile fault"]})
        if path == "/rest/agile/1.0/board":
            key = params.get("projectKeyOrId", "")
            if key and key not in browsable:
                return self._json(404, {"errorMessages": ["project not found"]})
            boards = [b for k, p in browsable.items() if not key or k == key for b in p.boards]
            return self._json(200, self._page(boards, params))
        m = re.fullmatch(r"/rest/agile/1.0/board/(\d+)/sprint", path)
        if m:
            board_id = int(m.group(1))
            board = next((b for p in browsable.values() for b in p.boards if b["id"] == board_id), None)
            if board is None:
                return self._json(404, {"errorMessages": ["board not found"]})
            if board["type"] != "scrum":
                return self._json(400, {"errorMessages": ["The board does not support sprints"]})
            return self._json(200, self._page(self.sprints.get(board_id, []), params))
        m = re.fullmatch(r"/rest/agile/1.0/sprint/(\d+)/issue", path)
        if m:  # INPROOM-351: every visible issue in the sprint, whichever project, paged under "issues"
            sprint = int(m.group(1))
            if not any(s["id"] == sprint for sprints in self.sprints.values() for s in sprints):
                return self._json(404, {"errorMessages": ["sprint not found"]})
            found = [
                {"id": i["id"], "key": i["key"], "fields": {"project": {"id": p.id}}}
                for p in browsable.values()
                for i in p.issues
                if any(
                    (x.get("id") if isinstance(x, dict) else None) == sprint
                    for x in i["fields"].get(SPRINT) or []
                )
            ]
            start, size = int(params.get("startAt", "0")), int(params.get("maxResults", "50"))
            return self._json(
                200, {"issues": found[start : start + size], "startAt": start, "total": len(found)}
            )
        return self._json(404, {"errorMessages": ["not found"]})

    def _api(
        self,
        request: httpx.Request,
        rest: str,
        user: FakeUser,
        browsable: dict[str, FakeProject],
        params: httpx.QueryParams,
    ) -> httpx.Response:
        written = self._write(request, rest, user)
        if written is not None:
            return written
        if rest == "/myself":
            return self._json(
                200, {"accountId": user.account_id, "emailAddress": user.email, "displayName": "Bot"}
            )
        if rest == "/project/search":
            q = params.get("query", "").lower()
            found = [
                {"id": p.id, "key": p.key, "name": p.name}
                for p in sorted(browsable.values(), key=lambda p: p.key)
                if q in f"{p.key} {p.name}".lower()
            ]
            return self._json(200, self._page(found, params))
        if rest == "/project":
            return self._json(200, [{"id": p.id, "key": p.key, "name": p.name} for p in browsable.values()])
        m = re.fullmatch(r"/project/([^/]+)(/statuses)?", rest)
        if m:
            project = browsable.get(m.group(1)) or next(
                (p for p in browsable.values() if p.id == m.group(1)), None
            )
            if project is None:
                # Real Jira: 404 for unknown projects, 403-ish/404 for ones the user cannot browse.
                return self._json(404, {"errorMessages": ["No project could be found"]})
            if m.group(2):
                return self._json(
                    200,
                    [
                        {"id": t["id"], "name": t["name"], "statuses": project.statuses.get(t["id"], [])}
                        for t in project.issue_types
                    ],
                )
            return self._json(
                200,
                {
                    "id": project.id,
                    "key": project.key,
                    "name": project.name,
                    "issueTypes": project.issue_types,
                },
            )
        m = re.fullmatch(r"/issue/createmeta/([^/]+)/issuetypes/([^/]+)", rest)
        if m:
            return self._createmeta(m.group(1), m.group(2), browsable, params, request.url.path)
        if rest == "/field":
            return self._json(200, self.fields)
        if rest == "/issueLinkType":
            return self._json(200, {"issueLinkTypes": self.link_types})
        if rest == "/mypermissions":
            key = params.get("projectKey", "")
            if key not in self.projects:
                return self._json(404, {"errorMessages": ["No project could be found"]})
            granted = user.access.get(key, set())
            return self._json(
                200,
                {
                    "permissions": {
                        p: {"key": p, "havePermission": p in granted}
                        for p in params.get("permissions", "").split(",")
                    }
                },
            )
        if rest in ("/search/jql", "/search") and request.method == "POST":
            return self._search(rest, json.loads(request.content or b"{}"), browsable)
        return self._json(404, {"errorMessages": ["not found"]})

    def _createmeta(
        self, key: str, type_id: str, browsable: dict[str, FakeProject], params: httpx.QueryParams, path: str
    ) -> httpx.Response:
        """Create-screen fields of one issue type: the standard ones plus the project's `required_fields`.
        Cloud (v3) pages them under "fields", Data Center (v2) under "values"."""
        if self.createmeta_down:
            return self._json(503, {"errorMessages": ["unavailable"]})
        project = browsable.get(key) or next((p for p in browsable.values() if p.id == key), None)
        itype = next((t for t in project.issue_types if t["id"] == type_id), None) if project else None
        if project is None or itype is None:
            return self._json(404, {"errorMessages": ["Issue type not found"]})

        def f(fid: str, name: str, required: bool, kind: str, default: bool = False) -> dict[str, Any]:
            return {
                "fieldId": fid,
                "key": fid,
                "name": name,
                "required": required,
                "schema": {"type": kind},
                "hasDefaultValue": default,
            }

        fields = [
            f("summary", "Summary", True, "string"),
            f("issuetype", "Issue Type", True, "issuetype"),
            f("project", "Project", True, "project"),
            f("description", "Description", False, "string"),
            f("reporter", "Reporter", True, "user", default=True),
        ]
        if itype.get("subtask"):
            fields.append(f("parent", "Parent", True, "issuelink"))
        fields += project.required_fields.get(type_id, [])
        page = self._page(fields, params)
        name = "fields" if path.startswith("/rest/api/3/") else "values"
        return self._json(200, {name: page["values"], **{k: v for k, v in page.items() if k != "values"}})

    def _with_link_ids(self, links: Any) -> Any:
        """Jira names each linked issue by id and key (INPROOM-355): the id of a known issue, else a stable
        made-up one (an issue of a project this site does not hold)."""
        ids = {i["key"]: i["id"] for p in self.projects.values() for i in p.issues}
        out = []
        for link in links or []:
            link = dict(link)
            for side in ("inwardIssue", "outwardIssue"):
                if isinstance(link.get(side), dict) and "id" not in link[side]:
                    key = link[side]["key"]
                    link[side] = {
                        "id": ids.get(key) or str(90000000 + zlib.crc32(key.encode()) % 1000000)
                    } | link[side]
            out.append(link)
        return out

    def _search(self, rest: str, body: dict[str, Any], browsable: dict[str, FakeProject]) -> httpx.Response:
        self.search_calls += 1
        if self.fail_searches_from is not None and self.search_calls >= self.fail_searches_from:
            return self._json(503, {"errorMessages": ["search unavailable"]})  # an outage mid-scan
        jql = body.get("jql", "")
        m = re.search(r'project\s*=\s*"?([A-Za-z0-9_]+)"?', jql)
        project = m and next((p for p in browsable.values() if m.group(1) in (p.key, p.id)), None)
        if not project:
            return self._json(400, {"errorMessages": ["The value in the project clause does not exist"]})
        issues = project.issues
        since = re.search(r'updated\s*>=\s*"([^"]+)"', jql)
        if since:
            issues = [i for i in issues if i["fields"]["updated"] >= since.group(1)]
        text = re.search(r'summary\s*~\s*"((?:[^"\\]|\\.)*)"', jql)  # INPROOM-330: a text search
        if text:
            words = re.sub(r"\\(.)", r"\1", text.group(1)).lower().split()
            issues = [
                i for i in issues if all(w in str(i["fields"].get("summary", "")).lower() for w in words)
            ]
        if "ORDER BY created DESC" in jql:
            issues = sorted(issues, key=lambda i: i["fields"].get("created", ""), reverse=True)
        wanted = body.get("fields") or ["*all"]
        size = int(body.get("maxResults", 50))
        if rest == "/search/jql":
            start = int(body.get("nextPageToken") or 0)
        else:
            start = int(body.get("startAt", 0))
        chunk = [
            {
                "id": i["id"],
                "key": i["key"],
                "fields": {
                    k: self._with_link_ids(v) if k == "issuelinks" else v
                    for k, v in i["fields"].items()
                    if "*all" in wanted or k in wanted
                },
            }
            for i in issues[start : start + size]
        ]
        last = start + size >= len(issues)
        if rest == "/search/jql":
            out: dict[str, Any] = {"issues": chunk, "isLast": last}
            if not last:
                out["nextPageToken"] = str(start + size)
            return self._json(200, out)
        return self._json(200, {"issues": chunk, "startAt": start, "maxResults": size, "total": len(issues)})


# ---------------------------------------------------------------- the standard site


def _type(tid: str, name: str, level: int) -> dict[str, Any]:
    return {"id": tid, "name": name, "hierarchyLevel": level, "subtask": level < 0}


def _issue(
    iid: str,
    key: str,
    itype: dict[str, Any],
    status: dict[str, Any],
    summary: str,
    *,
    parent: str | None = None,
    points: float | None = None,
    sprints: list[int] | None = None,
    acceptance: str | None = None,
    links: list[dict[str, Any]] | None = None,
    updated: str = "2026-11-20T10:00:00.000+0000",
    assignee: tuple[str, str] | None = None,
    team: str | None = None,
    security: str | None = None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "summary": summary,
        "created": "2026-01-05T09:00:00.000+0000",
        "creator": {"accountId": "acc-ada", "displayName": "Ada"},
        "reporter": {"accountId": "acc-grace", "displayName": "Grace"},
        "issuetype": {"id": itype["id"], "name": itype["name"]},
        "status": status,
        "labels": [],
        "issuelinks": links or [],
        "updated": updated,
        STORY_POINTS: points,
        SPRINT: [{"id": s, "name": f"Sprint {s}", "state": "active"} for s in (sprints or [])] or None,
        ACCEPTANCE: acceptance,
    }
    if parent:
        fields["parent"] = {"key": parent}
    if assignee:  # INPROOM-351: (account id, display name)
        fields["assignee"] = {"accountId": assignee[0], "displayName": assignee[1]}
    if team:
        fields[TEAM] = {"value": team}
    if security:
        fields["security"] = {"id": "10900", "name": security}
    return {"id": iid, "key": key, "fields": fields}


def _link(
    name: str, inward: str, outward: str, *, outward_key: str | None = None, inward_key: str | None = None
):
    link: dict[str, Any] = {"type": {"name": name, "inward": inward, "outward": outward}}
    if outward_key:
        link["outwardIssue"] = {"key": outward_key}
    if inward_key:
        link["inwardIssue"] = {"key": inward_key}
    return link


def standard() -> FakeJira:
    """ABC: full schema (epics, story points, sprints, acceptance criteria, links).
    NOEP: no epic type, no board.
    HID: exists but nobody can browse it. VALID_TOKEN can write ABC; READONLY_TOKEN can only browse."""
    fake = FakeJira()
    fake.fields = [
        {
            "id": "summary",
            "name": "Summary",
            "custom": False,
            "schema": {"type": "string", "system": "summary"},
        },
        {"id": "description", "name": "Description", "custom": False, "schema": {"type": "string"}},
        {"id": "parent", "name": "Parent", "custom": False, "schema": {"type": "issuelink"}},
        {"id": "labels", "name": "Labels", "custom": False, "schema": {"type": "array", "items": "string"}},
        {"id": "issuelinks", "name": "Linked Issues", "custom": False, "schema": {"type": "array"}},
        {
            "id": STORY_POINTS,
            "name": "Story point estimate",
            "custom": True,
            "schema": {"type": "number", "custom": "com.pyxis.greenhopper.jira:jsw-story-points"},
        },
        {
            "id": SPRINT,
            "name": "Sprint",
            "custom": True,
            "schema": {"type": "array", "items": "json", "custom": "com.pyxis.greenhopper.jira:gh-sprint"},
        },
        {
            "id": EPIC_LINK,
            "name": "Epic Link",
            "custom": True,
            "schema": {"type": "any", "custom": "com.pyxis.greenhopper.jira:gh-epic-link"},
        },
        {
            "id": ACCEPTANCE,
            "name": "Acceptance Criteria",
            "custom": True,
            "schema": {
                "type": "string",
                "custom": "com.atlassian.jira.plugin.system.customfieldtypes:textarea",
            },
        },
        {
            "id": TEAM,
            "name": "Team",
            "custom": True,
            "schema": {
                "type": "option",
                "custom": "com.atlassian.jira.plugin.system.customfieldtypes:select",
            },
        },
    ]
    fake.link_types = [
        {"id": "10000", "name": "Blocks", "inward": "is blocked by", "outward": "blocks"},
        {"id": "10003", "name": "Relates", "inward": "relates to", "outward": "relates to"},
    ]
    epic, story, task, sub, bug = (
        _type("10000", "Epic", 1),
        _type("10001", "Story", 0),
        _type("10002", "Task", 0),
        _type("10003", "Sub-task", -1),
        _type("10004", "Bug", 0),
    )
    flow = [TODO, DOING, REVIEW, DONE]
    abc = FakeProject(
        "10100",
        "ABC",
        "Acme Billing",
        [epic, story, task, sub, bug],
        {t["id"]: copy.deepcopy(flow) for t in (epic, story, task, sub)} | {bug["id"]: [*flow, VERIFIED]},
        boards=[
            {"id": 1, "name": "ABC board", "type": "scrum"},
            {"id": 2, "name": "ABC kanban", "type": "kanban"},
        ],
    )
    abc.issues = [
        _issue("20001", "ABC-1", epic, DOING, "Invoicing"),
        _issue(
            "20002",
            "ABC-2",
            story,
            DOING,
            "Create invoice",
            parent="ABC-1",
            points=5,
            sprints=[12],
            acceptance="Given a customer, when invoiced, then a PDF is produced",
            links=[_link("Blocks", "is blocked by", "blocks", outward_key="ABC-3")],
        ),
        _issue(
            "20003",
            "ABC-3",
            story,
            TODO,
            "Send invoice",
            parent="ABC-1",
            points=3,
            sprints=[12],
            links=[
                _link("Blocks", "is blocked by", "blocks", inward_key="ABC-2"),
                _link("Relates", "relates to", "relates to", outward_key="ABC-5"),
            ],
            updated="2026-11-22T09:00:00.000+0000",
        ),
        _issue("20004", "ABC-4", sub, DONE, "Template", parent="ABC-3"),
        _issue("20005", "ABC-5", bug, VERIFIED, "Rounding error", sprints=[11]),
    ]
    fake.sprints[1] = [
        {
            "id": 11,
            "name": "Sprint 11",
            "state": "closed",
            "startDate": "2026-11-01",
            "endDate": "2026-11-14",
        },
        {
            "id": 12,
            "name": "Sprint 12",
            "state": "active",
            "startDate": "2026-11-15",
            "endDate": "2026-11-28",
        },
    ]
    noep = FakeProject("10101", "NOEP", "No Epics", [task, sub], {task["id"]: flow, sub["id"]: flow})
    noep.issues = [_issue("20101", "NOEP-1", task, TODO, "Lonely task")]
    hid = FakeProject("10102", "HID", "Hidden", [task], {task["id"]: flow})
    for p in (abc, noep, hid):
        fake.projects[p.key] = p
    fake.add_user(VALID_TOKEN, EMAIL, {"ABC": ALL_PERMS, "NOEP": ALL_PERMS})
    fake.add_user(READONLY_TOKEN, "reader@acme.example", {"ABC": BROWSE_ONLY, "NOEP": BROWSE_ONLY})
    fake.add_user(DC_PAT, "dc-bot", {"ABC": BROWSE_ONLY})
    return fake


def serve(port: int) -> None:
    """Run the standard fake as a local HTTP server for browser E2E. NEVER expose it: test-only.

    Control endpoints (test-only): POST /_fake/reset, POST /_fake/access {"token","project","grant"},
    GET /_fake/health, GET /_fake/calls (every request so far: [{method, path}], INPROOM-316),
    POST /_fake/fault
    and GET /_fake/writes (INPROOM-333). POST /_fake/delete-issue {"key"} (INPROOM-342).
    POST /_fake/sprint-scenario adds the SPR sprint project (/_fake/readiness-scenario the RDY readiness one,
    INPROOM-358); POST /_fake/agile-fault
    {"path", "mode", "times"?} fails the next agile reads matching the path regex (INPROOM-353).
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    def seeded() -> FakeJira:
        fake = standard()
        legacy_project(fake)  # LEG: an existing project to migrate (INPROOM-154 E2E)
        return fake

    state = {"fake": seeded()}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, headers: dict[str, str]) -> None:
            self.send_response(status)
            for k, v in headers.items():
                if k.lower() not in ("content-length", "transfer-encoding", "connection"):
                    self.send_header(k, v)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _handle(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length) if length else b""
            if self.path.startswith("/_fake/"):
                return self._control(body)
            request = httpx.Request(
                self.command, f"http://localhost:{port}{self.path}", headers=dict(self.headers), content=body
            )
            try:
                response = state["fake"].handle(request)
            except httpx.TimeoutException:
                return self._send(504, b"", {})
            self._send(response.status_code, response.content, dict(response.headers))

        def _control(self, body: bytes) -> None:
            if self.path == "/_fake/health":
                return self._send(200, b"ok", {})
            if self.path == "/_fake/calls":
                calls = [{"method": m, "path": p} for m, p in state["fake"].calls]
                return self._send(200, json.dumps(calls).encode(), {"content-type": "application/json"})
            if self.path == "/_fake/reset":
                state["fake"] = seeded()
                return self._send(204, b"", {})
            if self.path == "/_fake/edit-issue":  # {"key", "status"?: "Done", "summary"?, "description"?}
                data = json.loads(body)
                if data.get("description"):  # INPROOM-333: a person's edit (moves `updated`)
                    text = data["description"]
                    state["fake"].edit(
                        data["key"],
                        description={
                            "type": "doc",
                            "version": 1,
                            "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
                        },
                    )
                for project in state["fake"].projects.values():
                    for issue in project.issues:
                        if issue["key"] == data["key"]:
                            if data.get("status"):
                                issue["fields"]["status"] = {"Done": DONE, "To Do": TODO}[data["status"]]
                            if data.get("summary"):
                                issue["fields"]["summary"] = data["summary"]
                return self._send(204, b"", {})
            # INPROOM-333: {"method", "path", "mode", "retry_after"?, "times"?, "after"?}
            if self.path == "/_fake/fault":
                data = json.loads(body)
                state["fake"].fault(
                    data["method"],
                    data["path"],
                    data["mode"],
                    retry_after=data.get("retry_after"),
                    times=int(data.get("times", 1)),
                    after=int(data.get("after", 0)),
                )
                return self._send(204, b"", {})
            if self.path == "/_fake/sprint-scenario":  # INPROOM-353: the SPR sprint project (idempotent)
                if "SPR" not in state["fake"].projects:
                    sprint_project(state["fake"])
                return self._send(204, b"", {})
            if self.path == "/_fake/readiness-scenario":  # INPROOM-358: the RDY project (idempotent)
                if "RDY" not in state["fake"].projects:
                    readiness_project(state["fake"])
                return self._send(204, b"", {})
            if self.path == "/_fake/agile-fault":  # INPROOM-353: {"path" regex, "mode": 403|503|timeout}
                data = json.loads(body)
                for _ in range(int(data.get("times", 1))):
                    state["fake"].agile_faults.append((data["path"], str(data["mode"])))
                return self._send(204, b"", {})
            if self.path == "/_fake/delete-issue":  # INPROOM-342: {"key"}, a person deletes it in Jira
                state["fake"].delete(json.loads(body)["key"])
                return self._send(204, b"", {})
            if self.path == "/_fake/writes":  # INPROOM-333: every applied create and update, in order
                writes = [{"method": w["method"], "key": w["key"]} for w in state["fake"].writes]
                return self._send(200, json.dumps(writes).encode(), {"content-type": "application/json"})
            if self.path == "/_fake/access":
                data = json.loads(body)
                user = state["fake"].users[data["token"]]
                if data.get("grant"):
                    user.access[data["project"]] = set(BROWSE_ONLY)
                else:
                    user.access.pop(data["project"], None)
                return self._send(204, b"", {})
            return self._send(404, b"", {})

        do_GET = do_POST = do_DELETE = do_PATCH = do_PUT = _handle

        def log_message(self, *args: Any) -> None:  # keep test output quiet
            pass

    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


def legacy_project(
    fake: FakeJira, key: str = "LEG", pid: str = "10200", epics: int = 3, stories: int = 4, subtasks: int = 2
) -> FakeProject:
    """A long-lived project to migrate (INPROOM-151): epics -> stories -> sub-tasks, plus the awkward cases a
    real migration meets: an orphan (parent not visible), an unsupported type, a link to another project.
    Size = epics * (1 + stories * (1 + subtasks)) + 3. VALID_TOKEN can browse it."""
    epic, story, sub, spike = (
        _type("10000", "Epic", 1),
        _type("10001", "Story", 0),
        _type("10003", "Sub-task", -1),
        _type("10009", "Spike", 0),
    )
    flow = [TODO, DOING, REVIEW, DONE]
    project = FakeProject(
        pid,
        key,
        f"{key} legacy",
        [epic, story, sub, spike],
        {t["id"]: flow for t in (epic, story, sub, spike)},
    )
    seq = iter(range(1, 10**7))
    ident = iter(range(int(pid) * 1000, int(pid) * 1000 + 10**6))

    def add(
        itype: dict[str, Any], summary: str, parent: dict[str, Any] | None = None, **kw: Any
    ) -> dict[str, Any]:
        n, iid = next(seq), str(next(ident))
        issue = _issue(iid, f"{key}-{n}", itype, flow[n % 4], summary, **kw)
        if parent:
            issue["fields"]["parent"] = {"id": parent["id"], "key": parent["key"]}
        project.issues.append(issue)
        return issue

    for e in range(epics):
        ep = add(epic, f"Epic {e}")
        for s_ in range(stories):
            st = add(story, f"Story {e}.{s_}", ep)
            for t in range(subtasks):
                add(sub, f"Sub-task {e}.{s_}.{t}", st)
    orphan = add(story, "Orphan story")
    orphan["fields"]["parent"] = {"id": "99999999", "key": "OLD-1"}  # parent deleted / not visible
    add(spike, "Investigate caching")  # a type outside epic / story / task / sub-task / bug
    add(story, "Linked elsewhere", links=[_link("Blocks", "is blocked by", "blocks", outward_key="OTHER-7")])
    fake.projects[key] = project
    fake.users[VALID_TOKEN].access[key] = set(ALL_PERMS)
    return project


WAITING = _status("10010", "Waiting for QA", "indeterminate")  # a team's own status (INPROOM-353)


def sprint_project(fake: FakeJira) -> FakeProject:
    """INPROOM-353: SPR, a team's sprints for the sprint board E2E.
    Board 40 (scrum): Sprint 1 closed, Sprint 2 active, Sprint 3 future. Sprint 2 has 56 SPR issues (more than
    one page): three people, unassigned work, missing points, two teams, a custom status, SPR-1 carried over
    from Sprint 1, and SPR-57 under a security level. Board 42 (scrum): Platform 1 active. Board 41 is kanban
    (no sprints). ABC-90, another project's issue, is also in Sprint 2. VALID_TOKEN can browse SPR."""
    story, task, bug = _type("10001", "Story", 0), _type("10002", "Task", 0), _type("10004", "Bug", 0)
    flow = [TODO, DOING, WAITING, REVIEW, DONE]
    project = FakeProject(
        "10300",
        "SPR",
        "Sprint team",
        [story, task, bug],
        {t["id"]: copy.deepcopy(flow) for t in (story, task, bug)},
        boards=[
            {"id": 40, "name": "SPR board", "type": "scrum"},
            {"id": 41, "name": "SPR kanban", "type": "kanban"},
            {"id": 42, "name": "SPR platform", "type": "scrum"},
        ],
    )
    people = [("acc-ada", "Ada Lovelace"), ("acc-lin", "Lin Chen"), ("acc-sam", "Sam Okafor"), None]
    points = [1, 2, 3, 5, 8, None]
    teams = ["Payments", "Platform", None]
    statuses = [TODO, DOING, WAITING, REVIEW, DONE]
    for n in range(1, 57):
        project.issues.append(
            _issue(
                str(30300 + n),
                f"SPR-{n}",
                [story, task, bug][n % 3],
                statuses[n % 5],
                f"Sprint work {n}",
                points=points[n % 6],
                sprints=[401, 402] if n == 1 else [402],
                assignee=people[n % 4],
                team=teams[n % 3],
            )
        )
    project.issues.append(
        _issue("30357", "SPR-57", story, DOING, "Staff only", points=3, sprints=[402], security="Staff")
    )
    for n in (58, 59, 60):
        project.issues.append(
            _issue(str(30300 + n), f"SPR-{n}", task, DONE, f"Shipped {n}", points=2, sprints=[401])
        )
    for n in (61, 62, 63):
        project.issues.append(_issue(str(30300 + n), f"SPR-{n}", story, TODO, f"Next {n}", sprints=[403]))
    project.issues.append(
        _issue("30364", "SPR-64", task, DOING, "Platform work", points=5, sprints=[421], assignee=people[1])
    )
    fake.sprints[40] = [
        {
            "id": 401,
            "name": "SPR Sprint 1",
            "state": "closed",
            "startDate": "2026-11-23T09:00:00.000Z",
            "endDate": "2026-12-04T17:00:00.000Z",
            "completeDate": "2026-12-04T17:30:00.000Z",
            "originBoardId": 40,
        },
        {
            "id": 402,
            "name": "SPR Sprint 2",
            "state": "active",
            "goal": "Ship invoicing",
            "startDate": "2026-12-07T09:00:00.000Z",
            "endDate": "2026-12-18T17:00:00.000Z",
            "originBoardId": 40,
        },
        {"id": 403, "name": "SPR Sprint 3", "state": "future", "originBoardId": 40},
    ]
    fake.sprints[42] = [
        {
            "id": 421,
            "name": "Platform 1",
            "state": "active",
            "startDate": "2026-12-14T09:00:00.000Z",
            "endDate": "2026-12-25T17:00:00.000Z",
            "originBoardId": 42,
        }
    ]
    fake.projects["ABC"].issues.append(
        _issue("20090", "ABC-90", _type("10002", "Task", 0), TODO, "Shared work", sprints=[402])
    )
    fake.projects["SPR"] = project
    fake.users[VALID_TOKEN].access["SPR"] = set(BROWSE_ONLY)
    return project


def _described(text: str, criteria: str | None = None) -> dict[str, Any]:
    """A Jira Cloud description (ADF), optionally with an "Acceptance criteria" heading and bullets."""
    content: list[dict[str, Any]] = [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]
    if criteria is not None:
        content.append({"type": "heading", "content": [{"type": "text", "text": "Acceptance criteria"}]})
        items = [
            {
                "type": "listItem",
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": line}]}],
            }
            for line in criteria.splitlines()
        ]
        content.append({"type": "bulletList", "content": items})
    return {"type": "doc", "version": 1, "content": content}


ABOUT = "Customers on the monthly plan receive their invoice by email as soon as the billing run completes."
GOOD_AC = (
    "Given a paid order, when the billing run completes, then the customer receives a PDF within 5 minutes"
)


def readiness_project(fake: FakeJira) -> FakeProject:
    """INPROOM-355: RDY, stories for readiness analysis. Board 50 (scrum): RDY Sprint 1 active, RDY Sprint 2
    future. In Sprint 1:
    - RDY-1 ready; RDY-13 ready, its criteria in the description;
    - RDY-2 vague criteria; RDY-3 no points; RDY-14 no criteria and a one-line description (clarification);
    - RDY-4 -> RDY-5 -> RDY-6 -> RDY-4, a cycle (review);
    - RDY-7 blocked by RDY-8, not done and in Sprint 2 (review); RDY-9 blocked by RDY-10, withheld (review);
    - RDY-11 a task and RDY-12 a bug (not analysed).
    The backlog: RDY-20..24 stories in no sprint, RDY-25 done. VALID_TOKEN can browse RDY."""
    story, task, bug = _type("10001", "Story", 0), _type("10002", "Task", 0), _type("10004", "Bug", 0)
    flow = [TODO, DOING, REVIEW, DONE]
    project = FakeProject(
        "10400",
        "RDY",
        "Readiness team",
        [story, task, bug],
        {t["id"]: copy.deepcopy(flow) for t in (story, task, bug)},
        boards=[{"id": 50, "name": "RDY board", "type": "scrum"}],
    )

    def add(n: int, summary: str, *, itype=story, status=TODO, sprints=(501,), points=3, ac=GOOD_AC, **extra):
        issue = _issue(
            str(30400 + n),
            f"RDY-{n}",
            itype,
            status,
            summary,
            points=points,
            sprints=list(sprints),
            acceptance=ac,
            updated=f"2026-12-{1 + n % 14:02d}T10:00:00.000+0000",  # before the fake clock (16 Dec)
            **extra,
        )
        issue["fields"]["description"] = _described(ABOUT)
        project.issues.append(issue)
        return issue

    block = lambda **k: _link("Blocks", "is blocked by", "blocks", **k)  # noqa: E731
    add(1, "Email the invoice")
    add(2, "Fast invoice page", ac="The page is fast and easy to use")
    add(3, "Invoice reminders", points=None)
    add(4, "Cycle A", links=[block(outward_key="RDY-5")])
    add(5, "Cycle B", links=[block(outward_key="RDY-6")])
    add(6, "Cycle C", links=[block(outward_key="RDY-4")])
    add(7, "Needs the ledger", links=[block(inward_key="RDY-8")])
    add(8, "Ledger export", sprints=(502,))
    add(9, "Needs the secret", links=[block(inward_key="RDY-10")])
    add(10, "Secret work", security="Staff")
    add(11, "A task", itype=task)
    add(12, "A bug", itype=bug)
    thirteen = add(13, "Criteria in the description", ac=None)
    thirteen["fields"]["description"] = _described(
        ABOUT, "Given a refund, when issued, then a credit note is sent"
    )
    fourteen = add(14, "Thin story", ac=None)
    fourteen["fields"]["description"] = _described("Do invoices")
    for n in range(20, 25):
        add(n, f"Backlog story {n}", sprints=())
    add(25, "Done backlog story", sprints=(), status=DONE)
    fake.sprints[50] = [
        {
            "id": 501,
            "name": "RDY Sprint 1",
            "state": "active",
            "startDate": "2026-12-21T09:00:00.000Z",
            "endDate": "2027-01-01T17:00:00.000Z",
            "originBoardId": 50,
        },
        {"id": 502, "name": "RDY Sprint 2", "state": "future", "originBoardId": 50},
    ]
    fake.projects["RDY"] = project
    fake.users[VALID_TOKEN].access["RDY"] = set(BROWSE_ONLY)
    return project


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Fake Jira API for local E2E tests")
    parser.add_argument("--port", type=int, default=18091)
    serve(parser.parse_args().port)
