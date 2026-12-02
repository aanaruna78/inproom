"""Recording loopback proxy for server-side settings reads; never records credentials or bodies."""
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

state = {"target": "", "mode": "", "gets": 0, "puts": 0}
lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def request_body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks = []
            while True:
                size = int(self.rfile.readline().strip().split(b";", 1)[0], 16)
                if not size:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return b"".join(chunks)
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
        size = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(size) if size else None

    def do_PUT(self):
        if self.path == "/_qa/control":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            with lock:
                state.update(target=body["target"], mode=body["mode"], gets=0, puts=0)
            self.reply(200, b"{}")
            return
        self.forward()

    def do_GET(self):
        if self.path == "/_qa/status":
            with lock:
                body = json.dumps(state).encode()
            self.reply(200, body)
            return
        self.forward()

    def do_POST(self):
        self.forward()

    def do_DELETE(self):
        self.forward()

    def forward(self):
        mode = ""
        with lock:
            if self.path == state["target"]:
                if self.command == "GET":
                    state["gets"] += 1
                    mode = state["mode"]
                    state["mode"] = ""
                elif self.command == "PUT":
                    state["puts"] += 1
        if mode:
            body = b"" if mode == "empty" else json.dumps({
                "status": 500, "code": "QA_SETTINGS_READ_FAILED", "title": "QA read failure",
                "detail": "Current settings unavailable", "trace_id": "qa253-read-failed",
            }).encode()
            self.reply(500, body)
            return
        body = self.request_body()
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("host", "connection", "content-length", "transfer-encoding")}
        req = urllib.request.Request("http://localhost:8000" + self.path, data=body,
                                     headers=headers, method=self.command)
        try:
            response = urllib.request.urlopen(req, timeout=20)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            self.send_response(response.status)
            payload = response.read()
            for key, value in response.headers.items():
                if key.lower() not in ("content-length", "connection", "transfer-encoding", "server", "date"):
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 18095), Handler).serve_forever()
