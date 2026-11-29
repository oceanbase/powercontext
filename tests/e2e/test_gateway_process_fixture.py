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

import os
from pathlib import Path

import pytest

from tests.e2e.gateway_process_fixture import GatewayFixtureError, GatewayProcessFixture

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CORE_PYTHON = PROJECT_ROOT / ".venv/bin/python"
GATEWAY_BINARY = Path(
    os.environ.get("PC_GATEWAY_BINARY", str(PROJECT_ROOT / "gateway/target/release/pc-gateway"))
)


def _request(size: int = 1024) -> bytes:
    prefix = b'{"model":"bench-model","max_tokens":65536,"messages":[{"role":"user","content":"'
    suffix = b'"}],"stream":false}'
    return prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix


@pytest.mark.anyio
@pytest.mark.skipif(not GATEWAY_BINARY.is_file(), reason="Build the release Gateway binary first")
async def test_fixture_uses_real_listeners_and_core_approved_target(tmp_path: Path) -> None:
    request = _request()
    response = (
        b'{"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"model":"bench-model"}'
    )
    async with GatewayProcessFixture(
        gateway_binary=GATEWAY_BINARY,
        core_source=PROJECT_ROOT,
        core_python=Path(os.environ.get("PC_GATEWAY_CORE_PYTHON", str(CORE_PYTHON))),
        output_dir=tmp_path,
        response_bytes=1024,
        provider_delay_ms=0,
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
            headers={
                "content-type": "application/json",
                "X-Upstream-URL": "http://127.0.0.1:1/v1/chat/completions",
            },
        )
        assert result.status_code == 200, result.text
        assert result.content == response
        assert probe.received_count == 1
        assert probe.request_mismatches == 0
    assert fixture.core_process is None
    assert fixture.gateway_process is None
    assert not (tmp_path / "core-workspace").exists()


@pytest.mark.anyio
async def test_fixture_rejects_missing_binary_before_starting_processes(tmp_path: Path) -> None:
    fixture = GatewayProcessFixture(
        gateway_binary=tmp_path / "missing-pc-gateway",
        core_source=PROJECT_ROOT,
        core_python=CORE_PYTHON,
        output_dir=tmp_path,
        response_bytes=1024,
    )
    with pytest.raises(GatewayFixtureError, match="Gateway binary does not exist"):
        await fixture.__aenter__()
    assert fixture.core_process is None
    assert fixture.gateway_process is None
    assert fixture.provider_probe is None


@pytest.mark.anyio
async def test_fixture_keeps_core_startup_diagnostics_and_cleans_up(tmp_path: Path) -> None:
    fixture = GatewayProcessFixture(
        gateway_binary=Path("/usr/bin/false"),
        core_source=tmp_path / "missing-source",
        core_python=CORE_PYTHON,
        output_dir=tmp_path,
        response_bytes=1024,
    )
    with pytest.raises(GatewayFixtureError, match="process exited"):
        await fixture.__aenter__()
    assert (tmp_path / "core.log").is_file()
    assert fixture.core_process is None
    assert fixture.gateway_process is None
    assert not (tmp_path / "core-workspace").exists()


@pytest.mark.anyio
@pytest.mark.skipif(not GATEWAY_BINARY.is_file(), reason="Build the release Gateway binary first")
async def test_fixture_input_block_has_zero_provider_sends(tmp_path: Path) -> None:
    request = _request().replace(b"x" * len(b"synthetic-forbidden-value"), b"synthetic-forbidden-value", 1)
    async with GatewayProcessFixture(
        gateway_binary=GATEWAY_BINARY,
        core_source=PROJECT_ROOT,
        core_python=CORE_PYTHON,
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
