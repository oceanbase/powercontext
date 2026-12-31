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

"""End-to-end acceptance tests against real local PowerContext Server processes."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from typing import Any

import httpx
import pytest

from powercontext.ops import Ops, TargetBinding
from powercontext.service.controller import ServiceController
from powercontext.service.environment import protect_directory, read_protected_file, write_protected_file
from powercontext.service.model import ManagerState, ProbeResult, ProbeState, ServiceError, ServiceTarget
from tests.e2e.server_startup import SERVER_STARTUP_TIMEOUT_SECONDS
from tests.test_ops import _apply_request, _request
from tests.test_service import FakeAdapter

pytestmark = pytest.mark.skipif(
    os.name != "posix",
    reason="Subprocess Server launcher requires POSIX shell script shim",
)


def _unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _LiveProviderState:
    def __init__(self) -> None:
        self.generation_key = "sk-live-generation"
        self.embedding_key = "sk-live-embedding"
        self.chat_models = {"qwen-plus", "qwen-max"}
        self.embedding_models = {"text-embedding-3-small": 4, "text-embedding-3-large": 8}
        self.chat_calls: list[dict[str, Any]] = []
        self.embedding_calls: list[dict[str, Any]] = []


class _LiveProviderHandler(BaseHTTPRequestHandler):
    state: _LiveProviderState

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        del format, args

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        auth = self.headers.get("Authorization", "")
        if path != "/v1/models":
            self._send_json(404, {"error": {"message": "not found"}})
            return
        if auth == f"Bearer {self.state.generation_key}":
            ids = sorted(self.state.chat_models)
        elif auth == f"Bearer {self.state.embedding_key}":
            ids = sorted(self.state.embedding_models)
        else:
            self._send_json(401, {"error": {"message": "invalid api key"}})
            return
        self._send_json(200, {"object": "list", "data": [{"id": model_id} for model_id in ids]})

    def _build_chat_choice(self, payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
        tools = payload.get("tools") or []
        if not tools:
            content = '{"candidates": []}' if "response_format" in payload else "OK"
            return {"role": "assistant", "content": content}, "stop"
        fn = tools[0]["function"]
        props = fn.get("parameters", {}).get("properties", {})
        if "operations" in props:
            args: dict[str, Any] = {"operations": []}
        elif "candidates" in props:
            args = {"candidates": []}
        else:
            args = {}
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"call_{len(self.state.chat_calls)}",
                    "type": "function",
                    "function": {"name": fn["name"], "arguments": json.dumps(args)},
                }
            ],
        }
        return message, "tool_calls"

    def _post_chat(self, payload: dict[str, Any]) -> None:
        if self.headers.get("Authorization", "") != f"Bearer {self.state.generation_key}":
            self._send_json(401, {"error": {"message": "invalid generation api key"}})
            return
        model = payload.get("model", "")
        if model not in self.state.chat_models:
            self._send_json(404, {"error": {"message": "unknown model"}})
            return
        self.state.chat_calls.append({"model": model, "payload": payload})
        message, finish_reason = self._build_chat_choice(payload)
        self._send_json(
            200,
            {
                "id": f"chatcmpl-{len(self.state.chat_calls)}",
                "object": "chat.completion",
                "created": 1,
                "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            },
        )

    def _post_embeddings(self, payload: dict[str, Any]) -> None:
        if self.headers.get("Authorization", "") != f"Bearer {self.state.embedding_key}":
            self._send_json(401, {"error": {"message": "invalid embedding api key"}})
            return
        model = payload.get("model", "")
        if model not in self.state.embedding_models:
            self._send_json(404, {"error": {"message": "unknown embedding model"}})
            return
        self.state.embedding_calls.append({"model": model, "payload": payload})
        dim = self.state.embedding_models[model]
        raw_input = payload.get("input", [""])
        inputs = [raw_input] if isinstance(raw_input, str) else list(raw_input)
        data = []
        for idx, item in enumerate(inputs):
            digest_bytes = hashlib.sha256(str(item).encode("utf-8")).digest()
            raw_vec = [float((digest_bytes[i] % 100) + 1) for i in range(dim)]
            norm = sum(v * v for v in raw_vec) ** 0.5
            vec = [v / norm for v in raw_vec]
            data.append({"object": "embedding", "index": idx, "embedding": vec})
        self._send_json(
            200,
            {
                "object": "list",
                "data": data,
                "model": model,
                "usage": {"prompt_tokens": len(inputs) * 2, "total_tokens": len(inputs) * 2},
            },
        )

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        payload = self._read_json()
        if path == "/v1/chat/completions":
            self._post_chat(payload)
            return
        if path == "/v1/embeddings":
            self._post_embeddings(payload)
            return
        self._send_json(404, {"error": {"message": "unsupported path"}})


def _start_live_provider(state: _LiveProviderState) -> tuple[ThreadingHTTPServer, str]:
    handler_cls = type("BoundLiveProviderHandler", (_LiveProviderHandler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}/v1"


class _RealServerAdapter(FakeAdapter):
    """Test native adapter that spawns and stops a genuine HTTP PowerContext Server process."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.process: subprocess.Popen[bytes] | None = None
        self.log_path = tmp_path / "server.log"
        self.start_error: str | None = None
        self.start_log: str | None = None

    def _log_tail(self, *, limit: int = 4000) -> str:
        try:
            content = self.log_path.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            return f"<cannot read {self.log_path}: {exc}>"
        return content[-limit:] if content else "<empty>"

    def failure_detail(self) -> str:
        start_error = self.start_error or "<none>"
        log_tail = self.start_log if self.start_log is not None else self._log_tail()
        return f"adapter.start_error: {start_error}\nserver.log ({self.log_path}):\n{log_tail}"

    def start(self, *, reload_definition: bool) -> None:
        self.events.append(f"start:{reload_definition}")
        try:
            self._start_server()
        except (ServiceError, OSError) as exc:
            # A config rollback can start the previous definition during the same apply.
            if self.start_error is None:
                self.start_error = str(exc)
                self.start_log = self._log_tail()
            raise

    def _start_server(self) -> None:
        if self.fail_start:
            raise ServiceError("simulated start failure")  # noqa: TRY003
        assert self.definition is not None and self.definition.env_file is not None
        self._terminate_process()
        clean_env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith(("POWERCONTEXT_", "OPENAI_", "ANTHROPIC_"))
        }
        executable = str(Path(sys.executable).parent / "powercontext")
        with self.log_path.open("ab") as log_file:
            self.process = subprocess.Popen(
                [executable, "server", "run", "--env-file", self.definition.env_file.path],
                env=clean_env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        endpoint = self.definition.endpoint
        deadline = time.monotonic() + SERVER_STARTUP_TIMEOUT_SECONDS
        with httpx.Client(trust_env=False, timeout=2.0) as client:
            while time.monotonic() < deadline:
                exit_code = self.process.poll()
                if exit_code is not None:
                    reason = f"Server exited unexpectedly (exit={exit_code})"
                    raise ServiceError(reason)
                try:
                    if client.get(f"{endpoint}/health/ready").status_code == 200:
                        self.manager = ManagerState.ACTIVE
                        self.loaded_definition = self.definition
                        return
                except httpx.TransportError:
                    pass
                time.sleep(0.1)
        self._terminate_process()
        reason = f"Server failed readiness timeout ({SERVER_STARTUP_TIMEOUT_SECONDS:g}s)"
        raise ServiceError(reason)

    def stop(self) -> None:
        self.events.append("stop")
        self._terminate_process()
        self.manager = ManagerState.INACTIVE
        self.loaded_definition = None

    def _terminate_process(self) -> None:
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.process = None


def _live_probe(adapter: _RealServerAdapter):
    def probe(_endpoint: str, _timeout: float = 2.0) -> ProbeResult:
        if adapter.process is not None and adapter.process.poll() is None and adapter.manager is ManagerState.ACTIVE:
            return ProbeResult(ProbeState.LIVE, "ready")
        return ProbeResult(ProbeState.UNREACHABLE, "stopped")

    return probe


def _step_failure(step: str, result: dict[str, Any], adapter: _RealServerAdapter) -> str:
    """Format full Ops failure result and adapter log tail as a single string for pytest."""
    rendered_result = json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False, default=str)
    return f"Ops step {step!r} failed:\n{rendered_result}\n\n{adapter.failure_detail()}"


