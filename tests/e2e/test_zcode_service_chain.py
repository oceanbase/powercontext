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
from concurrent.futures import ThreadPoolExecutor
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


@pytest.fixture
def hook_timeline(request: pytest.FixtureRequest):
    """Expose content-free HTTP and child-process timings when the chain fails."""
    events: list[dict[str, Any]] = []
    lock = threading.Lock()
    started = time.monotonic()
    reported = 0

    def record(event: str, **details: Any) -> None:
        nonlocal reported
        with lock:
            events.append({"event": event, "elapsed_ms": round((time.monotonic() - started) * 1_000, 2), **details})
            if event == "test_end":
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
    plugin_data: Path,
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
    environment.update(POWERCONTEXT_ZCODE_SERVER_URL=base_url, ZCODE_PLUGIN_DATA=str(plugin_data))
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


def _run_scope(
    node: str, environment: dict[str, str], action: str, *extra: str, session_id: str = "binding-probe"
) -> dict[str, Any]:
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
                session_id,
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


def _run_status(node: str, environment: dict[str, str], session_id: str) -> dict[str, Any]:
    status = subprocess.run(
        [
            node,
            str(HOOK.parent.parent / "scripts/status.mjs"),
            "--cwd",
            str(HOOK.parents[5]),
            "--session-id",
            session_id,
        ],
        env=environment,
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert status.returncode == 0, status.stdout + status.stderr
    return json.loads(status.stdout)


def _wait_for_stop_lease_window() -> None:
    remaining = 5 - time.time() % 5
    if remaining < 1.5:
        time.sleep(remaining + 0.05)


def _create_scope(client: httpx.Client, title: str, key: str) -> str:
    created = client.post(
        "/v1/scopes",
        json={"title": title, "summary": "Isolated Hook and Server chain", "idempotency_key": key},
    )
    created.raise_for_status()
    return created.json()["scope_id"]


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


class _ScopedFaultController:
    """Route fault delays by scope ID or mutation flag so scenarios share one live Server."""

    def __init__(self) -> None:
        self.binding_delay = 0.0
        self.binding_mutations: list[tuple[str, dict[str, Any]]] = []
        self.slow_capture_scopes: set[str] = set()
        self.slow_prepare_scopes: set[str] = set()
        self.slow_shared_capture_scopes: set[str] = set()
        self.slow_flush_scopes: set[str] = set()
        self.delay_retry_resolution = False
        self.capture_counts: dict[str, int] = {}
        self.flush_counts: dict[str, int] = {}

    _INSPECTED_PATHS = frozenset({
        "/v1/scope-bindings",
        "/v1/scope-bindings/clear",
        "/v1/context/prepare",
        "/v1/sources/content",
        "/v1/memory/flush",
    })

    def _consume_flag(self, scopes: set[str], scope_id: str | None) -> bool:
        if scope_id is None or scope_id not in scopes:
            return False
        scopes.discard(scope_id)
        return True

    async def _inspect_request(self, request) -> tuple[str | None, bool]:
        path = request.url.path
        if request.method not in {"POST", "PUT"} or path not in self._INSPECTED_PATHS:
            return None, False
        payload = await request.json()
        scope_id = payload.get("scope_id")
        if path in {"/v1/scope-bindings", "/v1/scope-bindings/clear"} and payload["key"]["kind"] == "workspace":
            self.binding_mutations.append((path, payload))
            return scope_id, True
        if path == "/v1/sources/content" and scope_id is not None:
            self.capture_counts[scope_id] = self.capture_counts.get(scope_id, 0) + 1
        elif path == "/v1/memory/flush" and scope_id is not None:
            self.flush_counts[scope_id] = self.flush_counts.get(scope_id, 0) + 1
        return scope_id, False

    def _response_delay(self, path: str, scope_id: str | None, workspace_mutation: bool) -> float:
        delay = self.binding_delay if workspace_mutation else 0.0
        if path == "/v1/sources/content":
            if self._consume_flag(self.slow_capture_scopes, scope_id):
                # The source commits before this delay. The Hook must report an
                # unknown receipt, and the caller must verify the committed source.
                delay += SLOW_HOOK_RESPONSE_SECONDS
            if self._consume_flag(self.slow_shared_capture_scopes, scope_id):
                # Real capture commits before its receipt exceeds the shared budget
                # left after the first prepare reaches its 3-second request limit.
                delay += 1.2
        elif path == "/v1/context/prepare" and self._consume_flag(self.slow_prepare_scopes, scope_id):
            delay += SLOW_HOOK_RESPONSE_SECONDS
        elif path == "/v1/memory/flush" and scope_id in self.slow_flush_scopes:
            # The real Server commits before the response exceeds Stop's 800 ms budget.
            delay += 1.2
        return delay

    async def __call__(self, request, call_next):
        path = request.url.path
        scope_id, workspace_mutation = await self._inspect_request(request)
        delay = self._response_delay(path, scope_id, workspace_mutation)
        if self.delay_retry_resolution and path == "/v1/scope-bindings/resolve":
            await asyncio.sleep(1.2)
        response = await call_next(request)
        if delay:
            await asyncio.sleep(delay)
        return response


def _base_environment(base_url: str, plugin_data: Path) -> dict[str, str]:
    environment = dict(os.environ)
    environment.pop("POWERCONTEXT_ZCODE_SCOPE_ID", None)
    environment.pop("ZCODE_SESSION_ID", None)
    environment["POWERCONTEXT_ZCODE_SERVER_URL"] = base_url
    environment["ZCODE_PLUGIN_DATA"] = str(plugin_data)
    return environment


def _exercise_unknown_stop_flush(
    *,
    client: httpx.Client,
    node: str,
    base_url: str,
    plugin_data: Path,
    scope_id: str,
    session_id: str,
    deployment_color: str,
    faults: _ScopedFaultController,
    hook_timeline,
    check_slow_retry_resolution: bool = False,
) -> None:
    environment = _base_environment(base_url, plugin_data)
    _invoke_hook(
        node=node,
        base_url=base_url,
        plugin_data=plugin_data,
        scope_id=scope_id,
        session_id=session_id,
        turn_id="turn-1",
        prompt=f"The staging deployment color is {deployment_color}.",
        record=hook_timeline,
    )
    _wait_for_stop_lease_window()
    stop_input = json.dumps({
        "hookEventName": "Stop",
        "cwd": str(HOOK.parents[5]),
        "sessionId": session_id,
        "stopHookActive": False,
    })
    stop_environment = {
        **environment,
        "POWERCONTEXT_ZCODE_SCOPE_ID": scope_id,
        "POWERCONTEXT_ZCODE_BOUNDARY_FLUSH": "true",
    }
    stop_cmd = [node, str(HOOK.parent / "stop.mjs")]
    stopped = subprocess.run(
        stop_cmd,
        input=stop_input,
        env=stop_environment,
        text=True,
        capture_output=True,
        check=False,
        timeout=2,
    )
    assert stopped.returncode == 0, stopped.stderr
    assert json.loads(stopped.stdout) == {}

    result = _run_status(node, stop_environment, session_id)
    flush = result["observation"]["stages"]["flush"]
    assert flush["state"] == "unknown" and flush["code"] == "timeout", result
    pending = result["pending"]["scopes"]
    assert len(pending) == 1 and pending[0]["scope_id"] == scope_id, result
    assert pending[0]["unknown_flush_paused"] is True, result
    assert pending[0]["receipt_count"] == 1, result
    assert pending[0]["target_position"] == flush["source_position"], result

    retry_modes = (False, True) if check_slow_retry_resolution else (False,)
    for slow_resolution in retry_modes:
        faults.delay_retry_resolution = slow_resolution
        try:
            retried = subprocess.run(
                stop_cmd,
                input=stop_input,
                env=stop_environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=2,
            )
        finally:
            faults.delay_retry_resolution = False
        assert retried.returncode == 0 and json.loads(retried.stdout) == {}, retried.stderr
        # Scope resolution shares Stop's network budget and can time out before
        # the local pause is read. The durable pause and no replay are the contract.
        retained = _run_status(node, stop_environment, session_id)["pending"]["scopes"]
        assert len(retained) == 1 and retained[0]["scope_id"] == scope_id, retained
        assert retained[0]["unknown_flush_paused"] is True, retained
        assert retained[0]["receipt_count"] == 1, retained
        assert retained[0]["target_position"] == flush["source_position"], retained

    # Stop is time-bounded, not a guarantee of completed processing.
    # Verify committed memory independently, without replaying the flush.
    _wait_for_processed_memory(client, scope_id, deployment_color)
    assert faults.flush_counts.get(scope_id, 0) == 1, "An unknown Stop must never replay its mutation automatically"


def _exercise_slow_prepare_scenario(
    *,
    base_url: str,
    node: str,
    plugin_data: Path,
    session_id: str,
    session_scope: str,
    slow_capture_receipt: bool,
    faults: _ScopedFaultController,
    hook_timeline,
) -> None:
    environment = _base_environment(base_url, plugin_data)
    probe = _invoke_hook(
        node=node,
        base_url=base_url,
        plugin_data=plugin_data,
        scope_id=None,
        session_id=session_id,
        turn_id="probe-1",
        prompt="Scope binding synthetic probe.",
        record=hook_timeline,
        allowed_timeout_stages=("capture", "prepare"),
    )
    assert session_scope in probe["hookSpecificOutput"]["additionalContext"]
    with httpx.Client(base_url=base_url, timeout=10) as client:
        probe_sources = client.get(f"/v1/scopes/{session_scope}/sources")
        probe_sources.raise_for_status()
        assert len(probe_sources.json()["items"]) == 1
        result = _run_status(node, environment, session_id)
        stages = result["observation"]["stages"]
        assert stages["prepare"]["state"] == "failed"
        assert stages["prepare"]["code"] == "timeout"
        if slow_capture_receipt:
            assert stages["capture"]["state"] == "unknown", result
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
        assert faults.capture_counts.get(session_scope, 0) == 1


def _exercise_slow_workspace_binding(
    *,
    base_url: str,
    node: str,
    plugin_data: Path,
    scope_id: str,
    faults: _ScopedFaultController,
) -> None:
    environment = _base_environment(base_url, plugin_data)
    with httpx.Client(base_url=base_url, timeout=10) as client:
        binding = _run_scope(node, environment, "bind", "--scope-id", scope_id, session_id="slow-binding-probe")
        assert binding["status"] == "failed" and binding["binding"]["status"] == "unknown", binding
        _wait_for_workspace_binding(client, faults.binding_mutations, scope_id)
        assert len(faults.binding_mutations) == 1
        assert faults.binding_mutations[0][0] == "/v1/scope-bindings"

        unbinding = _run_scope(node, environment, "unbind", session_id="slow-binding-probe")
        assert unbinding["status"] == "failed" and unbinding["binding"]["status"] == "unknown", unbinding
        _wait_for_workspace_binding(client, faults.binding_mutations, None)
        assert [path for path, _ in faults.binding_mutations] == ["/v1/scope-bindings", "/v1/scope-bindings/clear"]
        assert faults.binding_mutations[0][1]["key"]["integration"] == "shared"
        assert faults.binding_mutations[0][1]["key"] == faults.binding_mutations[1][1]["key"]


def test_zcode_source_is_processed_and_recalled_in_a_new_session(
    tmp_path: Path,
    hook_timeline,
) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the ZCode Hook")
    pipeline = DeterministicSourcePipeline(delay=0)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'zcode.db'}"), mcp=McpConfig(enabled=False)
        ),
        candidate_pipeline=atomic_memory_pipeline(pipeline),
    )
    faults = _ScopedFaultController()
    app.middleware("http")(faults)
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
            # --- 1. Full end-to-end chain: workspace/session binding, unknown capture receipt,
            # Stop flush, memory lineage, new-session recall, and duplicate turn idempotency. ---
            primary_data = tmp_path / "plugin-data-primary"
            primary_env = _base_environment(base_url, primary_data)
            scope_id = _create_scope(client, "ZCode source acceptance", "zcode-source-acceptance")
            binding = _run_scope(node, primary_env, "bind", "--scope-id", scope_id)
            assert binding["status"] == "resolved" and binding["scope_id"] == scope_id, binding
            _wait_for_workspace_binding(client, faults.binding_mutations, scope_id)
            assert len(faults.binding_mutations) == 1 and faults.binding_mutations[0][0] == "/v1/scope-bindings"

            session_scope = _create_scope(client, "Session binding probe", "zcode-session-binding-probe")
            client.put(
                "/v1/scope-bindings",
                json={
                    "key": {"integration": "zcode", "kind": "session", "external_id": "binding-probe"},
                    "scope_id": session_scope,
                },
            ).raise_for_status()
            assert _run_scope(node, primary_env, "resolve")["scope_id"] == session_scope

            faults.slow_capture_scopes.add(session_scope)
            probe = _invoke_hook(
                node=node,
                base_url=base_url,
                plugin_data=primary_data,
                scope_id=None,
                session_id="binding-probe",
                turn_id="probe-1",
                prompt="Scope binding synthetic probe.",
                record=hook_timeline,
                allowed_timeout_stages=("capture",),
            )
            assert session_scope in probe["hookSpecificOutput"]["additionalContext"]
            probe_sources = client.get(f"/v1/scopes/{session_scope}/sources")
            probe_sources.raise_for_status()
            assert len(probe_sources.json()["items"]) == 1
            assert faults.capture_counts.get(session_scope, 0) == 1, (
                "An unknown capture receipt must never replay its write automatically"
            )

            unbinding = _run_scope(node, primary_env, "unbind")
            assert unbinding["status"] == "resolved" and unbinding["scope_id"] == session_scope, unbinding
            _wait_for_workspace_binding(client, faults.binding_mutations, None)
            assert [path for path, _ in faults.binding_mutations] == [
                "/v1/scope-bindings",
                "/v1/scope-bindings/clear",
                "/v1/scope-bindings/clear",
            ]
            assert faults.binding_mutations[0][1]["key"]["integration"] == "shared"
            assert faults.binding_mutations[0][1]["key"] == faults.binding_mutations[1][1]["key"]
            assert faults.binding_mutations[2][1]["key"] == {
                **faults.binding_mutations[0][1]["key"],
                "integration": "zcode",
            }

            first = _invoke_hook(
                node=node,
                base_url=base_url,
                plugin_data=primary_data,
                scope_id=scope_id,
                session_id="old-session",
                turn_id="turn-1",
                prompt="The staging deployment color is teal-731.",
                record=hook_timeline,
            )
            assert scope_id in first["hookSpecificOutput"]["additionalContext"]
            assert "teal-731" not in first["hookSpecificOutput"]["additionalContext"]

            _wait_for_stop_lease_window()
            stop_input = json.dumps({
                "hookEventName": "Stop",
                "cwd": str(HOOK.parents[5]),
                "sessionId": "old-session",
                "stopHookActive": False,
            })
            stop_env = {
                **primary_env,
                "POWERCONTEXT_ZCODE_SCOPE_ID": scope_id,
                "POWERCONTEXT_ZCODE_BOUNDARY_FLUSH": "true",
            }
            stopped = subprocess.run(
                [node, str(HOOK.parent / "stop.mjs")],
                input=stop_input,
                env=stop_env,
                text=True,
                capture_output=True,
                check=False,
                timeout=2,
            )
            assert stopped.returncode == 0, stopped.stderr
            assert json.loads(stopped.stdout) == {}
            status_doc = _run_status(node, stop_env, "old-session")
            assert status_doc["observation"]["stages"]["flush"]["state"] == "cursor_reached", status_doc
            assert status_doc["pending"]["scopes"] == []

            generated = _wait_for_processed_memory(client, scope_id, "teal-731")
            assert faults.flush_counts.get(scope_id, 0) == 1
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
                plugin_data=primary_data,
                scope_id=scope_id,
                session_id="new-session",
                turn_id="turn-1",
                prompt="What is the staging deployment color?",
                record=hook_timeline,
            )
            assert "teal-731" in second["hookSpecificOutput"]["additionalContext"]
            recall_status = _run_status(node, {**primary_env, "POWERCONTEXT_ZCODE_SCOPE_ID": scope_id}, "new-session")
            observation = recall_status["observation"]
            assert observation["scope_id"] == scope_id
            assert observation["stages"]["prepare"]["state"] == "ready"
            assert observation["stages"]["capture"]["state"] == "accepted"
            accepted_position = observation["stages"]["capture"]["source_position"]
            persisted = client.get(f"/v1/scopes/{scope_id}/sources").json()["items"]
            assert any(source["position"] == accepted_position for source in persisted)
            assert "teal-731" not in json.dumps(recall_status)

            _invoke_hook(
                node=node,
                base_url=base_url,
                plugin_data=primary_data,
                scope_id=scope_id,
                session_id="old-session",
                turn_id="turn-1",
                prompt="The staging deployment color is teal-731.",
                record=hook_timeline,
            )
            sources = client.get(f"/v1/scopes/{scope_id}/sources")
            sources.raise_for_status()
            assert len(sources.json()["items"]) == 2

            # --- 2. Stop timeout faults (run serially to protect the 800 ms Stop budget). ---
            slow_flush_scope = _create_scope(client, "Slow flush receipt", "zcode-slow-flush-receipt")
            faults.slow_flush_scopes.add(slow_flush_scope)
            _exercise_unknown_stop_flush(
                client=client,
                node=node,
                base_url=base_url,
                plugin_data=tmp_path / "plugin-data-slow-flush",
                scope_id=slow_flush_scope,
                session_id="slow-flush-session",
                deployment_color="amber-412",
                faults=faults,
                hook_timeline=hook_timeline,
                check_slow_retry_resolution=True,
            )

            slow_processing_scope = _create_scope(client, "Slow processing flush", "zcode-slow-processing")
            pipeline.delay = 1.2
            try:
                _exercise_unknown_stop_flush(
                    client=client,
                    node=node,
                    base_url=base_url,
                    plugin_data=tmp_path / "plugin-data-slow-processing",
                    scope_id=slow_processing_scope,
                    session_id="slow-processing-session",
                    deployment_color="coral-908",
                    faults=faults,
                    hook_timeline=hook_timeline,
                )
            finally:
                pipeline.delay = 0

            # --- 3. 3.5-second request-deadline faults overlap while idle in asyncio.sleep. ---
            prepare_only_scope = _create_scope(client, "Slow prepare only", "zcode-slow-prepare-only")
            prepare_and_capture_scope = _create_scope(client, "Slow prepare and capture", "zcode-slow-prepare-capture")
            slow_bind_scope = _create_scope(client, "Slow binding", "zcode-slow-binding")
            for ext_id, target_scope in (
                ("slow-prepare-only", prepare_only_scope),
                ("slow-prepare-capture", prepare_and_capture_scope),
            ):
                client.put(
                    "/v1/scope-bindings",
                    json={
                        "key": {"integration": "zcode", "kind": "session", "external_id": ext_id},
                        "scope_id": target_scope,
                    },
                ).raise_for_status()

            faults.binding_mutations.clear()
            faults.binding_delay = SLOW_HOOK_RESPONSE_SECONDS
            faults.slow_prepare_scopes.update({prepare_only_scope, prepare_and_capture_scope})
            faults.slow_shared_capture_scopes.add(prepare_and_capture_scope)

            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [
                    pool.submit(
                        _exercise_slow_prepare_scenario,
                        base_url=base_url,
                        node=node,
                        plugin_data=tmp_path / "plugin-data-slow-prepare",
                        session_id="slow-prepare-only",
                        session_scope=prepare_only_scope,
                        slow_capture_receipt=False,
                        faults=faults,
                        hook_timeline=hook_timeline,
                    ),
                    pool.submit(
                        _exercise_slow_prepare_scenario,
                        base_url=base_url,
                        node=node,
                        plugin_data=tmp_path / "plugin-data-slow-prepare-capture",
                        session_id="slow-prepare-capture",
                        session_scope=prepare_and_capture_scope,
                        slow_capture_receipt=True,
                        faults=faults,
                        hook_timeline=hook_timeline,
                    ),
                    pool.submit(
                        _exercise_slow_workspace_binding,
                        base_url=base_url,
                        node=node,
                        plugin_data=tmp_path / "plugin-data-slow-binding",
                        scope_id=slow_bind_scope,
                        faults=faults,
                    ),
                ]
                for future in futures:
                    future.result()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        hook_timeline("test_end")
        assert not thread.is_alive()
        listener.close()
