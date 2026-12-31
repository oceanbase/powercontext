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

# ruff: noqa: TRY003, S105 - fixture diagnostics and local synthetic credentials.
"""Real Core, Gateway and provider process fixture for cross-component tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import socket
import subprocess
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from typing import Any, Self, cast

import httpx

CORE_TOKEN = "synthetic-gateway-core-token"
GATEWAY_KEY = "synthetic-gateway-key"
PROVIDER_KEY = "synthetic-gateway-provider-key"


class GatewayFixtureError(RuntimeError):
    """The real-process fixture could not establish or close its boundary."""


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _free_ports(count: int) -> tuple[int, ...]:
    ports: set[int] = set()
    while len(ports) < count:
        ports.add(_free_port())
    return tuple(ports)


def _body(size: int) -> bytes:
    prefix = b'{"choices":[{"message":{"role":"assistant","content":"synthetic\\n'
    suffix = b'"},"finish_reason":"stop"}],"model":"bench-model"}'
    if size < len(prefix) + len(suffix):
        raise ValueError("provider response is smaller than its JSON envelope")
    return prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix


def _canonical_request_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


class _Provider(ThreadingHTTPServer):
    daemon_threads = True
    # The default TCPServer backlog is five. G8-A opens eight provider
    # connections at once, so the default can reject a valid burst before a
    # handler runs and make the Gateway look like it lost an upstream send.
    request_queue_size = 128

    def __init__(self, response_bytes: int, delay_ms: int) -> None:
        self.body = _body(response_bytes)
        self.status = 200
        self.delay_seconds = delay_ms / 1000
        self.lock = Lock()
        self.received_count = 0
        self.last_request_sha256: str | None = None
        self.last_request_bytes: int | None = None
        self.request_mismatches = 0
        self.expected_request_sha256: str | None = None
        self.expected_request_bytes: int | None = None
        self.expected_request_json_sha256: str | None = None
        super().__init__(("127.0.0.1", 0), _ProviderHandler)

    def configure_response(self, body: bytes, *, status: int = 200) -> None:
        with self.lock:
            self.body = body
            self.status = status

    def expect_request_sha256(self, digest: str | None) -> None:
        with self.lock:
            self.expected_request_sha256 = digest

    def expect_request_json(self, value: Any | None, size: int | None) -> None:
        with self.lock:
            self.expected_request_json_sha256 = _canonical_request_digest(value) if value is not None else None
            self.expected_request_bytes = size


class _ProviderHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        server = cast(_Provider, self.server)
        length = int(self.headers.get("content-length", "0"))
        request = self.rfile.read(length)
        digest = hashlib.sha256(request).hexdigest()
        with server.lock:
            semantic_expected = server.expected_request_json_sha256
        semantic_digest = None
        if semantic_expected is not None:
            with suppress(UnicodeError, ValueError):
                semantic_digest = _canonical_request_digest(json.loads(request))
        with server.lock:
            server.received_count += 1
            server.last_request_sha256 = digest
            server.last_request_bytes = len(request)
            if (
                (server.expected_request_sha256 is not None and digest != server.expected_request_sha256)
                or (server.expected_request_bytes is not None and len(request) != server.expected_request_bytes)
                or (semantic_expected is not None and semantic_digest != semantic_expected)
            ):
                server.request_mismatches += 1
            body, status = server.body, server.status
        if self.headers.get("authorization") != f"Bearer {PROVIDER_KEY}":
            self.send_error(401)
            return
        time.sleep(server.delay_seconds)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib override
        pass


class ProviderProbe:
    """Body-free controls and observations for the local provider listener."""

    def __init__(self, server: _Provider) -> None:
        self._server = server

    @property
    def received_count(self) -> int:
        with self._server.lock:
            return self._server.received_count

    @property
    def last_request_sha256(self) -> str | None:
        with self._server.lock:
            return self._server.last_request_sha256

    @property
    def last_request_bytes(self) -> int | None:
        with self._server.lock:
            return self._server.last_request_bytes

    @property
    def request_mismatches(self) -> int:
        with self._server.lock:
            return self._server.request_mismatches

    def configure_response(self, body: bytes, *, status: int = 200) -> None:
        self._server.configure_response(body, status=status)

    def expect_request_sha256(self, digest: str | None) -> None:
        self._server.expect_request_sha256(digest)

    def expect_request_json(self, value: Any | None, size: int | None) -> None:
        self._server.expect_request_json(value, size)


class GatewayProcessFixture:
    """Own one isolated real Core/Gateway/provider topology."""

    def __init__(
        self,
        *,
        gateway_binary: Path,
        core_source: Path,
        core_python: Path,
        output_dir: Path,
        response_bytes: int,
        provider_delay_ms: int = 20,
        timeout_seconds: float = 30,
        target_binding_required: bool = False,
        upstream_chat_override: str | None = None,
        audit_timing: bool = False,
    ) -> None:
        self.gateway_binary = gateway_binary.resolve()
        self.core_source = core_source.resolve()
        # Preserve a project-managed interpreter symlink: resolving it can drop the
        # virtualenv's import path and start the bare uv-managed interpreter.
        self.core_python = core_python.absolute()
        self.output_dir = output_dir.resolve()
        self.response_bytes = response_bytes
        self.provider_delay_ms = provider_delay_ms
        self.timeout_seconds = timeout_seconds
        self.target_binding_required = target_binding_required
        self.upstream_chat_override = upstream_chat_override
        self.audit_timing = audit_timing
        self.core_base = ""
        self.gateway_base = ""
        self.provider_base = ""
        self.scope_id = ""
        self.core_client: httpx.AsyncClient | None = None
        self.gateway_client: httpx.AsyncClient | None = None
        self.provider_probe: ProviderProbe | None = None
        self.core_process: subprocess.Popen[bytes] | None = None
        self.gateway_process: subprocess.Popen[bytes] | None = None
        self._provider: _Provider | None = None
        self._provider_thread: Thread | None = None
        self._clients: list[httpx.AsyncClient] = []
        self._workspace: Path | None = None

    async def __aenter__(self) -> Self:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        if not self.gateway_binary.is_file():
            raise GatewayFixtureError(f"Gateway binary does not exist: {self.gateway_binary}")
        if not self.core_python.is_file():
            raise GatewayFixtureError(f"Core interpreter does not exist: {self.core_python}")
        try:
            self._provider = _Provider(self.response_bytes, self.provider_delay_ms)
            provider_thread = Thread(target=self._provider.serve_forever, daemon=True)
            provider_thread.start()
            self._provider_thread = provider_thread
            self.provider_base = f"http://127.0.0.1:{self._provider.server_port}"
            core_port, gateway_port = _free_ports(2)
            self.core_base = f"http://127.0.0.1:{core_port}"
            self.gateway_base = f"http://127.0.0.1:{gateway_port}"
            target = self.provider_base + "/v1/chat/completions"
            workspace = self.output_dir / "core-workspace"
            workspace.mkdir(parents=True, exist_ok=True)
            self._workspace = workspace
            env = self._clean_environment()
            core_log = self.output_dir / "core.log"
            gateway_log = self.output_dir / "gateway.log"
            self.core_process = self._start(
                [
                    str(self.core_python),
                    str(Path(__file__).with_name("gateway_core_process.py")),
                    str(self.core_source),
                    str(workspace),
                    str(core_port),
                    target,
                    *(["--audit-timing"] if self.audit_timing else []),
                ],
                {**env, "PC_G8A_CORE_TOKEN": CORE_TOKEN},
                core_log,
            )
            await self._ready(self.core_base + "/health/ready", self.core_process, core_log)
            self.core_client = self._client(self.core_base, CORE_TOKEN)
            created = await self.core_client.post(
                "/v1/scopes",
                json={
                    "title": "Gateway process fixture",
                    "summary": "Synthetic local workload",
                    "idempotency_key": "gateway-fixture",
                },
            )
            created.raise_for_status()
            self.scope_id = created.json()["scope_id"]
            for role in ("scope.viewer", "gateway.user"):
                grant = await self.core_client.post(
                    "/v1/access/bindings/create",
                    json={
                        "subject": {"type": "service", "id": "server-token"},
                        "resource": {"type": "scope", "scope_id": self.scope_id},
                        "role": role,
                        "idempotency_key": f"gateway-fixture-{role}",
                    },
                )
                grant.raise_for_status()
            gateway_env = {
                **env,
                "PC_GATEWAY_LISTEN": f"127.0.0.1:{gateway_port}",
                "PC_GATEWAY_API_KEY": GATEWAY_KEY,
                "PC_GATEWAY_CORE_TOKEN": CORE_TOKEN,
                "PC_GATEWAY_CORE_BASE": self.core_base,
                "PC_GATEWAY_UPSTREAM_PROFILE": "bench",
                "PC_GATEWAY_UPSTREAM_URL_CHAT": self.upstream_chat_override or target,
                "PC_GATEWAY_DEFAULT_SCOPE": self.scope_id,
                "PC_GATEWAY_UPSTREAM_API_KEY_CHAT": PROVIDER_KEY,
                "PC_GATEWAY_INJECTION": "off",
                "PC_GATEWAY_STEERING": "off",
                "PC_GATEWAY_MAX_ATTEMPTS": "1",
            }
            if self.target_binding_required:
                gateway_env["PC_GATEWAY_TARGET_BINDING"] = "required"
            self.gateway_process = self._start([str(self.gateway_binary)], gateway_env, gateway_log)
            await self._ready(self.gateway_base + "/healthz", self.gateway_process, gateway_log)
            self.gateway_client = self._client(self.gateway_base, GATEWAY_KEY)
            self.provider_probe = ProviderProbe(self._provider)
            return self  # noqa: TRY300 - return only after all processes and clients are ready
        except BaseException as error:
            await self.__aexit__(type(error), error, error.__traceback__)
            raise

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        try:
            for client in reversed(self._clients):
                await client.aclose()
        finally:
            self._clients.clear()
            self.gateway_client = self.core_client = None
            try:
                self._stop(self.gateway_process)
            finally:
                self.gateway_process = None
                try:
                    self._stop(self.core_process)
                finally:
                    self.core_process = None
                    try:
                        if self._provider is not None and self._provider_thread is not None:
                            self._provider.shutdown()
                    finally:
                        if self._provider is not None:
                            self._provider.server_close()
                        if self._provider_thread is not None:
                            self._provider_thread.join(timeout=5)
                        self._provider = None
                        self._provider_thread = None
                        if self._workspace is not None:
                            shutil.rmtree(self._workspace, ignore_errors=True)
                        self._workspace = None

    def _clean_environment(self) -> dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith((
                "POWERCONTEXT_",
                "PC_GATEWAY_",
                "OPENAI_",
                "ANTHROPIC_",
                "GOOGLE_API_KEY",
                "AZURE_OPENAI_",
            ))
        }
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env.pop(key, None)
        env.update(PYTHONUNBUFFERED="1", PYTHONPATH=str(self.core_source / "src"), NO_PROXY="127.0.0.1,localhost")
        return env

    def _start(self, command: list[str], env: dict[str, str], log: Path) -> subprocess.Popen[bytes]:
        handle = log.open("wb")
        try:
            return subprocess.Popen(command, env=env, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
        finally:
            handle.close()

    def _client(self, base_url: str, token: str) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            base_url=base_url,
            timeout=self.timeout_seconds,
            trust_env=False,
            headers={"authorization": f"Bearer {token}"},
        )
        self._clients.append(client)
        return client

    async def _ready(self, url: str, process: subprocess.Popen[bytes], log: Path) -> None:
        deadline = time.monotonic() + 60
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise GatewayFixtureError(f"process exited ({process.returncode}); see {log}")
                try:
                    if (await client.get(url)).status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
        raise GatewayFixtureError(f"readiness timed out; see {log}")

    @staticmethod
    def _stop(process: subprocess.Popen[bytes] | None) -> None:
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


__all__ = ["CORE_TOKEN", "GATEWAY_KEY", "PROVIDER_KEY", "GatewayFixtureError", "GatewayProcessFixture", "ProviderProbe"]
