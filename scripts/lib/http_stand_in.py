# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""A loopback HTTP server that answers what a test plans, for download tests.

    with StandIn([504, 504], body=b"payload") as server:
        fetch(server.url("yuv/a.yuv"))      # 504, 504, then 200 with the body
        assert server.requests == ["/yuv/a.yuv"] * 3

Every GET or HEAD takes the next planned status; with the plan used up it
answers 200. A HEAD carries no body. A path in `redirects` answers 302 to its
target instead.
A 200 carries `bodies[path]` when the path has an entry, else `body`. With
`unlisted_status` set, a path without a `bodies` entry answers that status
instead once the plan is used up (a repository that lacks a file answers 404).
Standard library only; the server listens on 127.0.0.1 and an ephemeral port.
"""

from __future__ import annotations

import http.server
import threading
import time
from collections.abc import Iterable, Mapping
from types import TracebackType

ERROR_BODY = b"stand-in error\n"
OK = 200
FOUND = 302


class StandIn:
    """Serve planned statuses in order; record the path of every request."""

    def __init__(
        self,
        statuses: Iterable[int] = (),
        body: bytes = b"",
        bodies: Mapping[str, bytes] | None = None,
        unlisted_status: int = OK,
        trickle_s: float = 0.0,
        redirects: Mapping[str, str] | None = None,
    ) -> None:
        self.statuses = list(statuses)
        self.body = body
        self.bodies = dict(bodies or {})
        self.unlisted_status = unlisted_status
        self.trickle_s = trickle_s
        self.redirects = dict(redirects or {})
        self.requests: list[str] = []
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        stand_in = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # the name http.server dispatches on
                stand_in.answer(self, send_body=True)

            def do_HEAD(self) -> None:  # the name http.server dispatches on
                stand_in.answer(self, send_body=False)

            def log_message(self, format: str, *args: object) -> None:
                return

        return Handler

    def answer(self, request: http.server.BaseHTTPRequestHandler, send_body: bool) -> None:
        """Record one request and send what the plan says."""
        path = request.path
        self.requests.append(path)
        if path in self.redirects:
            request.send_response(FOUND)
            request.send_header("Location", self.redirects[path])
            request.send_header("Content-Length", "0")
            request.end_headers()
            return
        status = self.statuses.pop(0) if self.statuses else self.settled(path)
        content = self.bodies.get(path, self.body) if status == OK else ERROR_BODY
        request.send_response(status)
        request.send_header("Content-Length", str(len(content)))
        request.end_headers()
        if send_body:
            self._send(request, content, slow=self.trickle_s > 0 and status == OK)

    def _send(
        self, request: http.server.BaseHTTPRequestHandler, content: bytes, slow: bool
    ) -> None:
        """Write the body in pieces, with a pause after each, when `slow`."""
        if not slow:
            request.wfile.write(content)
            return
        for offset in range(0, len(content), 256):
            request.wfile.write(content[offset : offset + 256])
            request.wfile.flush()
            time.sleep(self.trickle_s)

    def settled(self, path: str) -> int:
        """Status once the plan is used up: 200 for a listed path, else `unlisted_status`."""
        return OK if path in self.bodies else self.unlisted_status

    @property
    def base(self) -> str:
        """`http://127.0.0.1:<port>`, without a trailing slash."""
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def url(self, path: str) -> str:
        return f"{self.base}/{path.lstrip('/')}"

    def __enter__(self) -> StandIn:
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
