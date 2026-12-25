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

"""Shared lifecycle contracts at the hook, HTTP and persisted state boundaries."""

from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import threading
import time
from dataclasses import replace
from http.client import HTTPMessage
from pathlib import Path
from typing import Any, cast
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from powercontext_integration_lifecycle import bootstrap_context, scope_binding, transport
from powercontext_integration_lifecycle.bootstrap_state import BootstrapState
from powercontext_integration_lifecycle.diagnostics import DiagnosticThrottle
from powercontext_integration_lifecycle.host_profile import HostProfile
from powercontext_integration_lifecycle.prepared_context import (
    InvalidPreparedContextResponse,
    validate_prepared_context,
)
from powercontext_integration_lifecycle.scope_binding import ScopeBindingSettings
from powercontext_integration_lifecycle.scope_binding_errors import ScopeBindingError, ScopeBindingUnavailableError
from powercontext_integration_lifecycle.session_start import BootstrapConnection, SessionStartEvent, run_session_start
from powercontext_integration_lifecycle.user_prompt_submit import (
    PromptSettings,
    SubmittedPrompt,
    UserPromptEvent,
    run_user_prompt_submit,
)
from tests.git_worktree_support import (
    ScopeBindings,
    check_shared_workspace_precedence,
    check_worktree_fallback,
    make_git_layout,
)
from tests.lifecycle_support import (
    BIND,
    BOOTSTRAP,
    CAPTURE,
    CLEAR,
    FLUSH,
    PREPARE,
    RESOLVE,
    LifecycleServer,
    Reply,
    prepared,
    ready_bootstrap,
)
from tests.lifecycle_support import Request as HookRequest
from tests.lifecycle_support import lifecycle_server as lifecycle_server


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HostProfile:
    monkeypatch.setenv("POWERCONTEXT_DIAGNOSTIC_STATE_FILE", str(tmp_path / "diagnostics.json"))
    monkeypatch.setenv("POWERCONTEXT_BOOTSTRAP_STATE_DIR", str(tmp_path / "plugin-data"))
    return HostProfile(
        integration="codex",
        user_agent="powercontext-test",
        component="powercontext.codex",
        prompt_id_field="turn_id",
        diagnostics=DiagnosticThrottle("POWERCONTEXT_DIAGNOSTIC_STATE_FILE"),
        bootstrap_state=BootstrapState("POWERCONTEXT_BOOTSTRAP_STATE_DIR", "PLUGIN_DATA"),
        legacy_workspace_binding=True,
    )


@pytest.fixture
def settings(lifecycle_server: LifecycleServer) -> ScopeBindingSettings:
    return ScopeBindingSettings(
        server_url=lifecycle_server.url, authorization="Bearer test-token", scope_id=None, request_timeout_seconds=5
    )


def _submit(
    host: HostProfile,
    settings: ScopeBindingSettings,
    *,
    prompt: str = "Recall context",
    flush: bool = False,
    deadline: float | None = None,
) -> SubmittedPrompt:
    result = run_user_prompt_submit(
        host,
        UserPromptEvent(prompt=prompt, cwd="/workspace", session_id="session-a", prompt_id="turn-1"),
        PromptSettings(
            scope_binding=settings,
            include_code=False,
            context_assembly=None,
            prompt_recall=True,
            capture_prompts=True,
            flush_on_capture=flush,
            flush_max_calls=2,
        ),
        deadline=time.monotonic() + 10 if deadline is None else deadline,
    )
    assert result is not None
    return result


def _start(host: HostProfile, settings: ScopeBindingSettings) -> list[str]:
    emitted: list[str] = []
    event = SessionStartEvent(session_id="session-a", cwd="/workspace", lifecycle="compact", event_id=None)
    connection = BootstrapConnection(
        server_url=settings.server_url,
        authorization=settings.authorization,
        request_timeout_seconds=settings.request_timeout_seconds,
        http_budget_seconds=5,
        enabled=True,
        max_bytes=4096,
        handoff=None,
        resolve_scope_id=lambda deadline: scope_binding.resolve_scope_id(
            host, event.cwd, session_id=event.session_id, settings=settings, deadline=deadline
        ),
        read_error_code=scope_binding.read_error_code,
    )
    run_session_start(host, event, connect=lambda: connection, emit=emitted.append)
    return emitted


