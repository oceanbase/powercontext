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

"""Verification, persistence, rollback, and security tests for local Server model Ops."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest

from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime import BuiltinConfig, open_builtin_contexts
from powercontext.ops import Ops, TargetBinding
from powercontext.ops.model_configuration import STAGING_FILENAME
from powercontext.server.configuration import server_settings_context
from powercontext.service.controller import ServiceController
from powercontext.service.environment import protect_directory, read_protected_file, write_protected_file
from powercontext.service.model import ServiceError, ServiceTarget
from tests.test_ops import _apply_request, _plan, _request
from tests.test_service import FakeAdapter, _manager_probe


def _unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _ProviderState:
    def __init__(self) -> None:
        self.expected_bearer = "sk-valid-secret"
        self.expected_anthropic = "anth-valid-secret"
        self.expected_embedding = "emb-test-fixture"
        self.chat_models = {"qwen-plus", "qwen-max"}
        self.responses_models = {"gpt-4.1-mini"}
        self.anthropic_models = {"claude-sonnet-4-5"}
        self.embedding_models = {"text-embedding-3-small": 4}
        self.models_status = 200
        self.probe_status_override: int | None = None
        self.reject_embedding_dimensions = False
        self.requests: list[tuple[str, str, dict[str, Any]]] = []


class _MockProviderHandler(BaseHTTPRequestHandler):
    state: _ProviderState

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        del format, args

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _authorized_openai(self) -> bool:
        return self.headers.get("Authorization") == f"Bearer {self.state.expected_bearer}"

    def _authorized_anthropic(self) -> bool:
        return self.headers.get("x-api-key") == self.state.expected_anthropic

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path not in {"/v1/models", "/models"}:
            self._send_json(404, {"error": {"message": "not found"}})
            return
        if self.state.models_status != 200:
            self._send_json(self.state.models_status, {"error": {"message": "models status error"}})
            return
        if not (self._authorized_openai() or self._authorized_anthropic()):
            self._send_json(401, {"error": {"message": "unauthorized"}})
            return
        all_ids = sorted(
            self.state.chat_models
            | self.state.responses_models
            | self.state.anthropic_models
            | set(self.state.embedding_models)
        )
        self._send_json(200, {"object": "list", "data": [{"id": model_id} for model_id in all_ids]})

    def _post_chat(self, payload: dict[str, Any]) -> None:
        if not self._authorized_openai():
            self._send_json(401, {"error": {"message": "invalid api key"}})
            return
        model = payload.get("model", "")
        if model in self.state.embedding_models:
            self._send_json(400, {"error": {"message": "model does not support chat"}})
            return
        if model not in self.state.chat_models:
            self._send_json(404, {"error": {"message": "model not found"}})
            return
        self._send_json(
            200,
            {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1,
                "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
            },
        )

    def _post_responses(self, payload: dict[str, Any]) -> None:
        if not self._authorized_openai():
            self._send_json(401, {"error": {"message": "invalid api key"}})
            return
        model = payload.get("model", "")
        if model not in self.state.responses_models:
            self._send_json(404, {"error": {"message": "model not found"}})
            return
        self._send_json(
            200,
            {
                "id": "resp-1",
                "object": "response",
                "created_at": 1,
                "status": "completed",
                "model": model,
                "output": [
                    {
                        "id": "msg-1",
                        "type": "message",
                        "status": "completed",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "OK", "annotations": []}],
                    }
                ],
                "usage": {"input_tokens": 4, "output_tokens": 1, "total_tokens": 5},
            },
        )

    def _post_anthropic(self, payload: dict[str, Any]) -> None:
        if not self._authorized_anthropic():
            self._send_json(401, {"error": {"message": "invalid anthropic key"}})
            return
        model = payload.get("model", "")
        if model not in self.state.anthropic_models:
            self._send_json(404, {"error": {"message": "model not found"}})
            return
        self._send_json(
            200,
            {
                "id": "msg-1",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": "OK"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 4, "output_tokens": 1},
            },
        )

    def _post_embeddings(self, payload: dict[str, Any]) -> None:
        if not self._authorized_openai():
            self._send_json(401, {"error": {"message": "invalid api key"}})
            return
        model = payload.get("model", "")
        if model in self.state.chat_models:
            self._send_json(400, {"error": {"message": "chat model is not an embedding model"}})
            return
        if model not in self.state.embedding_models:
            self._send_json(404, {"error": {"message": "model not found"}})
            return
        if self.state.reject_embedding_dimensions and "dimensions" in payload:
            self._send_json(400, {"error": {"message": "dimensions parameter is unsupported"}})
            return
        dim = self.state.embedding_models[model]
        vec = [0.5] + [0.0] * (dim - 1)
        self._send_json(
            200,
            {
                "object": "list",
                "data": [{"object": "embedding", "index": 0, "embedding": vec}],
                "model": model,
                "usage": {"prompt_tokens": 2, "total_tokens": 2},
            },
        )

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        payload = self._read_json()
        self.state.requests.append((self.command, path, payload))
        if self.state.probe_status_override is not None:
            self._send_json(self.state.probe_status_override, {"error": {"message": "overridden"}})
            return
        routes = {
            "/v1/chat/completions": self._post_chat,
            "/v1/responses": self._post_responses,
            "/v1/messages": self._post_anthropic,
            "/v1/embeddings": self._post_embeddings,
        }
        handler = routes.get(path)
        if handler is None:
            self._send_json(404, {"error": {"message": "unsupported path"}})
            return
        handler(payload)


def _start_mock_provider(state: _ProviderState) -> tuple[ThreadingHTTPServer, str]:
    handler_cls = type("BoundMockProviderHandler", (_MockProviderHandler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}/v1"


@pytest.fixture
def model_ops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for key in tuple(os.environ):
        if key == "POWERCONTEXT_HOME" or key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)
    directory = protect_directory(tmp_path / "private", create=True)
    data_dir = protect_directory(tmp_path / "data", create=True)
    executable = directory / ("pythonw.exe" if os.name == "nt" else "server-python")
    executable.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
    executable.chmod(0o700)
    environment = directory / "server.env"
    write_protected_file(
        environment,
        (
            f"POWERCONTEXT_HOME={data_dir}\n"
            "POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.1\n"
            "POWERCONTEXT_SERVER_HTTP_PORT=8888\n"
            "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\n"
            f"POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{data_dir / 'powercontext.db'}\n"
        ).encode(),
    )
    target = TargetBinding("personal", str(executable), version("powercontext"), str(environment), True)
    adapter = FakeAdapter(directory)
    controller = ServiceController(
        adapter,
        target=ServiceTarget(target.python_executable, target.package_version),
        probe=_manager_probe(adapter),
        readiness_probe=_manager_probe(adapter),
    )
    ops = Ops(target, directory / "operations", controller=controller)
    assert ops.handle(_apply_request(_plan(ops, "register"), "register-init"))["outcome"] == "succeeded"

    state = _ProviderState()
    server, endpoint = _start_mock_provider(state)
    try:
        yield ops, adapter, state, endpoint, data_dir, environment
    finally:
        server.shutdown()
        server.server_close()


def test_model_check_validates_protocols_capabilities_and_errors(model_ops) -> None:
    ops, _adapter, state, endpoint, _data_dir, _env = model_ops

    invalid_url = ops.handle(
        _request(
            "model_check",
            capability="generation",
            protocol="openai_chat",
            endpoint="ftp://invalid.example",
            secrets={"api_key": state.expected_bearer},
        )
    )
    assert invalid_url["outcome"] == "rejected"
    assert invalid_url["error"]["code"] == "endpoint_invalid"

    unreachable = ops.handle(
        _request(
            "model_check",
            capability="generation",
            protocol="openai_chat",
            endpoint=f"http://127.0.0.1:{_unused_port()}/v1",
            secrets={"api_key": state.expected_bearer},
        )
    )
    assert unreachable["outcome"] == "rejected"
    assert unreachable["error"]["code"] == "endpoint_unreachable"

    rejected_key = ops.handle(
        _request(
            "model_check",
            capability="generation",
            protocol="openai_chat",
            endpoint=endpoint,
            secrets={"api_key": "wrong-key"},
        )
    )
    assert rejected_key["outcome"] == "rejected"
    assert rejected_key["error"]["code"] == "credential_rejected"

    anthropic_embedding = ops.handle(
        _request(
            "model_check",
            capability="embedding",
            protocol="anthropic",
            endpoint=endpoint,
            secrets={"api_key": state.expected_anthropic},
        )
    )
    assert anthropic_embedding["outcome"] == "rejected"
    assert anthropic_embedding["error"]["code"] == "capability_unsupported"

    # Successful listing + explicit model verification across openai_chat, openai_responses, anthropic, and embedding.
    chat_ok = ops.handle(
        _request(
            "model_check",
            capability="generation",
            protocol="openai_chat",
            endpoint=endpoint,
            model="qwen-plus",
            secrets={"api_key": state.expected_bearer},
        )
    )
    assert chat_ok["outcome"] == "succeeded", chat_ok
    chat_check = chat_ok["model_check"]
    assert chat_check["model_validated"] is True
    assert "qwen-plus" in chat_check["available_models"]

    responses_ok = ops.handle(
        _request(
            "model_check",
            capability="generation",
            protocol="openai_responses",
            endpoint=endpoint,
            model="gpt-4.1-mini",
            secrets={"api_key": state.expected_bearer},
        )
    )
    assert responses_ok["outcome"] == "succeeded", responses_ok
    assert responses_ok["model_check"]["model_validated"] is True

    anthropic_endpoint = endpoint[:-3]
    anthropic_ok = ops.handle(
        _request(
            "model_check",
            capability="generation",
            protocol="anthropic",
            endpoint=anthropic_endpoint,
            model="claude-sonnet-4-5",
            secrets={"api_key": state.expected_anthropic},
        )
    )
    assert anthropic_ok["outcome"] == "succeeded", anthropic_ok
    assert anthropic_ok["model_check"]["model_validated"] is True

    emb_ok = ops.handle(
        _request(
            "model_check",
            capability="embedding",
            protocol="openai_chat",
            endpoint=endpoint,
            model="text-embedding-3-small",
            secrets={"api_key": state.expected_bearer},
        )
    )
    assert emb_ok["outcome"] == "succeeded", emb_ok
    assert emb_ok["model_check"]["model_validated"] is True
    assert emb_ok["model_check"]["detected_dimension"] == 4

    # Wrong model capability (chat model validated as embedding).
    wrong_cap = ops.handle(
        _request(
            "model_check",
            capability="embedding",
            protocol="openai_chat",
            endpoint=endpoint,
            model="qwen-plus",
            secrets={"api_key": state.expected_bearer},
        )
    )
    assert wrong_cap["outcome"] == "rejected"
    assert wrong_cap["error"]["code"] in {"model_unsupported", "capability_unsupported"}

    # Mismatched requested embedding dimension.
    dim_mismatch = ops.handle(
        _request(
            "model_check",
            capability="embedding",
            protocol="openai_chat",
            endpoint=endpoint,
            model="text-embedding-3-small",
            dimension=999,
            secrets={"api_key": state.expected_bearer},
        )
    )
    assert dim_mismatch["outcome"] == "rejected"
    assert dim_mismatch["error"]["code"] == "embedding_dimension_mismatch"

    # Endpoints returning 404 on /models allow explicit model probing cleanly.
    state.models_status = 404
    try:
        no_list_probe = ops.handle(
            _request(
                "model_check",
                capability="generation",
                protocol="openai_chat",
                endpoint=endpoint,
                model="qwen-plus",
                secrets={"api_key": state.expected_bearer},
            )
        )
        assert no_list_probe["outcome"] == "succeeded", no_list_probe
        assert no_list_probe["model_check"]["models_listing_supported"] is False
        assert no_list_probe["model_check"]["model_validated"] is True
    finally:
        state.models_status = 200

    state.models_status = 429
    try:
        rate_limited = ops.handle(
            _request(
                "model_check",
                capability="generation",
                protocol="openai_chat",
                endpoint=endpoint,
                secrets={"api_key": state.expected_bearer},
            )
        )
        assert rate_limited["outcome"] == "rejected"
        assert rate_limited["error"]["code"] == "rate_limited"
    finally:
        state.models_status = 200

    state.models_status = 503
    try:
        unavailable = ops.handle(
            _request(
                "model_check",
                capability="generation",
                protocol="openai_chat",
                endpoint=endpoint,
                secrets={"api_key": state.expected_bearer},
            )
        )
        assert unavailable["outcome"] == "rejected"
        assert unavailable["error"]["code"] == "provider_unavailable"
    finally:
        state.models_status = 200


def test_independent_apply_readback_secret_isolation_and_endpoint_credential_guard(model_ops) -> None:
    ops, _adapter, state, endpoint, _data_dir, _environment = model_ops
    gen_secret = state.expected_bearer
    emb_secret = state.expected_embedding
    state.expected_bearer = gen_secret

    gen_plan = _plan(
        ops,
        "config_apply",
        generation_model="qwen-plus",
        generation_base_url=endpoint,
        generation_protocol="openai_chat",
        restart=True,
    )
    gen_apply = ops.handle({
        **_apply_request(gen_plan, "apply-gen"),
        "secrets": {"generation_api_key": gen_secret},
    })
    assert gen_apply["outcome"] == "succeeded", gen_apply

    status = ops.handle(_request("model_status"))
    assert status["outcome"] == "succeeded", status
    models = status["models"]
    assert models["generation"]["configured"] is True
    assert models["generation"]["model"] == "qwen-plus"
    assert models["generation"]["endpoint"] == endpoint
    assert models["generation"]["has_credential"] is True
    assert models["embedding"]["configured"] is False

    # Plan and operation store JSON journals/receipts must never persist secret values.
    assert gen_secret not in json.dumps(gen_plan)
    assert gen_secret not in json.dumps(gen_apply)
    for journal_file in ops.store.directory.rglob("*.json"):
        if journal_file.is_file():
            assert gen_secret not in journal_file.read_text(encoding="utf-8", errors="ignore")

    # Apply embedding independently while retaining generation.
    emb_plan = _plan(
        ops,
        "config_apply",
        embedding_model="text-embedding-3-small",
        embedding_base_url=endpoint,
        embedding_protocol="openai_chat",
        embedding_dimension=4,
        restart=True,
    )
    emb_apply = ops.handle({
        **_apply_request(emb_plan, "apply-emb"),
        "secrets": {"embedding_api_key": emb_secret},
    })
    assert emb_apply["outcome"] == "succeeded", emb_apply
    models = ops.handle(_request("model_status"))["models"]
    assert models["generation"]["model"] == "qwen-plus"
    assert models["embedding"]["configured"] is True
    assert models["embedding"]["model"] == "text-embedding-3-small"
    assert models["embedding"]["dimension"] == 4

    # Reusing env credential on the SAME endpoint works, but switching endpoints rejects env reuse.
    same_endpoint_plan = _plan(
        ops,
        "config_apply",
        generation_model="qwen-max",
        generation_base_url=endpoint,
        generation_protocol="openai_chat",
        generation_use_env_credential=True,
        restart=True,
    )
    assert ops.handle(_apply_request(same_endpoint_plan, "apply-same-env"))["outcome"] == "succeeded"
    models = ops.handle(_request("model_status"))["models"]
    assert models["generation"]["model"] == "qwen-max"
    assert models["embedding"]["model"] == "text-embedding-3-small"

    changed_endpoint_reuse = ops.handle(
        _request(
            "preflight",
            operation="config_apply",
            options={
                "generation_model": "qwen-plus",
                "generation_base_url": "https://other.example.com/v1",
                "generation_protocol": "openai_chat",
                "generation_use_env_credential": True,
            },
        )
    )
    assert changed_endpoint_reuse["outcome"] == "rejected"
    assert changed_endpoint_reuse["error"]["code"] == "credential_missing"


def test_activation_failure_rolls_back_env_and_preserves_working_settings(model_ops) -> None:
    ops, adapter, state, endpoint, _data_dir, _environment = model_ops

    initial_plan = _plan(
        ops,
        "config_apply",
        generation_model="qwen-plus",
        generation_base_url=endpoint,
        generation_protocol="openai_chat",
        restart=True,
    )
    assert (
        ops.handle({
            **_apply_request(initial_plan, "initial-working"),
            "secrets": {"generation_api_key": state.expected_bearer},
        })["outcome"]
        == "succeeded"
    )
    assert adapter.definition is not None and adapter.definition.env_file is not None
    working_env_path = Path(adapter.definition.env_file.path)
    working_env_bytes = read_protected_file(working_env_path).content

    next_plan = _plan(
        ops,
        "config_apply",
        generation_model="qwen-max",
        generation_base_url=endpoint,
        generation_protocol="openai_chat",
        restart=True,
    )
    original_start = adapter.start

    class _SimulatedStartCrashError(ServiceError):
        def __init__(self) -> None:
            super().__init__("simulated startup crash")

    def fail_first_start_then_restore(*, reload_definition: bool) -> None:
        if adapter.fail_start:
            adapter.fail_start = False
            raise _SimulatedStartCrashError
        original_start(reload_definition=reload_definition)

    adapter.fail_start = True
    adapter.start = fail_first_start_then_restore  # type: ignore[method-assign]
    result = ops.handle({
        **_apply_request(next_plan, "failing-switch"),
        "secrets": {"generation_api_key": "sk-new-but-fails-start"},
    })
    assert result["outcome"] == "failed", result
    assert result["result"]["error"]["code"] == "activation_failed_restored"
    assert adapter.definition is not None and adapter.definition.env_file is not None
    assert Path(adapter.definition.env_file.path) == working_env_path
    assert read_protected_file(working_env_path).content == working_env_bytes
    assert ops.handle(_request("model_status"))["models"]["generation"]["model"] == "qwen-plus"


def test_agent_staging_validation_and_secret_rejection(model_ops, tmp_path: Path) -> None:
    ops, _adapter, state, endpoint, data_dir, _env = model_ops
    staging_path = data_dir / STAGING_FILENAME

    # Embedded credential in staging is strictly rejected without clearing status.
    staging_path.write_text(
        json.dumps({
            "generation": {
                "protocol": "openai_chat",
                "endpoint": endpoint,
                "model": "qwen-plus",
                "api_key": "sk-leaked-secret",
            }
        }),
        encoding="utf-8",
    )
    leaked_status = ops.handle(_request("model_status"))
    assert leaked_status["outcome"] == "succeeded", leaked_status
    assert leaked_status["models"]["staging"]["path"] == str(staging_path)
    assert leaked_status["models"]["staging"]["error"] == "credential_exposed_in_staging"
    assert leaked_status["models"]["staging"]["generation"] is None

    # Clean non-sensitive staging for both capabilities; applying generation clears only generation staging.
    staging_path.write_text(
        json.dumps({
            "generation": {
                "protocol": "openai_chat",
                "endpoint": endpoint,
                "model": "qwen-plus",
            },
            "embedding": {
                "protocol": "openai_chat",
                "endpoint": endpoint,
                "model": "text-embedding-3-small",
                "dimension": 4,
            },
        }),
        encoding="utf-8",
    )
    staged = ops.handle(_request("model_status"))["models"]["staging"]
    assert staged["generation"] == {
        "protocol": "openai_chat",
        "endpoint": endpoint,
        "model": "qwen-plus",
        "dimension": None,
    }
    assert staged["embedding"]["model"] == "text-embedding-3-small"
    assert staged["embedding"]["dimension"] == 4

    plan = _plan(
        ops,
        "config_apply",
        generation_model="qwen-plus",
        generation_base_url=endpoint,
        generation_protocol="openai_chat",
        restart=True,
    )
    assert (
        ops.handle({
            **_apply_request(plan, "apply-from-staging"),
            "secrets": {"generation_api_key": state.expected_bearer},
        })["outcome"]
        == "succeeded"
    )
    after = ops.handle(_request("model_status"))["models"]["staging"]
    assert after["generation"] is None
    assert after["embedding"]["model"] == "text-embedding-3-small"


def test_database_processing_migration_required_preserves_model_free_sqlite_workspace(model_ops) -> None:
    ops, _adapter, _state, endpoint, data_dir, environment = model_ops
    before_env = read_protected_file(environment)

    async def seed_model_free_memory() -> None:
        with server_settings_context(env_file=environment, data_dir=data_dir) as settings:
            prepare_server_storage(settings)
            async with open_builtin_contexts(BuiltinConfig(database=settings.database)) as contexts:
                await contexts.get("model-free-scope")
                await contexts.records.create_artifact(
                    "model-free-scope",
                    "atomic-memory",
                    ArtifactWrite(content={"kind": "fact", "text": "Model-free memory fact."}),
                )

    asyncio.run(seed_model_free_memory())

    blocked = ops.handle(
        _request(
            "preflight",
            operation="config_apply",
            options={
                "generation_model": "qwen-plus",
                "generation_base_url": endpoint,
                "generation_protocol": "openai_chat",
            },
        )
    )
    assert blocked["outcome"] == "rejected"
    assert blocked["error"]["code"] == "database_processing_migration_required"
    assert read_protected_file(environment) == before_env


def test_per_capability_revisions_and_superseded_env_pruning(model_ops) -> None:
    ops, _adapter, state, endpoint, _data_dir, _environment = model_ops

    plan1 = _plan(
        ops,
        "config_apply",
        generation_model="qwen-plus",
        generation_base_url=endpoint,
        generation_protocol="openai_chat",
        restart=True,
    )
    assert (
        ops.handle({
            **_apply_request(plan1, "apply-gen-1"),
            "secrets": {"generation_api_key": state.expected_bearer},
        })["outcome"]
        == "succeeded"
    )
    after1 = ops.handle(_request("model_status"))["models"]
    gen_rev_1 = after1["generation"]["revision"]
    emb_rev_1 = after1["embedding"]["revision"]
    assert isinstance(gen_rev_1, str) and len(gen_rev_1) == 64
    assert isinstance(emb_rev_1, str) and len(emb_rev_1) == 64

    # Updating only generation changes generation.revision while keeping embedding.revision intact
    # and prunes the superseded configuration .env file holding the previous secret.
    plan2 = _plan(
        ops,
        "config_apply",
        generation_model="qwen-max",
        generation_base_url=endpoint,
        generation_protocol="openai_chat",
        restart=True,
    )
    assert (
        ops.handle({
            **_apply_request(plan2, "apply-gen-2"),
            "secrets": {"generation_api_key": "sk-rotated-key"},
        })["outcome"]
        == "succeeded"
    )
    after2 = ops.handle(_request("model_status"))["models"]
    assert after2["generation"]["revision"] != gen_rev_1
    assert after2["embedding"]["revision"] == emb_rev_1
    retained_envs = list((ops.store.directory / "configurations").glob("*.env"))
    assert len(retained_envs) == 1
    assert "sk-rotated-key" in retained_envs[0].read_text(encoding="utf-8")


def test_blank_dimension_probe_verifies_send_dimensions_and_unknown_protocol_is_null(model_ops) -> None:
    ops, _adapter, state, endpoint, data_dir, environment = model_ops

    state.reject_embedding_dimensions = True
    emb_probe = ops.handle(
        _request(
            "model_check",
            capability="embedding",
            protocol="openai_chat",
            endpoint=endpoint,
            model="text-embedding-3-small",
            secrets={"api_key": state.expected_bearer},
        )
    )
    assert emb_probe["outcome"] == "succeeded", emb_probe
    assert emb_probe["model_check"]["model_validated"] is True
    assert emb_probe["model_check"]["detected_dimension"] == 4
    assert emb_probe["model_check"]["send_dimensions"] is False

    # Existing grok or unrepresented adapters must not misreport protocol as openai_chat or synthesize OpenAI endpoint.
    write_protected_file(
        environment,
        (
            f"POWERCONTEXT_HOME={data_dir}\n"
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=grok:grok-3\n"
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"Authorization":"Bearer sk-grok"}\'\n'
        ).encode(),
    )
    grok_status = ops.handle(_request("model_status"))["models"]["generation"]
    assert grok_status["protocol"] == "openai_responses"
    assert grok_status["endpoint"] is None

    write_protected_file(
        environment,
        (
            f"POWERCONTEXT_HOME={data_dir}\n"
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=google-gla:gemini-2.5-flash\n"
        ).encode(),
    )
    google_status = ops.handle(_request("model_status"))["models"]["generation"]
    assert google_status["configured"] is True
    assert google_status["protocol"] is None
    assert google_status["endpoint"] is None


@pytest.mark.parametrize("fail_activation", [False, True])
def test_initialized_local_service_sends_only_public_model_fields_to_core(model_ops, monkeypatch, fail_activation):
    from fastapi.testclient import TestClient

    from powercontext.server.factory import create_server_app

    ops, adapter, state, endpoint, data_dir, _environment = model_ops
    first = _plan(
        ops,
        "config_apply",
        generation_model="first-model",
        generation_base_url=endpoint,
        generation_protocol="openai_chat",
        restart=True,
    )
    result = ops.handle({
        **_apply_request(first, "initial-model"),
        "secrets": {"generation_api_key": state.expected_bearer},
    })
    assert result["outcome"] == "succeeded"
    env_file = Path(adapter.definition.env_file.path)
    with (
        server_settings_context(env_file=env_file, data_dir=data_dir, managed=True) as settings,
        TestClient(
            create_server_app(settings=settings), base_url="http://127.0.0.1:8888", client=("127.0.0.1", 1000)
        ) as server,
    ):
        new_endpoint = endpoint.removesuffix("v1")
        state.expected_bearer = "rotated-local-key"

        def send(_client, url, *, headers, json):
            assert url == "http://127.0.0.1:8888/v1/config"
            assert json == {
                "items": [
                    {"name": "generation_model", "value": "openai-chat:second-model"},
                    {"name": "generation_base_url", "value": new_endpoint},
                ]
            }
            return server.request("PUT", url, json=json, headers=headers)

        monkeypatch.setattr("httpx2.Client.put", send)
        second = _plan(
            ops,
            "config_apply",
            generation_model="second-model",
            generation_base_url=new_endpoint,
            generation_protocol="openai_chat",
            restart=True,
        )
        adapter.fail_start = fail_activation
        changed = ops.handle({
            **_apply_request(second, "second-model"),
            "secrets": {"generation_api_key": state.expected_bearer},
        })
        assert changed["outcome"] == ("partial_failure" if fail_activation else "succeeded"), changed.get("error")
        next_env = Path(adapter.definition.env_file.path)
        assert next_env != env_file
        assert state.expected_bearer.encode() in read_protected_file(next_env).content
        assert server.get("/v1/config?name=generation_base_url").json()["items"][0]["value"] == new_endpoint
        item = server.get("/v1/config?name=generation_model").json()["items"][0]
        assert item["value"] == "openai-chat:second-model"
        assert ops.handle(_request("model_status"))["models"]["generation"]["model"] == "second-model"


def test_ops_ignores_stale_managed_fields_only_after_initialization(model_ops):
    from fastapi.testclient import TestClient

    from powercontext.server.factory import create_server_app

    ops, _adapter, _state, _endpoint, data_dir, env = model_ops
    original = env.read_bytes()
    stale = original + b"POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS=0\n"
    write_protected_file(env, stale)
    assert ops.handle(_request("model_status"))["outcome"] != "succeeded"
    write_protected_file(env, original)
    with (
        server_settings_context(env_file=env, data_dir=data_dir, managed=True) as settings,
        TestClient(create_server_app(settings=settings)),
    ):
        write_protected_file(env, stale)
        assert ops.handle(_request("model_status"))["outcome"] == "succeeded"
        assert env.read_bytes() == stale
        write_protected_file(env, stale + b"POWERCONTEXT_SERVER_HTTP_PORT=not-a-port\n")
        assert ops.handle(_request("model_status"))["outcome"] != "succeeded"
