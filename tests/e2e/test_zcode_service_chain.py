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

"""Exercise the ZCode Hook against a real HTTP Server and SQLite persistence."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryCandidate,
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
)
from powercontext.builtin.inference import GenerationResult
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings
from tests.e2e.dream_support import atomic_memory_pipeline, memory_source_text
from tests.e2e.server_startup import wait_for_server_startup

HOOK = Path(__file__).resolve().parents[2] / "integrations/zcode/plugins/powercontext/hooks/user_prompt_submit.mjs"
# Exceed the Hook's 3-second request limit; Stop has a separate 800 ms network budget.
SLOW_HOOK_RESPONSE_SECONDS = 3.5
STOP_PROCESS_TIMEOUT_SECONDS = 2


@pytest.fixture
def hook_timeline(request: pytest.FixtureRequest):
    """Expose content-free HTTP and child-process timings when the chain fails."""
    events: list[dict[str, Any]] = []
    started = time.monotonic()
    reported = 0

    def record(event: str, **details: Any) -> None:
        nonlocal reported
        events.append({"event": event, "elapsed_ms": round((time.monotonic() - started) * 1_000, 2), **details})
        if event in {"hook_end", "test_end"}:
            snapshot = list(events)
            request.node.add_report_section("call", "ZCode timings", json.dumps(snapshot[reported:], indent=2))
            reported = len(snapshot)

    return record


def _http_timing(record):
    async def middleware(request, call_next):
        operation = {
            "/v1/scope-bindings/resolve": "scope_resolve",
            "/v1/context/prepare": "prepare",
            "/v1/sources/content": "capture",
            "/v1/memory/flush": "flush",
        }.get(request.url.path)
        if operation:
            record("http_start", operation=operation)
        response = await call_next(request)
        if operation:
            record("http_headers", operation=operation, status=response.status_code)
        return response

    return middleware


class DeterministicSourcePipeline:
    def __init__(self, delay: float = 0) -> None:
        self.delay = delay

    async def generate(self, request: AtomicMemoryExtractionInput, /) -> GenerationResult[AtomicMemoryExtractionOutput]:
        await asyncio.sleep(self.delay)
        return GenerationResult(
            output=AtomicMemoryExtractionOutput(
                candidates=tuple(
                    AtomicMemoryCandidate(
                        kind="fact",
                        text=text,
                        evidence_ids=(evidence.evidence_id,),
                        description="Extracted fixture fact",
                    )
                    for evidence in request.evidence
                    if (text := memory_source_text(evidence)) is not None
                )
            )
        )


def _invoke_hook(
    *,
    node: str,
    base_url: str,
    scope_id: str | None,
    session_id: str,
    turn_id: str,
    prompt: str,
    record,
    allowed_timeout_stages: tuple[str, ...] = (),
) -> dict[str, Any]:
    environment = dict(os.environ)
    environment.pop("POWERCONTEXT_ZCODE_SCOPE_ID", None)
    environment.pop("ZCODE_SESSION_ID", None)
    environment.update(POWERCONTEXT_ZCODE_SERVER_URL=base_url, ZCODE_PLUGIN_DATA=os.environ["ZCODE_PLUGIN_DATA"])
    if scope_id is not None:
        environment["POWERCONTEXT_ZCODE_SCOPE_ID"] = scope_id
    record("hook_start", session=session_id)
    result = subprocess.run(
        [node, str(HOOK)],
        input=json.dumps({
            "hookEventName": "UserPromptSubmit",
            "sessionId": session_id,
            "turnId": turn_id,
            "cwd": str(HOOK.parents[5]),
            "prompt": prompt,
        }),
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
        env=environment,
    )
    record("hook_end", session=session_id, returncode=result.returncode)
    assert result.returncode == 0, result.stderr
    diagnostics = [json.loads(line) for line in result.stderr.splitlines()]
    allowed_diagnostics = [
        {"component": "powercontext.zcode", "stage": stage, "code": "timeout"} for stage in allowed_timeout_stages
    ]
    assert all(diagnostic in allowed_diagnostics for diagnostic in diagnostics), result.stderr
    return json.loads(result.stdout)


def _run_scope(node: str, environment: dict[str, str], action: str, *extra: str) -> dict[str, Any]:
    deadline = time.monotonic() + 10
    while True:
        result = subprocess.run(
            [
                node,
                str(HOOK.parent.parent / "scripts" / "scope.mjs"),
                action,
                "--cwd",
                str(HOOK.parents[5]),
                "--session-id",
                "binding-probe",
                *extra,
            ],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        assert result.stderr == "", result.stderr
        document = json.loads(result.stdout)
        assert document["schema"] == "powercontext.zcode.scope-result.v1"
        if result.returncode == 0:
            assert document["status"] == "resolved", document
            return document
        assert result.returncode == 1, document
        assert document["status"] == "failed" and document["code"] == "timeout", document
        if action != "resolve":
            # Delivery is uncertain; inspect committed state without replaying a mutation.
            assert document["binding"]["action"] == action, document
            allowed = {"unknown", "saved"} if action == "bind" else {"unknown", "cleared", "absent"}
            assert document["binding"]["status"] in allowed, document
            return document
        assert time.monotonic() < deadline, document
        time.sleep(0.05)


def _observe_binding_replies(app, binding_delay: float) -> list[tuple[str, dict[str, Any]]]:
    binding_mutations: list[tuple[str, dict[str, Any]]] = []

    @app.middleware("http")
    async def observe_binding_response(request, call_next):
        workspace_mutation = False
        if (request.method, request.url.path) in {
            ("PUT", "/v1/scope-bindings"),
            ("POST", "/v1/scope-bindings/clear"),
        }:
            payload = await request.json()
            workspace_mutation = payload["key"]["kind"] == "workspace"
            if workspace_mutation:
                binding_mutations.append((request.url.path, payload))
        response = await call_next(request)
        if workspace_mutation:
            # Hold a real committed binding reply past the unchanged CLI deadline.
            await asyncio.sleep(binding_delay)
        return response

    return binding_mutations


def _wait_for_workspace_binding(
    client: httpx.Client, binding_mutations: list[tuple[str, dict[str, Any]]], expected: str | None
) -> None:
    deadline = time.monotonic() + 10
    while True:
        if binding_mutations:
            selected = client.post(
                "/v1/scope-bindings/resolve",
                json={"binding_keys": [binding_mutations[0][1]["key"]], "allow_default": False},
            )
            if expected is None and selected.status_code == 404:
                return
            if selected.status_code == 200 and selected.json()["scope_id"] == expected:
                return
            assert selected.status_code in {200, 404}, selected.text
        assert time.monotonic() < deadline, (expected, binding_mutations)
        time.sleep(0.05)


def _exercise_scope_bindings(
    client: httpx.Client,
    node: str,
    environment: dict[str, str],
    scope_id: str,
    binding_mutations: list[tuple[str, dict[str, Any]]],
    binding_delay: float,
    slow_initial_prepare: bool,
    slow_initial_capture_receipt: bool,
    record,
) -> None:
    binding = _run_scope(node, environment, "bind", "--scope-id", scope_id)
    if binding_delay:
        assert binding["status"] == "failed" and binding["binding"]["status"] == "unknown", binding
    if binding["status"] == "resolved":
        assert binding["scope_id"] == scope_id, binding
    _wait_for_workspace_binding(client, binding_mutations, scope_id)
    assert len(binding_mutations) == 1
    assert binding_mutations[0][0] == "/v1/scope-bindings"
    other = client.post(
        "/v1/scopes",
        json={
            "title": "Session binding probe",
            "summary": "isolated",
            "idempotency_key": "zcode-session-binding-probe",
        },
    )
    other.raise_for_status()
    session_scope = other.json()["scope_id"]
    bound = client.put(
        "/v1/scope-bindings",
        json={
            "key": {"integration": "zcode", "kind": "session", "external_id": "binding-probe"},
            "scope_id": session_scope,
        },
    )
    bound.raise_for_status()
    assert _run_scope(node, environment, "resolve")["scope_id"] == session_scope
    probe = _invoke_hook(
        node=node,
        base_url=str(client.base_url),
        scope_id=None,
        session_id="binding-probe",
        turn_id="probe-1",
        prompt="Scope binding synthetic probe.",
        record=record,
        allowed_timeout_stages=("capture", "prepare"),
    )
    assert session_scope in probe["hookSpecificOutput"]["additionalContext"]
    probe_sources = client.get(f"/v1/scopes/{session_scope}/sources")
    probe_sources.raise_for_status()
    assert len(probe_sources.json()["items"]) == 1
    if slow_initial_prepare:
        probe_status = subprocess.run(
            [
                node,
                str(HOOK.parent.parent / "scripts/status.mjs"),
                "--cwd",
                str(HOOK.parents[5]),
                "--session-id",
                "binding-probe",
            ],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
        assert probe_status.returncode == 0, probe_status.stdout + probe_status.stderr
        result = json.loads(probe_status.stdout)
        stages = result["observation"]["stages"]
        assert stages["prepare"]["state"] == "failed"
        assert stages["prepare"]["code"] == "timeout"
        if slow_initial_capture_receipt:
            assert stages["capture"]["state"] == "unknown", result
        if stages["capture"]["state"] == "unknown":
            # Prepare and capture share the Hook budget. A committed Source does
            # not make a timed-out capture receipt an acknowledged position.
            assert stages["capture"]["code"] == "timeout", result
            assert "source_position" not in stages["capture"], result
            assert result["pending"]["selection"] == "session_exact", result
            pending = result["pending"]["scopes"]
            assert len(pending) == 1 and pending[0]["scope_id"] == session_scope, result
            assert pending[0]["receipt_count"] == 0, result
            assert pending[0]["target_position"] is None, result
            assert pending[0]["tracking_incomplete"] is True, result
        else:
            assert stages["capture"]["state"] == "accepted"
            assert stages["capture"]["source_position"] == probe_sources.json()["items"][0]["position"]
    unbinding = _run_scope(node, environment, "unbind")
    if binding_delay:
        assert unbinding["status"] == "failed" and unbinding["binding"]["status"] == "unknown", unbinding
    if unbinding["status"] == "resolved":
        assert unbinding["scope_id"] == session_scope, unbinding
    _wait_for_workspace_binding(client, binding_mutations, None)
    expected_paths = (
        ["/v1/scope-bindings", "/v1/scope-bindings/clear"]
        if binding_delay
        else ["/v1/scope-bindings", "/v1/scope-bindings/clear", "/v1/scope-bindings/clear"]
    )
    assert [path for path, _ in binding_mutations] == expected_paths
    assert binding_mutations[0][1]["key"]["integration"] == "shared"
    assert binding_mutations[0][1]["key"] == binding_mutations[1][1]["key"]
    if not binding_delay:
        assert binding_mutations[2][1]["key"] == {
            **binding_mutations[0][1]["key"],
            "integration": "zcode",
        }


def _wait_for_processed_memory(client: httpx.Client, scope_id: str, text: str) -> dict[str, Any]:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        response = client.post("/v1/memory/entries/list", json={"scope_id": scope_id})
        response.raise_for_status()
        items = response.json()["entries"]
        assert all(entry["artifact"]["family"] == "atomic-memory" for entry in items)
        generated = next((entry for entry in items if text in entry["text"]), None)
        if generated is not None:
            return generated
        time.sleep(0.05)
    pytest.fail("The original flush must commit the captured source")


def _delay_first_capture_response():
    delayed = False

    async def middleware(request, call_next):
        nonlocal delayed
        response = await call_next(request)
        if request.url.path == "/v1/sources/content" and not delayed:
            # The source commits before this delay. The Hook must report an
            # unknown receipt, and the caller must verify the committed source.
            delayed = True
            await asyncio.sleep(SLOW_HOOK_RESPONSE_SECONDS)
        return response

    return middleware


class _HookBoundaryFaults:
    def __init__(
        self, slow_flush_receipt: bool, slow_initial_prepare: bool = False, slow_initial_capture_receipt: bool = False
    ) -> None:
        self.slow_flush_receipt = slow_flush_receipt
        self.slow_initial_prepare = slow_initial_prepare
        self.slow_initial_capture_receipt = slow_initial_capture_receipt
        self.delay_retry_resolution = False
        self.flush_requests = 0
        self.capture_requests = 0

    async def __call__(self, request, call_next):
        delay_prepare = self.slow_initial_prepare and request.url.path == "/v1/context/prepare"
        if delay_prepare:
            self.slow_initial_prepare = False
        is_capture = request.url.path == "/v1/sources/content"
        delay_capture = self.slow_initial_capture_receipt and is_capture
        if is_capture:
            self.capture_requests += 1
        if delay_capture:
            self.slow_initial_capture_receipt = False
        is_flush = request.url.path == "/v1/memory/flush"
        if is_flush:
            self.flush_requests += 1
        if self.delay_retry_resolution and request.url.path == "/v1/scope-bindings/resolve":
            await asyncio.sleep(1.2)
        response = await call_next(request)
        if delay_prepare:
            await asyncio.sleep(SLOW_HOOK_RESPONSE_SECONDS)
        if delay_capture:
            # Real capture commits before its receipt exceeds the shared budget
            # left after the first prepare reaches its 3-second request limit.
            await asyncio.sleep(1.2)
        if is_flush and self.slow_flush_receipt:
            # The real Server commits before the response exceeds Stop's 800 ms budget.
            await asyncio.sleep(1.2)
        return response


@pytest.mark.parametrize(
    (
        "processing_delay",
        "binding_delay",
        "slow_flush_receipt",
        "slow_retry_resolution",
        "slow_initial_prepare",
        "slow_initial_capture_receipt",
    ),
    [
        (0, 0, False, False, False, False),
        (0, 0, True, False, False, False),
        (0, 0, True, True, False, False),
        (0, 0, False, False, True, False),
        (0, 0, False, False, True, True),
        (1.2, 0, False, False, False, False),
        (0, SLOW_HOOK_RESPONSE_SECONDS, False, False, False, False),
    ],
)
def test_zcode_source_is_processed_and_recalled_in_a_new_session(
    tmp_path: Path,
    monkeypatch,
    processing_delay,
    binding_delay,
    slow_flush_receipt,
    slow_retry_resolution,
    slow_initial_prepare,
    slow_initial_capture_receipt,
    hook_timeline,
) -> None:
    monkeypatch.setenv("ZCODE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the ZCode Hook")
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'zcode.db'}"), mcp=McpConfig(enabled=False)
        ),
        candidate_pipeline=atomic_memory_pipeline(DeterministicSourcePipeline(processing_delay)),
    )
    binding_mutations = _observe_binding_replies(app, binding_delay)
    boundary = _HookBoundaryFaults(slow_flush_receipt, slow_initial_prepare, slow_initial_capture_receipt)
    app.middleware("http")(boundary)

    if not slow_initial_prepare:
        app.middleware("http")(_delay_first_capture_response())
    app.middleware("http")(_http_timing(hook_timeline))

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        wait_for_server_startup(server, thread)
        base_url = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=base_url, timeout=10) as client:
            created = client.post(
                "/v1/scopes",
                json={
                    "title": "ZCode source acceptance",
                    "summary": "Isolated Hook and Server chain",
                    "idempotency_key": "zcode-source-acceptance",
                },
            )
            created.raise_for_status()
            scope_id = created.json()["scope_id"]
            environment = dict(os.environ)
            environment.pop("POWERCONTEXT_ZCODE_SCOPE_ID", None)
            environment.pop("ZCODE_SESSION_ID", None)
            environment["POWERCONTEXT_ZCODE_SERVER_URL"] = base_url

            _exercise_scope_bindings(
                client,
                node,
                environment,
                scope_id,
                binding_mutations,
                binding_delay,
                slow_initial_prepare,
                slow_initial_capture_receipt,
                hook_timeline,
            )
            assert boundary.capture_requests == 1, (
                "An unknown capture receipt must never replay its write automatically"
            )

            first = _invoke_hook(
                node=node,
                base_url=base_url,
                scope_id=scope_id,
                session_id="old-session",
                turn_id="turn-1",
                prompt="The staging deployment color is teal-731.",
                record=hook_timeline,
            )
            assert scope_id in first["hookSpecificOutput"]["additionalContext"]
            assert "teal-731" not in first["hookSpecificOutput"]["additionalContext"]
            stop_input = json.dumps({
                "hookEventName": "Stop",
                "cwd": str(HOOK.parents[5]),
                "sessionId": "old-session",
                "stopHookActive": False,
            })
            stop_environment = {
                **environment,
                "POWERCONTEXT_ZCODE_SCOPE_ID": scope_id,
                "POWERCONTEXT_ZCODE_BOUNDARY_FLUSH": "true",
            }
            # The plugin refuses a claim in the last second of its five-second slot.
            # Reserve the whole child-process timeout so startup and scope resolution
            # can use their budgets without reaching that part of the slot.
            while (remaining := 5 - time.time() % 5) < STOP_PROCESS_TIMEOUT_SECONDS + 1:
                time.sleep(remaining)
            hook_timeline("stop_start")
            stopped = subprocess.run(
                [node, str(HOOK.parent / "stop.mjs")],
                input=stop_input,
                env=stop_environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=STOP_PROCESS_TIMEOUT_SECONDS,
            )
            hook_timeline("stop_end", returncode=stopped.returncode)
            assert stopped.returncode == 0, stopped.stderr
            assert json.loads(stopped.stdout) == {}
            status = subprocess.run(
                [
                    node,
                    str(HOOK.parent.parent / "scripts/status.mjs"),
                    "--cwd",
                    str(HOOK.parents[5]),
                    "--session-id",
                    "old-session",
                ],
                env={
                    **environment,
                    "POWERCONTEXT_ZCODE_SCOPE_ID": scope_id,
                    "POWERCONTEXT_ZCODE_BOUNDARY_FLUSH": "true",
                },
                text=True,
                capture_output=True,
                check=False,
                timeout=10,
            )
            assert status.returncode == 0, status.stdout + status.stderr
            result = json.loads(status.stdout)
            observation = result["observation"]
            assert observation["event"] == "Stop", (observation["event"], stopped.stderr, result)
            flush = observation["stages"]["flush"]
            assert flush["state"] in {"cursor_reached", "unknown"}, (flush, stopped.stderr, result)
            if processing_delay or slow_flush_receipt:
                assert flush["state"] == "unknown", result
            if flush["state"] == "unknown":
                assert flush["code"] == "timeout", result
                pending = result["pending"]["scopes"]
                assert len(pending) == 1 and pending[0]["scope_id"] == scope_id, result
                assert pending[0]["unknown_flush_paused"] is True, result
                assert pending[0]["receipt_count"] == 1, result
                assert pending[0]["target_position"] == flush["source_position"], result
                boundary.delay_retry_resolution = slow_retry_resolution
                retried = subprocess.run(
                    stopped.args,
                    input=stop_input,
                    env=stop_environment,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=STOP_PROCESS_TIMEOUT_SECONDS,
                )
                boundary.delay_retry_resolution = False
                assert retried.returncode == 0 and json.loads(retried.stdout) == {}, retried.stderr
                # Scope resolution shares Stop's network budget and can time out before
                # the local pause is read. The durable pause and no replay are the contract.
                retried_status = subprocess.run(
                    status.args,
                    env=stop_environment,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                assert retried_status.returncode == 0, retried_status.stderr
                retained = json.loads(retried_status.stdout)["pending"]["scopes"]
                assert len(retained) == 1 and retained[0]["scope_id"] == scope_id, retained
                assert retained[0]["unknown_flush_paused"] is True, retained
                assert retained[0]["receipt_count"] == 1, retained
                assert retained[0]["target_position"] == flush["source_position"], retained
            else:
                assert result["pending"]["scopes"] == []
            # Stop is time-bounded, not a guarantee of completed processing.
            # Verify committed memory independently, without replaying the flush.
            generated = _wait_for_processed_memory(client, scope_id, "teal-731")
            assert boundary.flush_requests == 1, "An unknown Stop must never replay its mutation automatically"
            captured = client.get(f"/v1/scopes/{scope_id}/sources").json()["items"]
            reference = generated["artifact"]
            revision = client.get(
                f"/v1/scopes/{scope_id}/artifacts/{reference['family']}/{reference['artifact_id']}"
                f"/revisions/{reference['revision']}"
            )
            revision.raise_for_status()
            assert revision.json()["sources"] == [
                {
                    "source_type": "content",
                    "source_id": captured[0]["source_id"],
                    "locator": {"kind": "sequence", "sequence": captured[0]["position"]},
                }
            ]

            second = _invoke_hook(
                node=node,
                base_url=base_url,
                scope_id=scope_id,
                session_id="new-session",
                turn_id="turn-1",
                prompt="What is the staging deployment color?",
                record=hook_timeline,
            )
            assert "teal-731" in second["hookSpecificOutput"]["additionalContext"]
            status = subprocess.run(
                [
                    node,
                    str(HOOK.parent.parent / "scripts/status.mjs"),
                    "--cwd",
                    str(HOOK.parents[5]),
                    "--session-id",
                    "new-session",
                ],
                env={**environment, "POWERCONTEXT_ZCODE_SCOPE_ID": scope_id},
                text=True,
                capture_output=True,
                check=False,
                timeout=10,
            )
            assert status.returncode == 0, status.stderr + status.stdout
            observation = json.loads(status.stdout)["observation"]
            assert observation["scope_id"] == scope_id
            assert observation["stages"]["prepare"]["state"] == "ready"
            assert observation["stages"]["capture"]["state"] == "accepted"
            accepted_position = observation["stages"]["capture"]["source_position"]
            persisted = client.get(f"/v1/scopes/{scope_id}/sources").json()["items"]
            assert any(source["position"] == accepted_position for source in persisted)
            assert "teal-731" not in status.stdout
            _invoke_hook(
                node=node,
                base_url=base_url,
                scope_id=scope_id,
                session_id="old-session",
                turn_id="turn-1",
                prompt="The staging deployment color is teal-731.",
                record=hook_timeline,
            )
            sources = client.get(f"/v1/scopes/{scope_id}/sources")
            sources.raise_for_status()
            assert len(sources.json()["items"]) == 2
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        hook_timeline("test_end")
        assert not thread.is_alive()
        listener.close()