@pytest.mark.parametrize("invalid_field", ["receipt", "artifact"])
def test_bootstrap_response_rejects_identifiers_containing_spaces(invalid_field: str) -> None:
    response = ready_bootstrap()
    if invalid_field == "receipt":
        response["receipt"] = {"receipt_id": "bcr test", "state": "pending"}
    else:
        items = cast(list[dict[str, object]], response["items"])
        artifact = cast(dict[str, object], items[0]["artifact"])
        artifact["artifact_id"] = "memory id"

    with pytest.raises(bootstrap_context.InvalidBootstrapResponse):
        bootstrap_context.validate_bootstrap_context(response, max_bytes=4096)


@pytest.mark.parametrize(
    ("status", "code", "outcome"),
    [
        (401, None, "authentication_failed"),
        (403, None, "authorization_denied"),
        (404, None, "version_mismatch"),
        (404, "scope_not_found", "invalid_response"),
        (422, None, "invalid_response"),
        (503, None, "server_unavailable"),
    ],
)
@pytest.mark.parametrize("path", [RESOLVE, BOOTSTRAP])
def test_bootstrap_failure_is_content_free_and_clears_stale_state(
    host, settings, lifecycle_server, capsys, path, status, code, outcome
):
    lifecycle_server.routes[path] = Reply(status, {"error": {"code": code, "message": "private"}})
    host.bootstrap_state.save_receipt("session-a", "scope:test", "bcr_previous")
    assert _start(host, settings) == []
    diagnostic = json.loads(capsys.readouterr().err)
    assert diagnostic["component"] == "powercontext.codex.bootstrap"
    assert diagnostic["event"] == "context_bootstrap"
    assert diagnostic["profile"] == "powercontext.scope-bootstrap.v1"
    assert diagnostic["outcome"] == outcome
    assert diagnostic.get("error_code") == code
    if path == BOOTSTRAP:
        assert diagnostic["http_status"] == status
    assert "private" not in str(diagnostic)
    assert host.bootstrap_state.load_receipt_state("session-a") is None
    if path == RESOLVE and status == 503:
        assert _submit(host, settings).diagnostics[0]["outcome"] == "server_unavailable"


@pytest.mark.parametrize("path", [RESOLVE, BOOTSTRAP, PREPARE])
@pytest.mark.parametrize("status", [200, 404], ids=["success", "failure"])
@pytest.mark.parametrize("framing", ["content-length", "chunked"])
def test_truncated_http_responses_are_transport_failures(
    host, settings, lifecycle_server, capsys, path, status, framing
):
    lifecycle_server.routes[path] = Reply(status, b'{"error":{"code":', truncated=framing)
    if path != PREPARE:
        host.bootstrap_state.save_receipt("session-a", "scope:test", "bcr_previous")
        assert _start(host, settings) == []
        assert host.bootstrap_state.load_receipt_state("session-a") is None
        assert json.loads(capsys.readouterr().err)["outcome"] == "server_unavailable"
    if path != BOOTSTRAP:
        result = _submit(host, settings)
        assert result.context is None
        assert result.diagnostics == [
            {
                "component": "powercontext.codex.recall",
                "event": "scope_resolve" if path == RESOLVE else "context_prepare",
                "outcome": "server_unavailable",
                "recovery": "powercontext doctor",
            }
        ]


