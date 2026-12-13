"""A fake clamd on a real socket (INPROOM-305): speaks enough `zINSTREAM` to test the scanner. Test-only.

Files containing the EICAR test string are "infected". `mode` switches behaviour: "ok" (default), "down"
(the connection is closed without an answer), "slow" (answers after `delay` seconds), "limit" (clamd's size
limit error) and "garbage" (an unexpected reply). Every scanned stream's length is kept in `scanned`.
"""

import socketserver
import struct
import threading
import time

EICAR = rb"X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


class FakeClamd:
    def __init__(self):
        self.mode, self.delay, self.scanned, fake = "ok", 0.0, [], self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                conn = self.request
                if fake.mode == "down":
                    return
                command = b""
                while not command.endswith(b"\0"):
                    got = conn.recv(1)
                    if not got:
                        return
                    command += got
                data = b""
                while True:
                    size = struct.unpack(">I", _exact(conn, 4))[0]
                    if size == 0:
                        break
                    data += _exact(conn, size)
                fake.scanned.append(len(data))
                if fake.mode == "slow":
                    time.sleep(fake.delay)
                reply = {
                    "limit": b"INSTREAM size limit exceeded. ERROR\0",
                    "garbage": b"something else\0",
                }.get(fake.mode)
                if reply is None:
                    reply = b"stream: Eicar-Test-Signature FOUND\0" if EICAR in data else b"stream: OK\0"
                try:
                    conn.sendall(reply)
                except OSError:
                    pass

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.address = f"127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


def _exact(conn, n: int) -> bytes:
    out = b""
    while len(out) < n:
        got = conn.recv(n - len(out))
        if not got:
            raise ConnectionError("closed")
        out += got
    return out
