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

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, cast
from urllib.error import HTTPError

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[2] / "integrations" / "codex" / "plugins" / "powercontext"


def _stats(reduction: int) -> dict[str, object]:
    return {
        "recall": {
            "totals": {
                "preparations": 5,
                "ready_preparations": 4,
                "comparable_preparations": 3,
                "baseline_tokens": 3_000,
                "recalled_tokens": 1_800,
                "token_reduction": reduction,
            }
        }
    }


@contextmanager
def _serve(handler: type[BaseHTTPRequestHandler]) -> Generator[str, None, None]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=1)
        server.server_close()


@contextmanager
def _unavailable_server() -> Generator[str, None, None]:
    # Reserve the port without listening so concurrent tests cannot replace a
    # connection refusal with an unrelated HTTP response between invocations.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserved:
        reserved.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{reserved.getsockname()[1]}"


def test_unavailable_server_cannot_be_replaced_by_another_listener() -> None:
    with _unavailable_server() as server_url, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as competitor:
        port = int(server_url.rsplit(":", 1)[1])
        with pytest.raises(OSError):
            competitor.bind(("127.0.0.1", port))


def _settings(module: ModuleType, server_url: str, **overrides: object) -> Any:
    settings = module.CodexPluginSettings(**overrides)
    object.__setattr__(settings, "server_url", server_url)
    return settings


def _run_main(
    module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    payload: str | None = None,
) -> io.StringIO:
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            payload
            if payload is not None
            else json.dumps({
                "hook_event_name": "Stop",
                "cwd": "/workspace/project",
                "session_id": "session-1",
            })
        ),
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    assert module.main(settings) == 0
    return output


def _diagnostics(output: io.StringIO) -> list[dict[str, object]]:
    value = json.loads(output.getvalue())
    return [json.loads(line) for line in value["systemMessage"].splitlines()]


@dataclass
class _Clock:
    now: float = 0.0

    def __call__(self) -> float:
        return self.now


class _DripSocket:
    """Feed the real HTTP parser one byte per receive without wall-clock sleeps."""

    def __init__(self, data: bytes, clock: _Clock) -> None:
        self.data = io.BytesIO(data)
        self.clock = clock
        self.delay = 0.0
        self.timeout: float | None = None

    def makefile(self, mode: Literal["rb"]) -> io.BufferedReader:
        return io.BufferedReader(socket.SocketIO(cast("socket.socket", self), mode))

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout

    def recv_into(self, buffer: Any) -> int:
        if self.timeout is not None and self.timeout < self.delay:
            self.clock.now += self.timeout
            raise TimeoutError
        self.clock.now += self.delay
        data = self.data.read(1)
        buffer[: len(data)] = data
        return len(data)

    def _decref_socketios(self) -> None:
        pass


def _response(
    clock: _Clock, body: bytes, *, status: int = 200, chunked: bool = False
) -> tuple[HTTPResponse, _DripSocket]:
    framing = "Transfer-Encoding: chunked" if chunked else f"Content-Length: {len(body)}"
    headers = f"HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\n{framing}\r\n\r\n".encode()
    sock = _DripSocket(headers + body, clock)
    response = HTTPResponse(cast("socket.socket", sock))
    response.begin()
    return response, sock


