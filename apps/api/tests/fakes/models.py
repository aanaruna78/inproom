"""Fake model servers on real sockets (INPROOM-235): the same scenarios in two wire formats. Test-only."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeModelServer:
    """`script` is a list of scenarios, played in order; the last one repeats."""

    KEY = "sk-canary-" + "k" * 30

    def __init__(self, port: int = 0):
        self.script, self.requests, fake = [{}], [], self
        self.models, self.accepts = None, None  # reply to GET /models; None: the server has no such list

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append((self.path, dict(self.headers), body))
                scenario = fake.script[0] if len(fake.script) == 1 else fake.script.pop(0)
                try:
                    fake.reply(self, scenario, body)
                except OSError:
                    pass  # the client gave up

            def do_GET(self):  # noqa: N802 - the model list (INPROOM-240), or a followed redirect
                if self.path == "/_fake/health":  # INPROOM-307: the E2E server's readiness probe
                    fake.reply(self, {"raw": b'{"ok": true}'}, {})
                    return
                fake.requests.append((self.path, dict(self.headers), None))
                if fake.models is None or not self.path.endswith("/models"):
                    self.send_error(404)
                    return
                try:
                    scenario = dict(fake.models)
                    if fake.accepts and not fake.accepts(dict(self.headers)):
                        scenario = {"status": 401, "raw": b"bad key"}
                    fake.reply(self, {"raw": b"{}"} | scenario, {"model": "m"})
                except OSError:
                    pass

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._server.daemon_threads = True
        self.origin = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def reply(self, h, s, body):
        if s.get("drop"):
            h.close_connection = True
            h.connection.close()
            return
        time.sleep(s.get("sleep", 0))
        if callable(s.get("text")):
            s = s | {"text": s["text"](body)}
        status, headers = s.get("status", 200), dict(s.get("headers", {}))
        if "raw" in s:
            data = s["raw"]
        elif status == 200:
            data = json.dumps(self.success(s, body)).encode()
            headers.setdefault(self.REQUEST_ID, "req-fake-1")
        else:
            data = json.dumps(self.error(s)).encode()
        if s.get("drip_headers"):
            for c in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"x" * 10_000:
                h.wfile.write(bytes([c]))
                h.wfile.flush()
                time.sleep(s["drip_headers"])
        h.send_response(status)
        for k, v in headers.items():
            h.send_header(k, v)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        if s.get("drip"):
            for i in range(len(data)):
                h.wfile.write(data[i : i + 1])
                h.wfile.flush()
                time.sleep(s["drip"])
        else:
            h.wfile.write(data)


class FakeOpenAI(FakeModelServer):
    ADAPTER, PATH, REQUEST_ID = "openai-compatible", "/v1/chat/completions", "x-request-id"
    UNFINISHED = {"finish_reason": "tool_calls"}

    def success(self, s, body):
        finish = {"stop": "stop", "length": "length", "refusal": "stop"}[s.get("finish", "stop")]
        refused = s.get("finish") == "refusal"
        message = {"role": "assistant", "content": None if refused else s.get("text", "{}")}
        message["refusal"] = "I cannot help with that" if refused else None
        data = {
            "id": "chatcmpl-1",
            "model": body["model"] + "-2026",
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        }
        if s.get("usage", True):
            data["usage"] = {
                "prompt_tokens": 120,
                "completion_tokens": 30,
                "prompt_tokens_details": {"cached_tokens": 100},
                "completion_tokens_details": {"reasoning_tokens": 10},
            }
        data["choices"][0] |= s.get("choice", {})
        return data | s.get("top", {})

    def error(self, s):
        code = {"spend": "insufficient_quota", "context": "context_length_exceeded"}.get(s.get("error"))
        return {"error": {"message": f"echo of the prompt and {self.KEY}", "code": code, "type": "x"}}

    def sent_system(self, body):
        return "\n\n".join(m["content"] for m in body["messages"] if m["role"] == "system")

    def sent_schema(self, body):
        return body.get("response_format", {}).get("json_schema", {}).get("schema")

    def authorized(self, headers):
        return headers.get("Authorization") == f"Bearer {self.KEY}"


class FakeAnthropic(FakeModelServer):
    ADAPTER, PATH, REQUEST_ID = "anthropic", "/v1/messages", "request-id"
    UNFINISHED = {"stop_reason": "tool_use"}

    def success(self, s, body):
        data = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": body["model"] + "-2026",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "x"},
                {"type": "text", "text": s.get("text", "{}")},
            ],
            "stop_reason": {"stop": "end_turn", "length": "max_tokens", "refusal": "refusal"}[
                s.get("finish", "stop")
            ],
        }
        if s.get("usage", True):
            data["usage"] = {
                "input_tokens": 15,
                "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 5,
                "output_tokens": 30,
            }
        return data | s.get("choice", {}) | s.get("top", {})

    def error(self, s):
        details = {"error_code": "enforced_spend_limit_reached"} if s.get("error") == "spend" else None
        kind = "request_too_large" if s.get("error") == "context" else "invalid_request_error"
        message = f"echo of the prompt and {self.KEY}"
        return {"type": "error", "error": {"type": kind, "message": message, "details": details}}

    def sent_system(self, body):
        assert not any(m["role"] == "system" for m in body["messages"])
        return body.get("system", "")

    def sent_schema(self, body):
        return body.get("output_config", {}).get("format", {}).get("schema")

    def authorized(self, headers):
        return headers.get("x-api-key") == self.KEY and headers.get("anthropic-version") == "2026-10-21"


class FakeEmbeddings(FakeModelServer):
    """An OpenAI-compatible embeddings endpoint (INPROOM-266). Its vectors are the built-in embedder's, so
    semantic search still finds what it should."""

    ADAPTER, PATH, REQUEST_ID = "openai-compatible", "/v1/embeddings", "x-request-id"
    KEY = "sk-canary-embed-deployment-0001"

    def success(self, s, body):
        from app.content.embeddings import LocalEmbedder

        vectors = LocalEmbedder().embed(body["input"])
        return {"data": [{"index": i, "embedding": v} for i, v in enumerate(vectors)]}

    def error(self, s):
        return {"error": {"message": "rejected", "type": "x"}}

    def sent(self):
        """(key, texts) of every embeddings request, in order."""
        return [
            (headers.get("Authorization", "").removeprefix("Bearer "), body["input"])
            for path, headers, body in self.requests
            if path.endswith("/embeddings")
        ]


def requirements_responder(body) -> str:
    """INPROOM-307: answers requirements.analyze@1 like a careful model: one requirement per evidence item
    (the first 12), citing it, and an open question when there is only one. Anything else gets an empty
    answer of the task's shape."""
    user = [m for m in body.get("messages", []) if m.get("role") == "user"]
    try:
        items = json.loads(user[-1]["content"])["evidence"] if user else []
    except (ValueError, KeyError, TypeError):
        items = []
    reqs = [
        {
            "text": " ".join(i["text"].split())[:300],
            "kind": "functional",
            "confidence": "high" if len(i["text"]) > 40 else "medium",
            "cites": [i["id"]],
        }
        for i in items[:12]
    ]
    question = {"kind": "open_question", "detail": "Who uses it, and what must it show?"}
    findings = [question | {"cites": [items[0]["id"]]}] if len(items) == 1 else []
    return json.dumps({"requirements": reqs, "findings": findings})


