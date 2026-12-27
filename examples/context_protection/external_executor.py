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

"""Single-request example for stateless content checks at model I/O boundaries.

The embedding application supplies trusted endpoint, protocol, credentials and
privacy mode from deployment configuration, an authenticated PowerContextClient,
and already-rendered JSON. This example performs no recall or context assembly.
It uses the same privacy mode as Core; callers cannot change it through model
request fields. Native cache settings must already be rendered in the payload.
Returned bytes still require application-level validation before tool execution.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from ipaddress import ip_address
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr, ValidationError

from powercontext.client import PowerContextClient
from powercontext.client.errors import ClientError
from powercontext.http import CheckContextRequest, ContextCheckResult, ModelJsonPayload


class ExecutionRefused(RuntimeError):
    """A content-free failure; a possible upstream attempt must not be blindly retried."""


@dataclass(frozen=True)
class TrustedTarget:
    """Deployment-owned model transport and privacy settings.

    Plaintext is permitted only on loopback for controlled local tests.
    """

    protocol: str
    endpoint: str
    privacy_mode: Literal["disabled", "shadow", "advisory", "enforcing"] = "enforcing"
    bearer: SecretStr | None = None
    max_request_bytes: int = 1_048_576
    max_response_bytes: int = 1_048_576
    timeout_seconds: float = 30

    def __post_init__(self) -> None:
        url = urlsplit(self.endpoint)
        try:
            local = ip_address(url.hostname or "").is_loopback
        except ValueError:
            local = url.hostname == "localhost"
        if (
            not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.scheme not in {"https", "http"}
            or (url.scheme == "http" and not local)
            or self.privacy_mode not in {"disabled", "shadow", "advisory", "enforcing"}
            or not 0 < self.timeout_seconds <= 600
            or not 0 < self.max_request_bytes <= 1_048_576
            or not 0 < self.max_response_bytes <= 1_048_576
        ):
            raise ValueError("invalid trusted execution target")  # noqa: TRY003


def _require_scan(result: ContextCheckResult, phase: str) -> None:
    if (
        result.phase != phase
        or result.mode != "enforcing"
        or result.decision != "allow"
        or not result.coverage.complete
    ):
        raise ExecutionRefused("content_scan_refused")


async def _exchange(
    target: TrustedTarget, raw_request: bytes, headers: dict[str, str]
) -> tuple[int, dict[str, str], bytes]:
    async with (
        httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(retries=0),
            follow_redirects=False,
            timeout=target.timeout_seconds,
            trust_env=False,
        ) as upstream,
        upstream.stream("POST", target.endpoint, content=raw_request, headers=headers) as response,
    ):
        if response.headers.get("content-encoding", "identity").lower() not in {"", "identity"}:
            raise ExecutionRefused("response_encoding_unsupported")
        raw_response = bytearray()
        async for chunk in response.aiter_raw():
            if len(raw_response) + len(chunk) > target.max_response_bytes:
                raise ExecutionRefused("response_too_large")
            raw_response.extend(chunk)
        return response.status_code, {"content-type": response.headers.get("content-type", "")}, bytes(raw_response)


async def execute_checked_json(
    *,
    powercontext: PowerContextClient,
    target: TrustedTarget,
    scope_id: str,
    payload: ModelJsonPayload,
) -> bytes:
    """Apply configured content checks and execute one request without automatic retry.

    Disabled mode performs no checks. Shadow and advisory observe input without
    blocking and do not scan output. Enforcing requires complete input and output
    scans. Caller cancellation and the transport timeout retain their usual meaning;
    no context credential or policy deadline bounds model generation.
    """
    # Snapshot mutable DTO children before the first await; later caller mutations
    # cannot change the bytes submitted for scanning and model execution.
    request = CheckContextRequest.model_validate({
        "scope_id": scope_id,
        "phase": "before_send",
        "protocol": target.protocol,
        "payload": payload.model_dump(mode="json", by_alias=True),
    })
    raw_request = request.root.payload.body.encode("utf-8")
    if len(raw_request) > target.max_request_bytes:
        raise ExecutionRefused("request_too_large")
    headers = dict(request.root.payload.headers)
    headers["accept-encoding"] = "identity"
    if target.bearer is not None:
        headers["authorization"] = "Bearer " + target.bearer.get_secret_value()
    try:
        async with asyncio.timeout(target.timeout_seconds):
            if target.privacy_mode == "enforcing":
                _require_scan(await powercontext.check_context(request), "before_send")
            elif target.privacy_mode in {"shadow", "advisory"}:
                # Observation failure does not introduce an execution block.
                with suppress(ClientError, ValidationError):
                    await powercontext.check_context(request)
            response_status, response_headers, raw_response = await _exchange(target, raw_request, headers)
            if target.privacy_mode == "enforcing":
                checked = await powercontext.check_context(
                    CheckContextRequest.model_validate({
                        "scope_id": scope_id,
                        "phase": "before_release",
                        "protocol": target.protocol,
                        "completion": "complete",
                        "payload": {
                            "schema": "powercontext.model-json-payload.v1",
                            "headers": response_headers,
                            "body": raw_response.decode("utf-8", errors="strict"),
                        },
                    })
                )
                _require_scan(checked, "before_release")
            if not 200 <= response_status < 300:
                raise ExecutionRefused("upstream_http_error")
            return raw_response
    except (TimeoutError, httpx.HTTPError, UnicodeError, ValidationError, ClientError):
        raise ExecutionRefused("execution_unavailable_or_uncertain") from None
