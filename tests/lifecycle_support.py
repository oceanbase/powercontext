# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Loopback HTTP peer for lifecycle and copy-installed Python hook tests."""

from __future__ import annotations

import io
import json
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from email.message import Message
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import ModuleType
from typing import Any

import pytest

RESOLVE = "/v1/scope-bindings/resolve"
BIND = "/v1/scope-bindings"
CLEAR = "/v1/scope-bindings/clear"
BOOTSTRAP = "/v1/context/bootstrap"
RECEIPTS = "/v1/context/bootstrap/receipts"
PREPARE = "/v1/context/prepare"
CAPTURE = "/v1/sources/content"
FLUSH = "/v1/memory/flush"


@dataclass
class Request:
    method: str
    path: str
    body: dict[str, Any]
    headers: Message


@dataclass
class Reply:
    status: int
    body: object
    truncated: str | None = None
    location: str | None = None
    drip: bool = False


class LifecycleServer:
    def __init__(self, url: str) -> None:
        self.url = url
        self.requests: list[Request] = []
        self.routes: dict[str, Reply | Callable[[Request], Reply] | None] = {
            RESOLVE: Reply(200, {"scope_id": "scope:test"}),
            BIND: Reply(200, {"scope_id": "scope:test"}),
            BOOTSTRAP: Reply(200, ready_bootstrap()),
            RECEIPTS: Reply(200, {"receipt_id": "bcr_test", "state": "injected"}),
            PREPARE: Reply(200, prepared()),
            CAPTURE: Reply(202, {"position": 1}),
        }

    def bodies(self, path: str) -> list[dict[str, Any]]:
        return [request.body for request in self.requests if request.path == path]


@contextmanager
def serve(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def lifecycle_server() -> Iterator[LifecycleServer]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            request = Request(self.command, self.path, json.loads(raw) if raw else {}, self.headers)
            peer.requests.append(request)
            route = peer.routes.get(self.path, Reply(404, {}))
            if route is None:
                return
            reply = route if isinstance(route, Reply) else route(request)
            body = reply.body if isinstance(reply.body, bytes) else json.dumps(reply.body).encode()
            self.send_response(reply.status)
            self.send_header("Content-Type", "application/json")
            if reply.location:
                self.send_header("Location", reply.location)
            if reply.truncated == "chunked":
                self.send_header("Transfer-Encoding", "chunked")
                # A trickling chunk extension must respect the same absolute deadline as the body.
                body = b"1" + b";" * 100 if reply.drip else b"%x\r\n" % (len(body) + 32) + body
            else:
                self.send_header("Content-Length", str(len(body) + (32 if reply.truncated else 0)))
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                if reply.drip:
                    for byte in body:
                        self.wfile.write(bytes([byte]))
                        time.sleep(0.02)
                else:
                    self.wfile.write(body)

        do_PUT = do_POST
        do_GET = do_POST

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with serve(Handler) as url:
        peer = LifecycleServer(url)
        yield peer


def run_hook(module: ModuleType, payload: object) -> tuple[str, str]:
    """Feed the host's UTF-8 bytes even on a machine with a different text encoding."""
    stdin = io.TextIOWrapper(io.BytesIO(json.dumps(payload, ensure_ascii=False).encode()), encoding="cp1252")
    output, errors = io.StringIO(), io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "stdin", stdin)
        patch.setattr(sys, "stdout", output)
        patch.setattr(sys, "stderr", errors)
        assert module.main() == 0
    return output.getvalue(), errors.getvalue()


def prepared(content: str | None = "prepared context", *, status: str = "ready") -> dict[str, object]:
    return {
        "schema": "powercontext.prepared-context.v1",
        "status": status,
        "content": content,
        "content_bytes": 0 if content is None else len(content.encode("utf-8")),
    }


def ready_bootstrap(content: str = "curated bootstrap context") -> dict[str, object]:
    return {
        "schema": "powercontext.bootstrap-context.v1",
        "status": "ready",
        "reason": None,
        "profile": "powercontext.scope-bootstrap.v1",
        "content": content,
        "content_bytes": len(content.encode()),
        "package_digest": "sha256:" + sha256(content.encode()).hexdigest(),
        "items": [
            {
                "kind": "atomic-memory",
                "scope_id": "scope:test",
                "artifact": {"family": "atomic-memory", "artifact_id": "memory", "revision": 3},
                "content_digest": "sha256:" + "a" * 64,
                "truncated": False,
            }
        ],
        "truncated": False,
        "receipt": {"receipt_id": "bcr_test", "state": "pending"},
    }


def skipped_bootstrap(reason: str = "disabled") -> dict[str, object]:
    return {
        "schema": "powercontext.bootstrap-context.v1",
        "status": "skipped",
        "reason": reason,
        "profile": "powercontext.scope-bootstrap.v1",
        "content": None,
        "content_bytes": 0,
        "package_digest": None,
        "items": [],
        "truncated": False,
        "receipt": {"receipt_id": "bcr_skipped", "state": "skipped"},
    }


def empty_bootstrap() -> dict[str, object]:
    value = skipped_bootstrap("no_eligible_context")
    value["status"] = "empty"
    return value


def already_delivered_bootstrap() -> dict[str, object]:
    value = skipped_bootstrap("already_delivered")
    value["receipt"] = {"receipt_id": "bcr_test", "state": "injected"}
    return value