def _user_json(body) -> dict:
    user = [m for m in body.get("messages", []) if m.get("role") == "user"]
    try:
        return json.loads(user[-1]["content"]) if user else {}
    except (ValueError, KeyError, TypeError):
        return {}


def _system(body) -> str:
    return next((m["content"] for m in body.get("messages", []) if m.get("role") == "system"), "")


def _item(text: str, cites: list[int]) -> dict:
    return {"text": text[:2000], "cites": cites, "assumption": not cites}


def breakdown_responder(body) -> str:
    """INPROOM-314: answers breakdown.outline@1 (one Epic; one Story per requirement, citing it) and
    breakdown.detail@1 (a complete specification citing every evidence item, an open question when the only
    evidence is the author's own line, and three children when asked for). Deterministic."""
    data = _user_json(body)
    if _system(body).startswith("You break approved"):
        reqs = data.get("requirements", [])[:12]
        stories = [
            {"title": f"Deliver: {' '.join(r['text'].split()[:8])}", "summary": r["text"], "cites": [r["id"]]}
            for r in reqs
        ]
        epic = {
            "title": "Core capability",
            "summary": "Everything the approved requirements ask for",
            "cites": [r["id"] for r in reqs],
            "stories": stories,
        }
        return json.dumps({"epics": [epic] if stories else [], "uncovered": []})
    node, ev = data.get("node", {}), data.get("evidence", [])
    ids = [e["id"] for e in ev]
    first = ev[0]["text"] if ev else node.get("title", "")
    fields = {
        "description": f"{node.get('title', '')}: {first}"[:2000],
        "user_problem": f"Users need: {first}"[:2000],
        "implementation_plan": [_item(f"Implement: {e['text']}", [e["id"]]) for e in ev],
        "expected_results": [_item(f"Done when: {e['text']}", [e["id"]]) for e in ev],
        "acceptance_criteria": [
            _item(f"Given a user, when they use it, then {e['text']}", [e["id"]]) for e in ev
        ],
        "tests": {
            "positive": [_item(f"Works: {e['text']}", [e["id"]]) for e in ev],
            "negative": [_item("Refuses a request without permission", [])],
        },
        "confidence": "medium",
    }
    if node.get("kind") == "subtask":
        fields["done_criteria"] = [_item(f"Done: {first}", ids[:1])]
    if ids == [0]:
        fields["open_questions"] = [_item("Who uses it, and what exactly must it do?", [])]
    if node.get("kind") == "epic":
        fields["goal"] = f"Deliver {node.get('title', '')}"[:4000]
    jira = {f["id"]: "Default" for f in data.get("required_jira_fields", [])}
    if jira:
        fields["jira_fields"] = jira
    kind = data.get("child_kind")
    children = (
        [
            {
                "title": f"{node.get('title', '')} part {k}"[:300],
                "summary": f"Part {k} of {first}"[:2000],
                "cites": ids[:1],
                **({"done_criteria": [_item(f"Part {k} works", ids[:1])]} if kind == "subtask" else {}),
            }
            for k in (1, 2, 3)
        ]
        if kind
        else []
    )
    return json.dumps({"fields": fields, "children": children})