@pytest.fixture
def budget_clock(token_savings_module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    scope_binding = sys.modules[token_savings_module.resolve_scope_id.__module__]
    reader = sys.modules[token_savings_module._read_response.__module__]
    transport = sys.modules[reader.bind_response_deadline.__module__]
    for module in (token_savings_module, scope_binding, reader, transport):
        monkeypatch.setattr(module, "monotonic", clock)
    return clock


def test_formats_two_windows_with_honest_signed_wording(token_savings_module: ModuleType) -> None:
    assert token_savings_module.format_message(_stats(1_200), _stats(-250)) == (
        "PowerContext · saved 1.2k today · cost 250 in 30d"
    )
    assert token_savings_module.format_message(_stats(0), _stats(0)) == (
        "PowerContext · saved 0 today · saved 0 in 30d"
    )
    assert token_savings_module.compact_tokens(12_500) == "13k"
    assert token_savings_module.compact_tokens(1_250) == "1.3k"


def test_stop_reports_savings_from_the_contract_stats_endpoint(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            requests.append({"path": self.path, "body": body})
            if self.path == "/v1/scope-bindings/resolve":
                self._respond({"scope_id": "project:test"})
                return
            assert self.path == "/v1/stats"
            self._respond(_stats(1_200 if body["period"] == "today" else -250))

        def _respond(self, payload: object) -> None:
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(Handler) as server_url:
        output = _run_main(token_savings_module, monkeypatch, _settings(token_savings_module, server_url))

    assert json.loads(output.getvalue()) == {
        "continue": True,
        "systemMessage": "PowerContext · saved 1.2k today · cost 250 in 30d",
    }
    stats = [request for request in requests if request["path"] == "/v1/stats"]
    assert len(stats) == 2
    for request in stats:
        assert request["body"]["selection"] == {"mode": "exact", "scope_ids": ["project:test"]}
    assert {request["body"]["period"] for request in stats} == {"today", "30d"}


def test_transport_failure_reports_server_unavailable(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _unavailable_server() as server_url:
        output = _run_main(token_savings_module, monkeypatch, _settings(token_savings_module, server_url))

    events = _diagnostics(output)
    assert len(events) == 1
    assert events[0] == {
        "component": "powercontext.codex.token_savings",
        "event": "status",
        "outcome": "server_unavailable",
        "recovery": "powercontext doctor",
    }


def test_http_401_reports_authentication_failed_without_request_details(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            if self.path == "/v1/scope-bindings/resolve":
                body = json.dumps({"scope_id": "project:test"}).encode()
                self.send_response(200)
            else:
                body = json.dumps({
                    "error": {"code": "unauthorized", "message": "bad credential /workspace/project"}
                }).encode()
                self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(Handler) as server_url:
        output = _run_main(token_savings_module, monkeypatch, _settings(token_savings_module, server_url))

    events = _diagnostics(output)
    assert len(events) == 1
    assert events[0]["outcome"] == "authentication_failed"
    assert events[0]["http_status"] == 401
    serialized = json.dumps(events)
    assert "http://" not in serialized
    assert "/workspace/project" not in serialized
    assert "bad credential" not in serialized


def test_http_503_reports_server_unavailable_with_status(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            if self.path == "/v1/scope-bindings/resolve":
                body = json.dumps({"scope_id": "project:test"}).encode()
                status = 200
            else:
                body = json.dumps({"error": {"code": "overloaded"}}).encode()
                status = 503
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(Handler) as server_url:
        output = _run_main(token_savings_module, monkeypatch, _settings(token_savings_module, server_url))

    events = _diagnostics(output)
    assert events == [
        {
            "component": "powercontext.codex.token_savings",
            "event": "status",
            "outcome": "server_unavailable",
            "http_status": 503,
            "error_code": "overloaded",
            "recovery": "powercontext doctor",
        }
    ]


def test_malformed_stats_response_reports_invalid_response(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            if self.path == "/v1/scope-bindings/resolve":
                body = json.dumps({"scope_id": "project:test"}).encode()
            else:
                body = b"not-json"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(Handler) as server_url:
        output = _run_main(token_savings_module, monkeypatch, _settings(token_savings_module, server_url))

    events = _diagnostics(output)
    assert events == [
        {
            "component": "powercontext.codex.token_savings",
            "event": "status",
            "outcome": "invalid_response",
        }
    ]


@pytest.mark.parametrize("framing", ["chunked", "content-length"])
@pytest.mark.parametrize("status", [pytest.param(503, id="error-body"), pytest.param(200, id="success-body")])
def test_truncated_stats_response_reports_server_unavailable(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    framing: str,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            if self.path == "/v1/scope-bindings/resolve":
                body = json.dumps({"scope_id": "project:test"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            # Close the connection inside the body, before the length its framing announced.
            body = b'{"error":{"code":'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if framing == "chunked":
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"%x\r\n" % (len(body) + 32) + body)
            else:
                self.send_header("Content-Length", str(len(body) + 32))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(Handler) as server_url:
        output = _run_main(token_savings_module, monkeypatch, _settings(token_savings_module, server_url))

    assert _diagnostics(output) == [
        {
            "component": "powercontext.codex.token_savings",
            "event": "status",
            "outcome": "server_unavailable",
            "recovery": "powercontext doctor",
        }
    ]


def test_diagnostics_are_throttled_across_hook_invocations(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _unavailable_server() as server_url:
        settings = _settings(token_savings_module, server_url)
        first = _run_main(token_savings_module, monkeypatch, settings)
        second = _run_main(token_savings_module, monkeypatch, settings)

    assert len(_diagnostics(first)) == 1
    assert _diagnostics(first)[0]["outcome"] == "server_unavailable"
    assert second.getvalue() == ""


def _stats_handler(payload: object) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            if self.path == "/v1/scope-bindings/resolve":
                self._respond(json.dumps({"scope_id": "project:test"}).encode())
                return
            assert self.path == "/v1/stats"
            self._respond(json.dumps(payload).encode())

        def _respond(self, data: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    return Handler


def test_legitimate_empty_stats_stay_a_normal_message(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _serve(_stats_handler(_stats(0))) as server_url:
        output = _run_main(token_savings_module, monkeypatch, _settings(token_savings_module, server_url))

    assert json.loads(output.getvalue()) == {
        "continue": True,
        "systemMessage": "PowerContext · saved 0 today · saved 0 in 30d",
    }


@pytest.mark.parametrize(
    "payload",
    [{}, {"recall": {}}, {"recall": {"totals": {}}}],
)
def test_stats_response_without_required_totals_reports_invalid_response(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    payload: object,
) -> None:
    with _serve(_stats_handler(payload)) as server_url:
        output = _run_main(token_savings_module, monkeypatch, _settings(token_savings_module, server_url))

    events = _diagnostics(output)
    assert events == [
        {
            "component": "powercontext.codex.token_savings",
            "event": "status",
            "outcome": "invalid_response",
        }
    ]


@pytest.mark.parametrize(
    ("scope_seconds", "expected_periods"),
    [(0.0, ["today", "30d"]), (0.125, ["today"])],
)
def test_scope_and_stat_windows_share_one_absolute_budget(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    budget_clock: _Clock,
    scope_seconds: float,
    expected_periods: list[str],
) -> None:
    periods: list[str] = []

    def resolve_scope(*args, **kwargs):
        budget_clock.now += scope_seconds
        return "project:test"

    monkeypatch.setattr(token_savings_module, "resolve_scope_id", resolve_scope)

    def open_response(request, *, timeout):
        periods.append(json.loads(request.data)["period"])
        # Scope resolution and each successful window spend the same budget.
        # Resetting it for a statistics request would let too much work succeed.
        if timeout < 0.125:
            budget_clock.now += timeout
            raise TimeoutError
        budget_clock.now += 0.125
        response, _ = _response(budget_clock, json.dumps(_stats(1200)).encode())
        return response

    monkeypatch.setattr(token_savings_module, "open_bounded", open_response)
    settings = _settings(token_savings_module, "http://127.0.0.1:9", http_budget_seconds=0.2)
    output = _run_main(token_savings_module, monkeypatch, settings)

    assert periods == expected_periods
    assert budget_clock.now == pytest.approx(0.2)
    events = _diagnostics(output)
    assert [event["outcome"] for event in events] == ["server_unavailable"]
    assert events[0]["recovery"] == "powercontext doctor"


@pytest.mark.parametrize("status", [pytest.param(200, id="success"), pytest.param(503, id="http_error")])
@pytest.mark.parametrize("header_seconds", [0.0, 0.125], ids=["immediate_headers", "slow_headers"])
@pytest.mark.parametrize(
    ("request_timeout_seconds", "http_budget_seconds"),
    [(5.0, 0.2), (0.2, 5.0)],
    ids=["total_budget", "request_budget"],
)
def test_chunked_body_respects_the_absolute_budget(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    budget_clock: _Clock,
    status: int,
    header_seconds: float,
    request_timeout_seconds: float,
    http_budget_seconds: float,
) -> None:
    periods: list[str] = []
    monkeypatch.setattr(token_savings_module, "resolve_scope_id", lambda *args, **kwargs: "project:test")
    # Parsing the chunk extension needs many receives inside one HTTPResponse.read.
    # Every receive is fast enough on its own; their sum exceeds the absolute budget.
    response, sock = _response(budget_clock, b"1" + b";" * 100 + b"\r\nx\r\n0\r\n\r\n", status=status, chunked=True)
    sock.delay = 0.05

    def open_response(request, *, timeout):
        periods.append(json.loads(request.data)["period"])
        # Opening the response and reading its body must share the same deadline.
        budget_clock.now += header_seconds
        sock.settimeout(timeout)
        if status == 503:
            raise HTTPError(request.full_url, status, "Unavailable", response.headers, response)
        return response

    monkeypatch.setattr(token_savings_module, "open_bounded", open_response)
    settings = _settings(
        token_savings_module,
        "http://127.0.0.1:9",
        request_timeout_seconds=request_timeout_seconds,
        http_budget_seconds=http_budget_seconds,
    )
    try:
        output = _run_main(token_savings_module, monkeypatch, settings)
    finally:
        response.close()

    assert periods == ["today"]
    assert budget_clock.now == pytest.approx(0.2)
    events = _diagnostics(output)
    assert [event["outcome"] for event in events] == ["server_unavailable"]
    assert events[0]["recovery"] == "powercontext doctor"


def test_scope_budget_exhaustion_does_not_request_stats(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    budget_clock: _Clock,
) -> None:
    paths: list[str] = []
    scope_binding = sys.modules[token_savings_module.resolve_scope_id.__module__]
    monkeypatch.setattr(scope_binding, "binding_keys", lambda *args, **kwargs: [])
    response, sock = _response(budget_clock, b'{"scope_id":"project:test"}')
    sock.delay = 0.05

    def open_response(request, *, timeout):
        paths.append(request.full_url)
        sock.settimeout(timeout)
        return response

    monkeypatch.setattr(scope_binding, "open_bounded", open_response)
    monkeypatch.setattr(token_savings_module, "open_bounded", open_response)
    settings = _settings(token_savings_module, "http://127.0.0.1:9", http_budget_seconds=0.2)
    try:
        output = _run_main(token_savings_module, monkeypatch, settings)
    finally:
        response.close()

    assert paths == ["http://127.0.0.1:9/v1/scope-bindings/resolve"]
    assert budget_clock.now == pytest.approx(0.2)
    events = _diagnostics(output)
    assert [event["outcome"] for event in events] == ["server_unavailable"]
    assert events[0]["recovery"] == "powercontext doctor"


def test_non_stop_payloads_stay_silent(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = _run_main(
        token_savings_module,
        monkeypatch,
        _settings(token_savings_module, "http://127.0.0.1:9"),
        payload=json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project"}),
    )

    assert output.getvalue() == ""


def test_slow_scope_response_respects_the_absolute_budget(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SlowScopeHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            assert self.path == "/v1/scope-bindings/resolve"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            for _ in range(200):
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                time.sleep(0.05)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(SlowScopeHandler) as server_url:
        settings = _settings(
            token_savings_module,
            server_url,
            request_timeout_seconds=5.0,
            http_budget_seconds=0.2,
        )
        started = time.monotonic()
        output = _run_main(token_savings_module, monkeypatch, settings)
        elapsed = time.monotonic() - started

    assert elapsed < 1.0
    events = _diagnostics(output)
    assert [event["outcome"] for event in events] == ["server_unavailable"]
    assert events[0]["recovery"] == "powercontext doctor"


@pytest.mark.parametrize(
    ("status", "body", "outcome", "http_status", "error_code"),
    [
        (401, {"error": {"code": "failure"}}, "authentication_failed", None, None),
        (404, {"detail": "Not Found"}, "version_mismatch", 404, None),
        (404, {"error": {"code": "scope_not_found"}}, "invalid_response", 404, "scope_not_found"),
        (500, {"error": {"code": "failure"}}, "invalid_response", 500, "failure"),
        (503, {"error": {"code": "failure"}}, "server_unavailable", 503, None),
    ],
)
def test_scope_binding_failures_are_classified(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: dict[str, object],
    outcome: str,
    http_status: int | None,
    error_code: str | None,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            assert self.path == "/v1/scope-bindings/resolve"
            encoded = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(Handler) as server_url:
        output = _run_main(token_savings_module, monkeypatch, _settings(token_savings_module, server_url))

    events = _diagnostics(output)
    assert [event["outcome"] for event in events] == [outcome]
    assert events[0].get("http_status") == http_status
    assert events[0].get("error_code") == error_code


def test_scope_response_body_respects_the_per_request_timeout(
    scope_module: ModuleType,
    scope_binding_client: ModuleType,
    tmp_path: Path,
) -> None:
    class SlowBodyHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            for _ in range(200):
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                time.sleep(0.05)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(SlowBodyHandler) as server_url:
        settings = _settings(scope_module, server_url, request_timeout_seconds=0.3).scope_binding_settings()
        started = time.monotonic()
        with pytest.raises(scope_binding_client.ScopeBindingUnavailableError):
            scope_binding_client.resolve_scope_id(
                scope_module.CODEX,
                str(tmp_path),
                session_id=None,
                settings=settings,
                deadline=time.monotonic() + 2.0,
            )
        elapsed = time.monotonic() - started

    assert elapsed < 1.0


def test_stop_budget_stays_below_the_host_deadline(token_savings_module: ModuleType) -> None:
    configuration = json.loads((PLUGIN_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    host_timeout = configuration["hooks"]["Stop"][0]["hooks"][0]["timeout"]
    bounded = token_savings_module.host_bounded_http_budget

    assert bounded(float(host_timeout)) == host_timeout - 2.0
    assert bounded(4.0) < host_timeout
    assert bounded(0.2) == 0.2


def test_stop_process_exits_within_the_host_deadline_against_a_slow_server(tmp_path: Path) -> None:
    configuration = json.loads((PLUGIN_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    declared = configuration["hooks"]["Stop"][0]["hooks"][0]
    host_timeout = declared["timeout"]
    assert "hooks/token_savings.py" in declared["command"]

    class SlowScopeHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            assert self.path == "/v1/scope-bindings/resolve"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            for _ in range(200):
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                time.sleep(0.15)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("POWERCONTEXT_", "CLAUDE_PLUGIN_OPTION_"))
    }
    env.update(
        CODEX_HOME=str(tmp_path / "codex"),
        POWERCONTEXT_CLIENT_CONFIG_FILE=str(tmp_path / "absent.json"),
        POWERCONTEXT_DIAGNOSTIC_STATE_FILE=str(tmp_path / "diagnostics.json"),
    )
    runner = tmp_path / "run_stop.py"
    with _serve(SlowScopeHandler) as server_url:
        config = tmp_path / "mcp.json"
        config.write_text(
            json.dumps({
                "mcpServers": {
                    "powercontext": {
                        "type": "http",
                        "required": False,
                        "env_http_headers": {"Authorization": "POWERCONTEXT_CODEX_AUTHORIZATION"},
                        "url": f"{server_url}/mcp",
                    }
                }
            })
        )
        runner.write_text(
            "\n".join((
                "import sys",
                "from pathlib import Path",
                f"root = Path({str(PLUGIN_ROOT)!r})",
                "sys.path.insert(0, str(root))",
                "import settings",
                f"settings._MCP_CONFIGURATION_PATH = Path({str(config)!r})",
                "from hooks.token_savings import main",
                "raise SystemExit(main())",
            ))
        )
        payload = json.dumps({"hook_event_name": "Stop", "cwd": str(tmp_path), "session_id": "review"})
        started = time.monotonic()
        completed = subprocess.run(
            [sys.executable, str(runner)],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            timeout=host_timeout,
        )
        elapsed = time.monotonic() - started

    assert elapsed < host_timeout
    assert completed.returncode == 0
    events = _diagnostics(io.StringIO(completed.stdout))
    assert [event["outcome"] for event in events] == ["server_unavailable"]


def _without_estimate() -> dict[str, object]:
    """A valid window where estimation is disabled: no comparable preparations."""

    return {
        "recall": {
            "estimator": None,
            "totals": {
                "preparations": 0,
                "ready_preparations": 0,
                "comparable_preparations": 0,
                "baseline_tokens": 0,
                "recalled_tokens": 0,
                "token_reduction": 0,
            },
        }
    }


def test_a_window_without_estimates_reads_as_unavailable_not_zero(token_savings_module: ModuleType) -> None:
    assert token_savings_module.format_message(_without_estimate(), _without_estimate()) == (
        "PowerContext · no data today · no data in 30d"
    )
    # A window that measured comparable preparations still reports a genuine zero.
    assert token_savings_module.format_message(_stats(0), _stats(0)) == (
        "PowerContext · saved 0 today · saved 0 in 30d"
    )


def test_stop_keeps_a_response_without_estimates_online(
    token_savings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _serve(_stats_handler(_without_estimate())) as server_url:
        output = _run_main(token_savings_module, monkeypatch, _settings(token_savings_module, server_url))

    assert json.loads(output.getvalue()) == {
        "continue": True,
        "systemMessage": "PowerContext · no data today · no data in 30d",
    }


def test_the_reduction_helpers_return_an_int_or_none_not_the_totals(token_savings_module: ModuleType) -> None:
    """A well-formed window yields numbers, never the validated totals mapping.

    The display helper resolves a missing estimate to ``None`` (unavailable), while
    the validity helper still reads the well-formed zero so the integration stays
    online.
    """

    assert token_savings_module.token_reduction(_without_estimate()) == 0
    assert token_savings_module.measured_reduction(_without_estimate()) is None
    assert token_savings_module.token_reduction(_stats(0)) == 0
    assert token_savings_module.measured_reduction(_stats(0)) == 0
