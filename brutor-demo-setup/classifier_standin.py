# Copyright 2026 Brutor AI Ltd.
# SPDX-License-Identifier: Apache-2.0

"""Stand-in for the customer's classifier endpoint (`classifier.lending.example`).

The customer's ACS manifest declares its `pii` annotator with an endpoint. Brutor never calls
it: the annotator is served by the Brutor guardrail config the operator binds to it. This
process listens where that name resolves (a network alias of the demo's compose service) and
counts every connection that arrives on ports 80 and 443, whatever it says; `verify.py --acs`
reads the count and requires it to be 0.

    GET :8080/health   {"ok": true}
    GET :8080/count    {"requests": <connections accepted on 80 and 443>}
"""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN_PORTS = (80, 443)
CONTROL_PORT = 8080

_lock = threading.Lock()
_count = 0


def requests_seen() -> int:
    with _lock:
        return _count


def _listen(port: int) -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", port))
    server.listen(16)
    while True:
        connection, _ = server.accept()
        global _count
        with _lock:
            _count += 1
        connection.close()  # a connection is the request: nothing is answered


class Control(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        if self.path == "/health":
            body = {"ok": True}
        elif self.path == "/count":
            body = {"requests": requests_seen()}
        else:
            self.send_error(404)
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


def main() -> None:
    for port in LISTEN_PORTS:
        threading.Thread(target=_listen, args=(port,), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", CONTROL_PORT), Control).serve_forever()


if __name__ == "__main__":
    main()