@pytest.mark.parametrize(
    "body", [pytest.param(b"[" * 100_000, id="deep-json"), pytest.param(b"1" * 5000, id="long-number")]
)
@pytest.mark.parametrize("path", [RESOLVE, BOOTSTRAP, PREPARE])
@pytest.mark.parametrize("status", [200, 404])
def test_unreadable_json_does_not_block_or_preserve_stale_state(
    host, settings, lifecycle_server, capsys, path, status, body
):
    lifecycle_server.routes[path] = Reply(status, body)
    expected = "version_mismatch" if status == 404 else "invalid_response"
    if path != PREPARE:
        host.bootstrap_state.save_receipt("session-a", "scope:test", "bcr_previous")
        assert _start(host, settings) == []
        assert host.bootstrap_state.load_receipt_state("session-a") is None
        assert json.loads(capsys.readouterr().err)["outcome"] == expected
    else:
        assert _submit(host, settings).diagnostics[0]["outcome"] == expected


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("What decisions apply?", "What decisions apply?"),
        ("x" * 8192 + "Latest question", "x" * (8192 - len("Latest question")) + "Latest question"),
        ("记" * 3000, "记" * (8192 // 3)),
    ],
    ids=["unchanged", "most-recent-text", "utf8-boundary"],
)
def test_recall_bounds_only_the_query(host, settings, lifecycle_server, prompt, expected):
    assert _submit(host, settings, prompt=prompt).context == "prepared context"
    (request,) = lifecycle_server.bodies(PREPARE)
    assert request["query"] == expected
    assert request["max_bytes"] == 8000
    (source,) = lifecycle_server.bodies(CAPTURE)
    assert source["content"] == prompt
    assert source["scope_id"] == request["scope_id"] == "scope:test"


def test_context_byte_budget_preserves_exact_text():
    content = "记" * 2666 + "ab"
    assert validate_prepared_context(prepared(content))["content"] == content
    with pytest.raises(InvalidPreparedContextResponse):
        validate_prepared_context(prepared(content + "c"))


def test_empty_recall_reports_only_context_metadata(host, settings, lifecycle_server, capsys, task_outcome_guidance):
    lifecycle_server.routes[PREPARE] = Reply(200, prepared(None, status="empty"))
    result = _submit(host, settings)
    assert result.agent_context == task_outcome_guidance
    assert result.diagnostics == []
    assert json.loads(capsys.readouterr().err) == {
        "component": "powercontext.codex.recall",
        "event": "context_prepare",
        "outcome": "empty",
        "http_status": 200,
        "context_status": "empty",
        "content_bytes": 0,
    }


@pytest.mark.parametrize(
    ("path", "reply", "expected"),
    [
        (RESOLVE, None, {"outcome": "server_unavailable", "recovery": "powercontext doctor"}),
        (PREPARE, None, {"outcome": "server_unavailable", "recovery": "powercontext doctor"}),
        (RESOLVE, Reply(200, b"not json"), {"outcome": "invalid_response"}),
        (RESOLVE, Reply(404, b"x" * 1048577), {"outcome": "invalid_response"}),
        (PREPARE, Reply(422, b"x" * 1048577), {"outcome": "invalid_response"}),
        (PREPARE, Reply(200, dict(prepared("private"), schema="unknown")), {"outcome": "invalid_response"}),
        (CAPTURE, Reply(201, {"position": False}), {"outcome": "invalid_response"}),
        *[
            (
                path,
                Reply(status, {"detail": "private"}),
                {
                    "outcome": outcome,
                    "http_status": status,
                    **({"recovery": "powercontext doctor"} if status == 503 else {}),
                },
            )
            for path in (RESOLVE, PREPARE)
            for status, outcome in (
                (401, "authentication_failed"),
                (404, "version_mismatch"),
                (503, "server_unavailable"),
            )
        ],
        *[
            (
                path,
                Reply(status, {"error": {"code": code, "message": "private"}}),
                {"outcome": "invalid_response", "http_status": status, "error_code": code},
            )
            for path, status, code in (
                (RESOLVE, 404, "scope_not_found"),
                (RESOLVE, 409, "scope_binding_target_missing"),
                (PREPARE, 404, "scope_not_found"),
                (PREPARE, 409, "scope_conflict"),
                (PREPARE, 422, "invalid_request"),
                (CAPTURE, 404, "source_not_found"),
                (CAPTURE, 409, "source_conflict"),
                (CAPTURE, 422, "invalid_request"),
                (FLUSH, 422, "invalid_request"),
            )
        ],
    ],
)
def test_prompt_failures_are_isolated_and_diagnostics_are_content_free(
    host, settings, lifecycle_server, capsys, path, reply, expected
):
    lifecycle_server.routes[path] = reply
    result = _submit(host, settings, flush=path == FLUSH)
    operation = {
        RESOLVE: "scope_resolve",
        PREPARE: "context_prepare",
        CAPTURE: "capture_source",
        FLUSH: "flush_memory",
    }[path]
    assert result.diagnostics == [{"component": "powercontext.codex.recall", "event": operation, **expected}]
    assert not capsys.readouterr().err
    if path == RESOLVE:
        assert result.scope_id is None
        assert [r.path for r in lifecycle_server.requests] == [RESOLVE]
    elif path == PREPARE:
        assert result.context is None
        assert result.agent_context and "record_task_outcome" in result.agent_context
        assert lifecycle_server.bodies(CAPTURE)[0]["content"] == "Recall context"
    else:
        assert result.context == "prepared context"


