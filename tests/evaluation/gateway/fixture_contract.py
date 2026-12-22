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
"""The narrow #2466 fixture contract consumed by the G8-A evaluator."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol, Self

import httpx


class ProviderProbe(Protocol):
    """Control and observation surface without retaining request or response content."""

    received_count: int
    last_request_sha256: str | None
    last_request_bytes: int | None
    request_mismatches: int

    def configure_response(self, body: bytes, *, status: int = 200) -> None: ...

    def expect_request_sha256(self, digest: str | None) -> None: ...

    def expect_request_json(self, value: Any | None, size: int | None) -> None: ...


class GatewayProcessFixture(Protocol):
    """Stable fields exposed by the real-process #2466 fixture."""

    core_base: str
    gateway_base: str
    provider_base: str
    scope_id: str
    core_client: httpx.AsyncClient
    gateway_client: httpx.AsyncClient
    provider_probe: ProviderProbe
    core_process: Any
    gateway_process: Any

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None: ...


def load_fixture_class() -> type[GatewayProcessFixture]:
    """Load the shared fixture only; never silently fall back to local orchestration."""

    try:
        from tests.e2e.gateway_process_fixture import GatewayProcessFixture as fixture_class
    except ImportError as error:
        raise RuntimeError(  # noqa: TRY003
            "G8-A requires #2466's tests.e2e.gateway_process_fixture; "
            "the evaluator must not create a second process harness"
        ) from error
    return fixture_class


def fixture_arguments(
    *,
    gateway_binary: Path,
    core_source: Path,
    core_python: Path,
    output_dir: Path,
    response_bytes: int,
    provider_delay_ms: int,
    timeout_seconds: float,
    target_binding_required: bool = False,
) -> dict[str, Any]:
    """Build the constructor arguments shared by #2466 and the G8-A consumer."""

    return {
        "gateway_binary": gateway_binary,
        "core_source": core_source,
        "core_python": core_python,
        "output_dir": output_dir,
        "response_bytes": response_bytes,
        "provider_delay_ms": provider_delay_ms,
        "timeout_seconds": timeout_seconds,
        "target_binding_required": target_binding_required,
    }