def _http_failure(response: httpx.Response, adapter: _RealServerAdapter) -> str:
    return f"HTTP {response.status_code}:\n{response.text}\nserver.log ({adapter.log_path}):\n{adapter._log_tail()}"


def _plan_step(
    ops: Ops,
    adapter: _RealServerAdapter,
    operation: str,
    *,
    retry_admission: bool = False,
    **options: Any,
) -> dict[str, Any]:
    """Build an Ops plan and include live diagnostics if preflight fails."""
    attempts = 5 if retry_admission else 1
    for attempt in range(attempts):
        result = ops.handle(_request("preflight", operation=operation, options=options))
        if result["outcome"] == "succeeded":
            adapter.start_error = None  # The upcoming apply gets its own startup diagnostics.
            adapter.start_log = None
            return result["plan"]
        code = (result.get("error") or {}).get("code")
        if code != "database_changed_during_admission" or attempt + 1 == attempts:
            raise AssertionError(_step_failure(f"preflight:{operation}", result, adapter))
        time.sleep(0.25)
    raise AssertionError("unreachable")


def _build_live_workspace(tmp_path: Path, name: str, port: int, *, start_immediately: bool = True):
    root = protect_directory(tmp_path / name, create=True)
    data_dir = protect_directory(root / "data", create=True)
    executable = root / "server-python"
    executable.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
    executable.chmod(0o700)
    env_file = root / "server.env"
    write_protected_file(
        env_file,
        (
            f"POWERCONTEXT_HOME={data_dir}\n"
            "POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.1\n"
            f"POWERCONTEXT_SERVER_HTTP_PORT={port}\n"
            "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\n"
            f"POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{data_dir / 'powercontext.db'}\n"
            "POWERCONTEXT_SERVER_MCP_ENABLED=false\n"
        ).encode(),
    )
    target = TargetBinding("personal", str(executable), version("powercontext"), str(env_file), True)
    adapter = _RealServerAdapter(root)
    probe = _live_probe(adapter)
    controller = ServiceController(
        adapter,
        target=ServiceTarget(target.python_executable, target.package_version),
        probe=probe,
        readiness_probe=probe,
    )
    ops = Ops(target, root / "operations", controller=controller)
    if not start_immediately:
        adapter.write(adapter.render(controller.preview_definition(env_file)))
        controller.maintenance_path.write_text('{"phase":"manual_stopped"}', encoding="utf-8")
        return target, adapter, ops, data_dir, env_file, f"http://127.0.0.1:{port}"
    register_result = ops.handle(_apply_request(_plan_step(ops, adapter, "register"), "register-init"))
    assert register_result["outcome"] == "succeeded", _step_failure("register-init", register_result, adapter)
    return target, adapter, ops, data_dir, env_file, f"http://127.0.0.1:{port}"