@pytest.mark.parametrize(("cursors", "failed"), [([3], False), ([1, 3], False), ([1, 2], True)])
def test_flush_stops_at_captured_position_or_call_limit(host, settings, lifecycle_server, cursors, failed):
    lifecycle_server.routes[CAPTURE] = Reply(201, {"position": 3})
    progress = iter(cursors)
    lifecycle_server.routes[FLUSH] = lambda _: Reply(200, {"current_cursor": next(progress, 0)})
    result = _submit(host, settings, flush=True)
    assert lifecycle_server.bodies(FLUSH) == [{"scope_id": "scope:test"}] * len(cursors)
    assert [d["event"] for d in result.diagnostics] == (["flush_memory"] if failed else [])


def test_redirect_never_forwards_the_credential(host, settings, lifecycle_server):
    lifecycle_server.routes[PREPARE] = Reply(
        302, {}, location=lifecycle_server.url.replace("127.0.0.1", "localhost") + "/other"
    )
    result = _submit(host, settings)
    assert result.context is None
    assert result.diagnostics[0]["http_status"] == 302
    assert [r.path for r in lifecycle_server.requests] == [RESOLVE, PREPARE, CAPTURE]
    assert lifecycle_server.requests[1].headers["Authorization"] == "Bearer test-token"


def test_expired_deadline_sends_nothing(host, settings, lifecycle_server):
    result = _submit(host, settings, deadline=time.monotonic() - 1)
    assert not lifecycle_server.requests
    assert result.diagnostics[0]["outcome"] == "server_unavailable"


@pytest.mark.parametrize(
    ("path", "status", "timeout", "budget"),
    [
        (RESOLVE, 404, 1, 0.25),
        (RESOLVE, 200, 0.15, 2),
        (RESOLVE, 200, 2, 0.15),
        (PREPARE, 422, 1, 0.15),
        (PREPARE, 200, 0.15, 2),
    ],
)
def test_slow_body_stops_at_the_tighter_http_limit(host, settings, lifecycle_server, path, status, timeout, budget):
    lifecycle_server.routes[path] = Reply(status, b" " * 100, drip=True)
    started = time.monotonic()
    result = _submit(host, replace(settings, request_timeout_seconds=timeout), deadline=started + budget)
    assert time.monotonic() - started < 0.6
    assert result.diagnostics[0]["event"] == ("scope_resolve" if path == RESOLVE else "context_prepare")
    assert result.diagnostics[0]["outcome"] == "server_unavailable"
    assert result.diagnostics[0]["recovery"] == "powercontext doctor"


def test_explicit_scope_does_not_replace_the_session_binding(host, settings, lifecycle_server, tmp_path):
    result = scope_binding.resolve_scope_id(
        host,
        str(tmp_path),
        session_id="session-1",
        settings=replace(settings, scope_id="scope:test"),
        deadline=time.monotonic() + 5,
        persist_session=True,
    )
    assert result == "scope:test"
    (lookup,) = lifecycle_server.requests
    assert lookup.path == RESOLVE
    assert lookup.body["explicit_scope_id"] == result


def test_bind_rejects_a_different_scope(host, settings, tmp_path):
    with pytest.raises(ScopeBindingError):
        scope_binding.bind_scope(host, str(tmp_path), "scope:other", settings=settings, deadline=time.monotonic() + 5)


