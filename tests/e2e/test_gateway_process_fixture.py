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

"""Acceptance tests for the reusable real-process Gateway fixture."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
from pathlib import Path
from threading import Thread

import httpx
import pytest

from tests.e2e.gateway_process_fixture import (
    GatewayFixtureError,
    GatewayProcessFixture,
    ProviderProbe,
    _Provider,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _default_core_python() -> Path:
    """Return the project interpreter without assuming a POSIX virtualenv layout."""
    executable = Path(sys.executable)
    venv = PROJECT_ROOT / ".venv"
    if executable.is_relative_to(venv):
        return executable
    provisioned = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return provisioned if provisioned.is_file() else executable


CORE_PYTHON = _default_core_python()
GATEWAY_BINARY = Path(os.environ.get("PC_GATEWAY_BINARY", str(PROJECT_ROOT / "gateway/target/release/pc-gateway")))
SKIP_GATEWAY_REASON = "Build the configured Gateway binary first"


def _configured_core_python() -> Path:
    return Path(os.environ.get("PC_GATEWAY_CORE_PYTHON", str(CORE_PYTHON)))


def _request(size: int = 1024) -> bytes:
    prefix = b'{"model":"bench-model","max_tokens":65536,"messages":[{"role":"user","content":"'
    suffix = b'"}],"stream":false}'
    return prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix


@pytest.mark.anyio
@pytest.mark.parametrize("target_binding_required", [False, True], ids=["compatible", "core-bound"])
@pytest.mark.skipif(not GATEWAY_BINARY.is_file(), reason=SKIP_GATEWAY_REASON)
async def test_fixture_uses_real_listeners_and_checks_configured_upstream(
    tmp_path: Path, target_binding_required: bool
) -> None:
    request = _request()
    response = (
        b'{"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"model":"bench-model"}'
    )
    async with GatewayProcessFixture(
        gateway_binary=GATEWAY_BINARY,
        core_source=PROJECT_ROOT,
        core_python=_configured_core_python(),
        output_dir=tmp_path,
        response_bytes=1024,
        provider_delay_ms=0,
        target_binding_required=target_binding_required,
        upstream_chat_override=("http://127.0.0.1:1/v1/chat/completions" if target_binding_required else None),
    ) as fixture:
        assert fixture.core_process is not None
        assert fixture.gateway_process is not None
        assert fixture.core_process.poll() is None
        assert fixture.gateway_process.poll() is None
        assert fixture.core_base.startswith("http://127.0.0.1:")
        assert fixture.gateway_base.startswith("http://127.0.0.1:")
        assert fixture.provider_base.startswith("http://127.0.0.1:")
        gateway = fixture.gateway_client
        probe = fixture.provider_probe
        assert gateway is not None
        assert probe is not None
        probe.configure_response(response)
        result = await gateway.post(
            "/gateway/v1/chat/completions",
            content=request,
            headers={"content-type": "application/json"},
        )
        assert result.status_code == 200, result.text
        assert result.content == response
        assert probe.received_count == 1
        assert probe.request_mismatches == 0
        core_log = (tmp_path / "core.log").read_text()
        assert '"event": "core_context_check", "status": 200' in core_log
    assert fixture.core_process is None
    assert fixture.gateway_process is None
    assert not (tmp_path / "core-workspace").exists()


@pytest.mark.anyio
async def test_fixture_rejects_missing_binary_before_starting_processes(tmp_path: Path) -> None:
    fixture = GatewayProcessFixture(
        gateway_binary=tmp_path / "missing-pc-gateway",
        core_source=PROJECT_ROOT,
        core_python=_configured_core_python(),
        output_dir=tmp_path,
        response_bytes=1024,
    )
    with pytest.raises(GatewayFixtureError, match="Gateway binary does not exist"):
        await fixture.__aenter__()
    assert fixture.core_process is None
    assert fixture.gateway_process is None
    assert fixture.provider_probe is None


@pytest.mark.anyio
async def test_fixture_rejects_missing_core_interpreter_before_starting_processes(tmp_path: Path) -> None:
    gateway_binary = tmp_path / "pc-gateway"
    gateway_binary.write_bytes(b"")
    fixture = GatewayProcessFixture(
        gateway_binary=gateway_binary,
        core_source=PROJECT_ROOT,
        core_python=tmp_path / "missing-python",
        output_dir=tmp_path,
        response_bytes=1024,
    )
    with pytest.raises(GatewayFixtureError, match="Core interpreter does not exist"):
        await fixture.__aenter__()
    assert fixture.provider_probe is None
    assert fixture.core_process is None
    assert fixture.gateway_process is None
    assert not (tmp_path / "core-workspace").exists()


@pytest.mark.anyio
async def test_fixture_closes_provider_when_workspace_setup_fails(tmp_path: Path) -> None:
    workspace = tmp_path / "core-workspace"
    workspace.write_text("existing file")
    fixture = GatewayProcessFixture(
        gateway_binary=CORE_PYTHON,
        core_source=PROJECT_ROOT,
        core_python=_configured_core_python(),
        output_dir=tmp_path,
        response_bytes=1024,
    )
    try:
        with pytest.raises(FileExistsError):
            await fixture.__aenter__()
        assert fixture.core_process is None
        assert fixture.gateway_process is None
        host, port = fixture.provider_base.removeprefix("http://").split(":")
        with pytest.raises(OSError), socket.create_connection((host, int(port)), timeout=1):
            pass
        assert workspace.read_text() == "existing file"
    finally:
        await fixture.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_fixture_keeps_core_startup_diagnostics_and_cleans_up(tmp_path: Path) -> None:
    fixture = GatewayProcessFixture(
        gateway_binary=CORE_PYTHON,
        core_source=tmp_path / "missing-source",
        core_python=_configured_core_python(),
        output_dir=tmp_path,
        response_bytes=1024,
    )
    with pytest.raises(GatewayFixtureError, match="process exited"):
        await fixture.__aenter__()
    assert "Core source tree is missing src/powercontext" in (tmp_path / "core.log").read_text()
    assert fixture.core_process is None
    assert fixture.gateway_process is None
    assert not (tmp_path / "core-workspace").exists()


@pytest.mark.anyio
@pytest.mark.skipif(not GATEWAY_BINARY.is_file(), reason=SKIP_GATEWAY_REASON)
async def test_fixture_input_block_has_zero_provider_sends(tmp_path: Path) -> None:
    request = _request().replace(b"x" * len(b"synthetic-forbidden-value"), b"synthetic-forbidden-value", 1)
    async with GatewayProcessFixture(
        gateway_binary=GATEWAY_BINARY,
        core_source=PROJECT_ROOT,
        core_python=_configured_core_python(),
        output_dir=tmp_path,
        response_bytes=1024,
        provider_delay_ms=0,
    ) as fixture:
        gateway = fixture.gateway_client
        probe = fixture.provider_probe
        assert gateway is not None
        assert probe is not None
        result = await gateway.post(
            "/gateway/v1/chat/completions", content=request, headers={"content-type": "application/json"}
        )
        assert result.status_code == 403, result.text
        assert probe.received_count == 0
        assert b"synthetic-forbidden-value" not in result.content


@pytest.mark.anyio
async def test_provider_probe_counts_unauthorized_requests() -> None:
    server = _Provider(response_bytes=128, delay_ms=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        probe = ProviderProbe(server)
        body = b"unauthorized provider payload"
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(f"http://127.0.0.1:{server.server_port}/v1/chat/completions", content=body)

        assert response.status_code == 401
        assert probe.received_count == 1
        assert probe.last_request_sha256 == hashlib.sha256(body).hexdigest()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.anyio
async def test_provider_probe_verifies_registered_json_without_retaining_body() -> None:
    server = _Provider(response_bytes=128, delay_ms=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        probe = ProviderProbe(server)
        expected = {"model": "bench-model", "messages": [{"content": "x" * 120}], "stream": False}
        probe.expect_request_json(expected, len(json.dumps(expected, separators=(",", ":")).encode()))
        async with httpx.AsyncClient(trust_env=False) as client:
            reordered = {"stream": False, "messages": expected["messages"], "model": "bench-model"}
            await client.post(
                f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                content=json.dumps(reordered, separators=(",", ":")).encode(),
            )
            assert probe.request_mismatches == 0
            assert probe.last_request_bytes == len(json.dumps(expected, separators=(",", ":")).encode())
            shortened = {"stream": False, "messages": [{"content": "x" * 119}], "model": "bench-model"}
            await client.post(
                f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                content=json.dumps(shortened, separators=(",", ":")).encode(),
            )
            assert probe.request_mismatches == 1
            altered = {"stream": False, "messages": [{"content": "y" * 120}], "model": "bench-model"}
            await client.post(
                f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                content=json.dumps(altered, separators=(",", ":")).encode(),
            )
            assert probe.request_mismatches == 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
