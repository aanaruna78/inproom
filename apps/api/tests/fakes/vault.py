"""A fake Vault Transit engine on a real socket (INPROOM-239). Test-only: real AES-GCM, versioned keys."""

import base64
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class FakeVault:
    TOKEN = "hvs.canary-kms-token"

    def __init__(self):
        self.keys = {"inproom": [os.urandom(32)]}
        self.fault, self.calls, fake = {}, [], self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):  # noqa: N802 - a followed redirect would arrive here
                fake.calls.append(("GET", self.path))
                self.send_error(404)

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                try:
                    fake.handle(self, body)
                except OSError:
                    pass  # the client gave up

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.origin = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def rotate(self, name="inproom"):
        self.keys[name].append(os.urandom(32))

    def handle(self, h, body):
        if not h.path.startswith("/v1/transit/"):  # a followed redirect arrives here
            self.calls.append(("POST", h.path))
            return self.reply(h, 200, {"data": {}})
        _, _, _, operation, name = h.path.split("/")
        self.calls.append((operation, name))
        f = self.fault if self.fault.get("on", operation) == operation else {}
        time.sleep(f.get("sleep", 0))
        token = h.headers.get("X-Vault-Token")
        if f.get("drop"):
            h.close_connection = True
            h.connection.close()
            return
        if f.get("status"):
            if f.get("body"):
                return self.reply(h, f["status"], f["body"])
            echo = {"errors": [f"echo {token} {json.dumps(body)}"]}
            return self.reply(h, f["status"], echo, f.get("headers"))
        if "raw" in f:
            return self.reply(h, 200, f["raw"])
        if token != self.TOKEN:
            return self.reply(h, 403, {"errors": ["permission denied"]})
        try:
            if operation == "encrypt":
                data = {"ciphertext": self.encrypt(name, base64.b64decode(body["plaintext"]))}
            elif operation == "decrypt":
                plain = self.decrypt(name, body["ciphertext"])
                data = {"plaintext": base64.b64encode(plain).decode()}
            else:
                data = {"ciphertext": self.encrypt(name, self.decrypt(name, body["ciphertext"]))}
        except (InvalidTag, ValueError, IndexError, KeyError):
            return self.reply(h, 400, {"errors": ["invalid ciphertext"]})
        return self.reply(h, 200, {"data": data})

    def reply(self, h, status, body, headers=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        h.send_response(status)
        for k, v in (headers or {}).items():
            h.send_header(k, v)
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    def encrypt(self, name, plain):
        versions, nonce = self.keys[name], os.urandom(12)
        blob = nonce + AESGCM(versions[-1]).encrypt(nonce, plain, None)
        return f"vault:v{len(versions)}:{base64.b64encode(blob).decode()}"

    def decrypt(self, name, token):
        _, version, raw = token.split(":")
        blob = base64.b64decode(raw)
        return AESGCM(self.keys[name][int(version[1:]) - 1]).decrypt(blob[:12], blob[12:], None)