def test_linked_worktree_resolves_to_checkout_binding_and_shared_workspace_precedence(
    host: HostProfile,
    settings: ScopeBindingSettings,
    lifecycle_server: LifecycleServer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    layout = make_git_layout(tmp_path, monkeypatch)
    bindings = ScopeBindings()

    def bind(request: HookRequest) -> Reply:
        body = request.body
        bindings.set(body["key"], body["scope_id"])
        return Reply(200, {"scope_id": body["scope_id"]})

    lifecycle_server.routes[BIND] = bind
    lifecycle_server.routes[RESOLVE] = lambda request: Reply(
        200, {"scope_id": bindings.resolve(request.body["binding_keys"])}
    )
    lifecycle_server.routes[CLEAR] = lambda request: Reply(200, {"cleared": bindings.clear(request.body["key"])})
    options: dict[str, Any] = {"settings": settings, "deadline": float("inf")}
    check_worktree_fallback(
        checkout=layout.checkout,
        worktree=layout.worktree_sub,
        bare_worktree=layout.bare_worktree,
        resolve=lambda cwd: scope_binding.resolve_scope_id(host, str(cwd), session_id=None, **options),
        bind=lambda cwd, scope_id: scope_binding.bind_scope(host, str(cwd), scope_id, **options),
        clear=lambda cwd: scope_binding.clear_scope_binding(host, str(cwd), **options),
    )
    worktree_id = hashlib.sha256(os.fsencode(layout.worktree)).hexdigest()
    checkout_id = hashlib.sha256(os.fsencode(layout.checkout)).hexdigest()
    assert scope_binding.binding_keys(host, str(layout.worktree_sub), session_id="session-a") == [
        {"integration": host.integration, "kind": "session", "external_id": "session-a"},
        {"integration": "shared", "kind": "workspace", "external_id": worktree_id},
        {"integration": host.integration, "kind": "workspace", "external_id": worktree_id},
        {"integration": "shared", "kind": "workspace", "external_id": checkout_id},
        {"integration": host.integration, "kind": "workspace", "external_id": checkout_id},
    ]
    assert scope_binding.binding_keys(host, str(layout.checkout_sub), session_id=None) == [
        {"integration": "shared", "kind": "workspace", "external_id": checkout_id},
        {"integration": host.integration, "kind": "workspace", "external_id": checkout_id},
    ]
    bindings.scopes.clear()
    check_shared_workspace_precedence(
        bindings=bindings,
        checkout=layout.checkout_sub,
        legacy_key={"integration": host.integration, "kind": "workspace", "external_id": checkout_id},
        resolve=lambda cwd: scope_binding.resolve_scope_id(host, str(cwd), session_id=None, **options),
        bind=lambda cwd, scope_id: scope_binding.bind_scope(host, str(cwd), scope_id, **options),
        clear=lambda cwd: scope_binding.clear_scope_binding(host, str(cwd), **options),
    )


def test_clear_and_diagnose_distinguish_legacy_and_shared_keys(host, settings, lifecycle_server, tmp_path):
    shared = scope_binding.workspace_binding_key(host, str(tmp_path))
    legacy = dict(shared, integration="codex")
    options = {"settings": settings, "deadline": time.monotonic() + 5}

    def lookup(request):
        if request.body["binding_keys"] == [shared]:
            return Reply(404, {"error": {"code": "scope_not_found"}})
        return Reply(200, {"scope_id": "scope:legacy"})

    lifecycle_server.routes[RESOLVE] = lookup
    report = scope_binding.diagnose_scope_binding(host, str(tmp_path), session_id=None, **options)
    assert report == {
        "scope_id": "scope:legacy",
        "source": "binding",
        "matched_key": f"codex:workspace:{legacy['external_id']}",
    }
    lifecycle_server.routes[CLEAR] = lambda request: Reply(200, {"cleared": request.body["key"] == legacy})
    assert scope_binding.clear_scope_binding(host, str(tmp_path), **options)
    assert lifecycle_server.bodies(CLEAR) == [{"key": shared}, {"key": legacy}]


def test_diagnostic_probe_has_its_own_budget_and_preserves_resolution(host, settings, monkeypatch, tmp_path):
    class Response(io.BytesIO):
        status = 200

    def send(request, *, timeout):
        if json.loads(request.data).get("allow_default", True):
            return Response(b'{"scope_id":"scope:resolved"}')
        probe_timeouts.append(timeout)
        raise TimeoutError

    probe_timeouts = []
    monkeypatch.setattr(scope_binding, "open_bounded", send)
    report = scope_binding.diagnose_scope_binding(
        host, str(tmp_path), session_id="session-a", settings=settings, deadline=time.monotonic() + 30
    )
    assert report == {"scope_id": "scope:resolved", "source": "unknown"}
    assert len(probe_timeouts) == 1
    assert 0 < probe_timeouts[0] < settings.request_timeout_seconds


@pytest.mark.parametrize("failure", ["timeout", "reset", 502, 503, 504])
def test_resolve_scope_id_retries_transient_failures_within_the_original_budget(
    host: HostProfile,
    settings: ScopeBindingSettings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure: str | int,
) -> None:
    class Response(io.BytesIO):
        status = 200

    requests: list[tuple[str, bytes | None, float]] = []
    now = 100.0

    def wait(seconds: float) -> None:
        nonlocal now
        now += seconds

    def send(request: Request, *, timeout: float) -> Response:
        nonlocal now
        requests.append((request.full_url, cast(bytes | None, request.data), timeout))
        if len(requests) == 1:
            now += 2.0
            if isinstance(failure, int):
                raise HTTPError(request.full_url, failure, "temporary", HTTPMessage(), io.BytesIO(b"{}"))
            if failure == "reset":
                raise ConnectionResetError
            raise TimeoutError
        return Response(b'{"scope_id":"recovered-scope"}')

    monkeypatch.setattr(scope_binding, "sleep", wait)
    monkeypatch.setattr(scope_binding, "monotonic", lambda: now)
    monkeypatch.setattr(scope_binding, "open_bounded", send)

    resolved = scope_binding.resolve_scope_id(
        host,
        str(tmp_path),
        session_id="session-a",
        settings=replace(settings, request_timeout_seconds=3.0),
        deadline=now + 4.0,
        retry_transient=True,
    )

    assert resolved == "recovered-scope"
    first, second = requests
    assert first[0].endswith(RESOLVE)
    assert first[:2] == second[:2]
    assert second[2] == pytest.approx(1.7)


@pytest.mark.parametrize(("remaining", "expected_delays"), [(0.0, []), (0.31, []), (0.8, []), (0.9, [0.3])])
def test_resolve_scope_id_skips_retry_without_enough_time_for_a_lookup(
    host: HostProfile,
    settings: ScopeBindingSettings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    remaining: float,
    expected_delays: list[float],
) -> None:
    calls: list[str] = []
    delays: list[float] = []
    now = 0.0

    def send(request: Request, *, timeout: float) -> None:
        nonlocal now
        calls.append(request.full_url)
        now = 4.0 - remaining
        raise TimeoutError

    def wake_late(seconds: float) -> None:
        nonlocal now
        delays.append(seconds)
        now += seconds + 0.2

    monkeypatch.setattr(scope_binding, "monotonic", lambda: now)
    monkeypatch.setattr(scope_binding, "sleep", wake_late)
    monkeypatch.setattr(scope_binding, "open_bounded", send)
    with pytest.raises(ScopeBindingUnavailableError):
        scope_binding.resolve_scope_id(
            host,
            str(tmp_path),
            session_id="session-a",
            settings=replace(settings, request_timeout_seconds=0.5),
            deadline=4.0,
            retry_transient=True,
        )

    assert delays == expected_delays
    assert len(calls) == 1


def test_open_bounded_enforces_the_deadline_while_headers_trickle() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = int(listener.getsockname()[1])

    def trickle() -> None:
        connection, _ = listener.accept()
        with connection:
            connection.recv(65_536)
            connection.sendall(b"HTTP/1.1 200 OK\r\n")
            for _ in range(400):
                try:
                    connection.sendall(b"X")
                except OSError:
                    return
                time.sleep(0.02)

    worker = threading.Thread(target=trickle, daemon=True)
    worker.start()
    request = Request(f"http://127.0.0.1:{port}/v1/stats", data=b"{}", method="POST")
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            transport.open_bounded(request, timeout=0.15)
        elapsed = time.monotonic() - started
    finally:
        listener.close()

    assert elapsed < 1.0