def _reopen_ops(root: Path, target: TargetBinding, adapter: _RealServerAdapter) -> Ops:
    return Ops(
        target,
        root / "operations",
        controller=ServiceController(
            adapter,
            target=ServiceTarget(target.python_executable, target.package_version),
            probe=_live_probe(adapter),
            readiness_probe=_live_probe(adapter),
        ),
    )


def test_real_server_model_persistence_generation_embedding_and_model_free_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in tuple(os.environ):
        if key == "POWERCONTEXT_HOME" or key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)

    provider_state = _LiveProviderState()
    provider_server, provider_url = _start_live_provider(provider_state)

    # Workspace A: Model-free live Server -> Basic Memory works -> #2618: adopts a generation model, Memories kept.
    modelfree_target, modelfree_adapter, modelfree_ops, _modelfree_data, _env_a, modelfree_url = _build_live_workspace(
        tmp_path, "live-modelfree", _unused_port()
    )
    # Workspace B: Fresh uninitialized DB configured with generation -> online model updates -> failure rollback -> readback.
    gen_target, gen_adapter, gen_ops, gen_data, _env_b, gen_url = _build_live_workspace(
        tmp_path, "live-generation", _unused_port(), start_immediately=False
    )
    # Workspace C: Fresh uninitialized DB configured independently with embedding ONLY -> real vector search -> readback.
    emb_target, emb_adapter, emb_ops, emb_data, _env_c, emb_url = _build_live_workspace(
        tmp_path, "live-embedding", _unused_port(), start_immediately=False
    )

    try:
        # --- Workspace A (AC 3): Basic Memory without model + #2618: model-free DB with Memories adopts a model ---
        with httpx.Client(base_url=modelfree_url, trust_env=False, timeout=15.0) as client:
            caps_response = client.get("/v1/capabilities")
            caps = caps_response.json()
            assert caps["memory_extraction"] is False, _http_failure(caps_response, modelfree_adapter)
            assert set(caps["search_modes"]) == {"auto", "fts"}, _http_failure(caps_response, modelfree_adapter)

            scope_a = client.get("/v1/scopes/default").json()["scope_id"]
            seeded = client.post(
                f"/v1/scopes/{scope_a}/artifacts",
                json={
                    "family": "atomic-memory",
                    "content": {"kind": "fact", "text": "Basic SQLite memory works without a model."},
                },
            )
            assert seeded.status_code == 201, seeded.text
            fts_hit = client.post(
                f"/v1/scopes/{scope_a}/artifacts/atomic-memory/search",
                json={"query": "Basic SQLite memory", "mode": "text"},
            )
            assert fts_hit.status_code == 200 and fts_hit.json()["results"], _http_failure(fts_hit, modelfree_adapter)

        assert modelfree_adapter.definition is not None and modelfree_adapter.definition.env_file is not None
        working_modelfree_env = read_protected_file(Path(modelfree_adapter.definition.env_file.path)).content
        # Admission reads a snapshot. The Server adopts the added capabilities when it restarts, so nothing blocks.
        modelfree_plan = _plan_step(
            modelfree_ops,
            modelfree_adapter,
            "config_apply",
            retry_admission=True,
            generation_model="qwen-plus",
            generation_base_url=provider_url,
            generation_protocol="openai_chat",
            restart=True,
        )
        # The preflight changed nothing: the model-free Server keeps serving the Memories it stored.
        assert read_protected_file(Path(modelfree_adapter.definition.env_file.path)).content == working_modelfree_env
        with httpx.Client(base_url=modelfree_url, trust_env=False, timeout=15.0) as client:
            still_works = client.post(
                f"/v1/scopes/{scope_a}/artifacts/atomic-memory/search",
                json={"query": "Basic SQLite", "mode": "text"},
            )
            assert still_works.status_code == 200 and len(still_works.json()["results"]) == 1, _http_failure(
                still_works, modelfree_adapter
            )

        # The restarted Server recorded the capabilities itself. The Memory stored without a model is still found.
        modelfree_apply = modelfree_ops.handle({
            **_apply_request(modelfree_plan, "apply-modelfree-generation"),
            "secrets": {"generation_api_key": provider_state.generation_key},
        })
        assert modelfree_apply["outcome"] == "succeeded", _step_failure(
            "apply-modelfree-generation", modelfree_apply, modelfree_adapter
        )
        with httpx.Client(base_url=modelfree_url, trust_env=False, timeout=15.0) as client:
            assert client.get("/v1/capabilities").json()["memory_extraction"] is True
            remembered = client.post(
                f"/v1/scopes/{scope_a}/artifacts/atomic-memory/search",
                json={"query": "Basic SQLite", "mode": "text"},
            )
            assert remembered.status_code == 200 and "Basic SQLite memory works without a model." in remembered.text

        # --- Workspace B (AC 1 & AC 2 - Generation): verify -> apply -> start -> real generation request -> update -> readback ---
        gen_check = gen_ops.handle(
            _request(
                "model_check",
                capability="generation",
                protocol="openai_chat",
                endpoint=provider_url,
                model="qwen-plus",
                secrets={"api_key": provider_state.generation_key},
            )
        )
        assert gen_check["outcome"] == "succeeded" and gen_check["model_check"]["model_validated"] is True, (
            _step_failure("model-check-gen-b", gen_check, gen_adapter)
        )
        gen_plan = _plan_step(
            gen_ops,
            gen_adapter,
            "config_apply",
            generation_model="qwen-plus",
            generation_base_url=provider_url,
            generation_protocol="openai_chat",
            restart=True,
        )
        gen_apply = gen_ops.handle({
            **_apply_request(gen_plan, "apply-gen-b"),
            "secrets": {"generation_api_key": provider_state.generation_key},
        })
        assert gen_apply["outcome"] == "succeeded", _step_failure("apply-gen-b", gen_apply, gen_adapter)
        gen_start = gen_ops.handle(_apply_request(_plan_step(gen_ops, gen_adapter, "start"), "start-gen-b"))
        assert gen_start["outcome"] == "succeeded", _step_failure("start-gen-b", gen_start, gen_adapter)

        with httpx.Client(base_url=gen_url, trust_env=False, timeout=15.0) as client:
            gen_caps = client.get("/v1/capabilities")
            assert gen_caps.json()["memory_extraction"] is True, _http_failure(gen_caps, gen_adapter)
            scope_b = client.get("/v1/scopes/default").json()["scope_id"]
            note = client.post(
                "/v1/sources/content",
                json={"scope_id": scope_b, "source_id": "note-gen-1", "content": "Workspace B uses qwen-plus."},
            )
            assert note.is_success, note.text
            flushed = client.post("/v1/memory/flush", json={"scope_id": scope_b})
            assert flushed.status_code == 200, (
                f"{_http_failure(flushed, gen_adapter)}\nprovider chat calls: {provider_state.chat_calls}"
            )
        assert any(call["model"] == "qwen-plus" for call in provider_state.chat_calls)

        # Online switch to qwen-max using stored env credential on the running Server.
        switch_plan = _plan_step(
            gen_ops,
            gen_adapter,
            "config_apply",
            retry_admission=True,
            generation_model="qwen-max",
            generation_base_url=provider_url,
            generation_protocol="openai_chat",
            generation_use_env_credential=True,
            restart=True,
        )
        gen_switch = gen_ops.handle(_apply_request(switch_plan, "switch-gen-max"))
        assert gen_switch["outcome"] == "succeeded", _step_failure("switch-gen-max", gen_switch, gen_adapter)
        with httpx.Client(base_url=gen_url, trust_env=False, timeout=15.0) as client:
            note2 = client.post(
                "/v1/sources/content",
                json={"scope_id": scope_b, "source_id": "note-gen-2", "content": "Workspace B upgraded to qwen-max."},
            )
            assert note2.is_success, note2.text
            flushed2 = client.post("/v1/memory/flush", json={"scope_id": scope_b})
            assert flushed2.status_code == 200, _http_failure(flushed2, gen_adapter)
        assert any(call["model"] == "qwen-max" for call in provider_state.chat_calls)

        # Failed check + reopened Ops readback preserve qwen-max as effective setting.
        bad_check = gen_ops.handle(
            _request(
                "model_check",
                capability="generation",
                protocol="openai_chat",
                endpoint=provider_url,
                model="missing-model",
                secrets={"api_key": provider_state.generation_key},
            )
        )
        assert bad_check.get("outcome") == "rejected" and (bad_check.get("error") or {}).get("code") == (
            "model_unsupported"
        ), _step_failure("model-check-gen-invalid", bad_check, gen_adapter)
        gen_reopened = _reopen_ops(gen_data.parent, gen_target, gen_adapter).handle(_request("model_status"))
        assert gen_reopened.get("outcome") == "succeeded", _step_failure(
            "model-status-gen-reopened", gen_reopened, gen_adapter
        )
        assert gen_reopened["models"]["generation"]["configured"] is True
        assert gen_reopened["models"]["generation"]["model"] == "qwen-max"
        assert gen_reopened["models"]["embedding"]["configured"] is False

        # --- Workspace C (AC 1 & AC 2 - Independent Embedding): configure -> start -> real vector search -> readback ---
        emb_check = emb_ops.handle(
            _request(
                "model_check",
                capability="embedding",
                protocol="openai_chat",
                endpoint=provider_url,
                model="text-embedding-3-small",
                secrets={"api_key": provider_state.embedding_key},
            )
        )
        assert emb_check["outcome"] == "succeeded" and emb_check["model_check"]["detected_dimension"] == 4, (
            _step_failure("model-check-emb-c", emb_check, emb_adapter)
        )
        emb_plan = _plan_step(
            emb_ops,
            emb_adapter,
            "config_apply",
            embedding_model="text-embedding-3-small",
            embedding_base_url=provider_url,
            embedding_protocol="openai_chat",
            embedding_profile_id="custom-embedding",
            embedding_dimension=4,
            restart=True,
        )
        emb_apply = emb_ops.handle({
            **_apply_request(emb_plan, "apply-emb-c"),
            "secrets": {"embedding_api_key": provider_state.embedding_key},
        })
        assert emb_apply["outcome"] == "succeeded", _step_failure("apply-emb-c", emb_apply, emb_adapter)
        emb_start = emb_ops.handle(_apply_request(_plan_step(emb_ops, emb_adapter, "start"), "start-emb-c"))
        assert emb_start["outcome"] == "succeeded", _step_failure("start-emb-c", emb_start, emb_adapter)

        with httpx.Client(base_url=emb_url, trust_env=False, timeout=15.0) as client:
            caps_c_response = client.get("/v1/capabilities")
            caps_c = caps_c_response.json()
            assert caps_c["memory_extraction"] is False, _http_failure(caps_c_response, emb_adapter)
            assert "vector" in caps_c["search_modes"], _http_failure(caps_c_response, emb_adapter)
            scope_c = client.get("/v1/scopes/default").json()["scope_id"]
            stored = client.post(
                f"/v1/scopes/{scope_c}/artifacts",
                json={
                    "family": "atomic-memory",
                    "content": {"kind": "fact", "text": "Embedding vectors persisted cleanly."},
                },
            )
            assert stored.status_code == 201, stored.text
            vec_hits = client.post(
                f"/v1/scopes/{scope_c}/artifacts/atomic-memory/search",
                json={"query": "Embedding vectors persisted", "mode": "vector"},
            )
            assert vec_hits.status_code == 200 and vec_hits.json()["results"], _http_failure(vec_hits, emb_adapter)
        assert any(call["model"] == "text-embedding-3-small" for call in provider_state.embedding_calls)

        # Incompatible vector profile change on existing SQLite storage is rejected before mutating .env.
        emb_stop = emb_ops.handle(_apply_request(_plan_step(emb_ops, emb_adapter, "stop"), "stop-emb-c"))
        assert emb_stop["outcome"] == "succeeded", _step_failure("stop-emb-c", emb_stop, emb_adapter)
        provider_state.embedding_key = "rotated-test-fixture"
        rotation = _plan_step(
            emb_ops,
            emb_adapter,
            "config_apply",
            embedding_model="text-embedding-3-small",
            embedding_base_url=provider_url,
            embedding_protocol="openai_chat",
            embedding_dimension=4,
        )
        rotated = emb_ops.handle({
            **_apply_request(rotation, "rotate-emb-c"),
            "secrets": {"embedding_api_key": provider_state.embedding_key},
        })
        assert rotated["outcome"] == "succeeded", _step_failure("rotate-emb-c", rotated, emb_adapter)
        emb_mismatch = emb_ops.handle(
            _request(
                "preflight",
                operation="config_apply",
                options={
                    "embedding_model": "text-embedding-3-large",
                    "embedding_base_url": provider_url,
                    "embedding_protocol": "openai_chat",
                    "embedding_dimension": 8,
                },
            )
        )
        assert emb_mismatch.get("outcome") == "rejected" and (emb_mismatch.get("error") or {}).get("code") == (
            "database_configuration_mismatch"
        ), _step_failure("embedding-profile-mismatch", emb_mismatch, emb_adapter)

        emb_reopened = _reopen_ops(emb_data.parent, emb_target, emb_adapter).handle(_request("model_status"))
        assert emb_reopened.get("outcome") == "succeeded", _step_failure(
            "model-status-emb-reopened", emb_reopened, emb_adapter
        )
        assert emb_reopened["models"]["generation"]["configured"] is False
        assert emb_reopened["models"]["embedding"]["configured"] is True
        assert emb_reopened["models"]["embedding"]["model"] == "text-embedding-3-small"
        assert emb_reopened["models"]["embedding"]["dimension"] == 4
        assert emb_reopened["models"]["embedding"]["profile_id"] == "custom-embedding"
        del modelfree_target
    finally:
        modelfree_adapter._terminate_process()
        gen_adapter._terminate_process()
        emb_adapter._terminate_process()
        provider_server.shutdown()
        provider_server.server_close()