def match_responder(body) -> str:
    """INPROOM-315: answers breakdown.match@1. Per item: one candidate with the same title is `reuse`; two or
    more are `conflict`; a candidate sharing at least half the title's words is `update` (description);
    otherwise `create`. A title with "[conflict]" is a conflict with the first candidate. Deterministic."""
    from app.breakdown.match import norm, overlap

    out = []
    for item in _user_json(body).get("items", []):
        cands = item.get("candidates", [])
        same = [c for c in cands if norm(c["summary"]) == norm(item["title"])]
        near = sorted(cands, key=lambda c: -overlap(item["title"], c["summary"]))
        if "[conflict]" in item["title"] and cands:
            answer = {"classification": "conflict", "candidate": cands[0]["id"]}
        elif len(same) == 1:
            answer = {"classification": "reuse", "candidate": same[0]["id"]}
        elif same:
            answer = {"classification": "conflict", "candidate": same[0]["id"]}
        elif near and overlap(item["title"], near[0]["summary"]) >= 0.5:
            answer = {"classification": "update", "candidate": near[0]["id"], "differences": ["description"]}
        else:
            answer = {"classification": "create", "candidate": None}
        cited = [answer["candidate"]] if answer["candidate"] else []
        out.append({"item": item["id"], "reasons": [{"text": "compared titles", "cites": cited}]} | answer)
    return json.dumps({"matches": out})


def readiness_responder(body) -> str:
    """INPROOM-356: answers stories.readiness@1. A document saying "never" or "not allowed" that shares a
    word of five letters or more with a story item conflicts with it; a story item naming "TBD" lacks
    context; one naming an issue key that is not in the evidence, or "migration", is a possible dependency.
    Deterministic."""
    import re

    ev = _user_json(body).get("evidence", [])
    stories = [e for e in ev if e["source"] == "story"]
    docs = [e for e in ev if e["source"] == "document"]
    keys = {e["heading"].split()[0] for e in ev}

    def words(text):
        return {w for w in re.findall(r"[a-z]{5,}", text.lower())}

    out = []
    for d in docs:
        if not re.search(r"\bnever\b|not allowed", d["text"], re.IGNORECASE):
            continue
        for st in stories:
            if words(st["text"]) & words(d["text"]):
                detail = f"The story says {st['text'][:80]!r}, but {d['heading']} says {d['text'][:80]!r}"
                out.append({"kind": "conflict", "detail": detail, "cites": [st["id"], d["id"]]})
                break
    for st in stories:
        if "TBD" in st["text"]:
            gap = "The story leaves a value TBD"
            out.append({"kind": "missing_context", "detail": gap, "cites": [st["id"]]})
        named = set(re.findall(r"\b[A-Z][A-Z0-9]+-\d+\b", st["text"])) - keys
        if named or "migration" in st["text"].lower():
            what = ", ".join(sorted(named)) or "a migration"
            out.append(
                {"kind": "possible_dependency", "detail": f"The story needs {what}", "cites": [st["id"]]}
            )
    return json.dumps({"findings": out})


def responder(body) -> str:
    """Every task the E2E stack uses: requirements.analyze@1, the breakdown tasks and stories.readiness@1."""
    if _system(body).startswith("You check whether one Jira story"):
        return readiness_responder(body)
    if _system(body).startswith(("You break approved", "You turn one Jira work item")):
        return breakdown_responder(body)
    if _system(body).startswith("You compare proposed Jira"):
        return match_responder(body)
    return requirements_responder(body)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Fake OpenAI-compatible model for local E2E tests")
    parser.add_argument("--port", type=int, default=18093)
    parser.add_argument("--requirements", action="store_true", help="answer requirements.analyze@1")
    args = parser.parse_args()
    server = FakeOpenAI(args.port)
    if args.requirements:
        server.script = [{"text": responder}]
    print(f"fake model on {server.origin}", flush=True)
    threading.Event().wait()
