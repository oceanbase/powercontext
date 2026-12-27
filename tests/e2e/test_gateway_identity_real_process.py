# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Exercise deployment identity binding through real Core, Gateway and provider listeners."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from contextlib import asynccontextmanager, suppress

import httpx
import pytest
import uvicorn
from starlette.types import Receive, Scope, Send

from powercontext.builtin.authz import PrincipalRef
from powercontext.builtin.authz.composition import open_builtin_access_control
from powercontext.builtin.inference.privacy import InferenceProtectionConfig, UpstreamProfile
from powercontext.builtin.runtime import InferenceConfig
from powercontext.server.authentication import AuthenticationUnavailableError
from powercontext.server.factory import create_server_app
from tests.e2e.server_storage import prepare_server_database
from tests.e2e.test_context_protection_transports import _ADMIN, _Authentication, _create_scope, _settings
from tests.e2e.test_gateway_authentication import gateway_binary as gateway_binary
from tests.e2e.test_gateway_authentication import gateway_environment
from tests.e2e.test_rfc2086_transport_acceptance import upstream


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@asynccontextmanager
async def _live_gateway(binary, environment, directory):
    port = _free_port()
    environment = environment | {"PC_GATEWAY_LISTEN": f"127.0.0.1:{port}"}
    log = directory / f"gateway-{port}.log"
    with log.open("wb") as output:
        process = await asyncio.create_subprocess_exec(binary, env=environment, stdout=output, stderr=output)
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as gateway:
                try:
                    async with asyncio.timeout(20):
                        while True:
                            assert process.returncode is None, log.read_text()
                            with suppress(httpx.ConnectError, httpx.TimeoutException):
                                if (await gateway.get("/healthz", timeout=0.5)).status_code == 200:
                                    break
                            await asyncio.sleep(0.05)
                except TimeoutError:
                    pytest.fail(f"Gateway listener did not start: {log.read_text()}")
                yield gateway
        finally:
            if process.returncode is None:
                process.terminate()
                with suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=5)
                if process.returncode is None:
                    process.kill()
                    await process.wait()


async def _wait_for_readiness(gateway, status, diagnostic):
    async with asyncio.timeout(42):
        while True:
            response = await gateway.get("/readyz")
            if response.status_code == status:
                assert response.json() == diagnostic
                return
            await asyncio.sleep(0.25)


@pytest.mark.anyio
async def test_gateway_rpc_identity_does_not_follow_a_remapped_credential(tmp_path, gateway_binary):  # noqa: C901
    initial = PrincipalRef(type="service", id="gateway-service")
    replacement = PrincipalRef(type="service", id="gateway-replacement")
    credential = "Bearer gateway-service"
    auth_phase = ""

    class GatewayAuthentication(_Authentication):
        unavailable = False

        async def authenticate(self, request):
            if self.unavailable and request.headers.get("authorization") == credential:
                raise AuthenticationUnavailableError
            return await super().authenticate(request)

    authentication = GatewayAuthentication()

    settings = _settings(tmp_path)
    await asyncio.to_thread(prepare_server_database, settings)
    async with open_builtin_access_control(
        settings.database, bootstrap_administrators=(_ADMIN,), deployment_id="context-transports"
    ):
        pass

    provider_reply = json.dumps({
        "model": "test",
        "choices": [{"message": {"role": "assistant", "content": "provider answer"}, "finish_reason": "stop"}],
    }).encode()
    with upstream(provider_reply) as provider:
        profile = UpstreamProfile(
            endpoint=f"http://127.0.0.1:{provider.server_port}/provider",
            model="test",
            protocol="openai-chat",
            max_output_tokens=64,
            context_window_tokens=65536,
            validated_utf8_token_bound=True,
        )
        settings = settings.model_copy(
            update={
                "inference": InferenceConfig(
                    protection=InferenceProtectionConfig(mode="disabled", targets={"model": profile})
                )
            }
        )
        app = create_server_app(settings=settings, authentication_provider=authentication)

        async def remap_on_rpc(scope: Scope, receive: Receive, send: Send) -> None:
            if (
                scope["type"] == "http"
                and auth_phase == scope["path"]
                and b"x-powercontext-expected-gateway-identity" in dict(scope["headers"])
            ):
                authentication.principals[credential] = replacement
                try:
                    await app(scope, receive, send)
                finally:
                    authentication.principals[credential] = initial
                return
            if scope["type"] != "http" or scope["method"] != "POST":
                await app(scope, receive, send)
                return
            # This fixture changes the Authentication Provider's mapping, not the real Core verdict.
            received = []
            while True:
                message = await receive()
                received.append(message)
                if not message.get("more_body", False):
                    break
            request = json.loads(b"".join(message.get("body", b"") for message in received))
            phase = {
                "/v1/context/prepare": "prepare",
                "/v1/context/check": request.get("phase"),
                "/v1/sources/content/batch": "capture",
            }.get(scope["path"])

            async def replay():
                return received.pop(0) if received else await receive()

            async def respond(message):
                if phase == auth_phase and message["type"] == "http.response.start":
                    authentication.principals[credential] = initial
                await send(message)

            if phase == auth_phase:
                authentication.principals[credential] = replacement
            authentication.unavailable = phase == "before_send" and auth_phase == "before_send_unavailable"
            try:
                await app(scope, replay, respond)
            finally:
                authentication.unavailable = False

        core_port = _free_port()
        core = uvicorn.Server(uvicorn.Config(remap_on_rpc, host="127.0.0.1", port=core_port, log_level="error"))
        server_task = asyncio.create_task(core.serve())
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{core_port}",
                headers={"Authorization": "Bearer transport-admin"},
                trust_env=False,
            ) as admin:
                for _ in range(100):
                    if core.started:
                        break
                    await asyncio.sleep(0.05)
                assert core.started
                scope_id = await _create_scope(admin, "bound-gateway")
                for principal in (initial, replacement, _ADMIN):
                    roles = [("scope.contributor", {"type": "scope", "scope_id": scope_id})]
                    if principal != _ADMIN:
                        roles += [
                            ("gateway.user", {"type": "scope", "scope_id": scope_id}),
                            ("server.observer", {"type": "server", "deployment_id": "context-transports"}),
                        ]
                    for role, resource in roles:
                        grant = await admin.post(
                            "/v1/access/bindings/create",
                            json={
                                "subject": {"type": principal.type, "id": principal.id},
                                "resource": resource,
                                "role": role,
                                "idempotency_key": f"{principal.id}-{role}",
                            },
                        )
                        assert grant.status_code == 201, grant.text

                env = gateway_environment() | {
                    "PC_GATEWAY_CORE_BASE": str(admin.base_url),
                    "PC_GATEWAY_CORE_TOKEN": "gateway-service",
                    "PC_GATEWAY_API_KEY": "gateway-key",
                    "PC_GATEWAY_DEFAULT_SCOPE": "missing-default-scope",
                    "PC_GATEWAY_UPSTREAM_PROFILE": "model",
                    "PC_GATEWAY_UPSTREAM_URL_CHAT": profile.endpoint,
                    "PC_GATEWAY_INJECTION": "on",
                    "PC_GATEWAY_SEDIMENT": "on",
                }
                for discovery_path in ("/v1/capabilities", "/v1/server-info"):
                    auth_phase = discovery_path
                    async with _live_gateway(gateway_binary, env, tmp_path) as gateway:
                        rejected = await gateway.get("/readyz")
                        assert rejected.status_code == 503, rejected.text
                        assert rejected.json()["reason"] == "core_identity_rejected"
                        assert provider.received == []
                async with _live_gateway(gateway_binary, env | {"PC_GATEWAY_CORE_TOKEN": ""}, tmp_path) as gateway:
                    rejected = await gateway.get("/readyz")
                    assert rejected.status_code == 503, rejected.text
                    assert rejected.json()["reason"] == "core_identity_rejected"
                    assert rejected.json()["restart_required"] is True
                    for route in ("chat/completions", "responses"):
                        response = await gateway.post(
                            f"/gateway/v1/{route}", headers={"Authorization": "Bearer gateway-key"}, json={}
                        )
                        assert response.status_code == 503
                        assert "/readyz" in response.json()["detail"]
                        assert "automatically" not in response.json()["detail"]
                auth_phase = ""
                async with _live_gateway(gateway_binary, env, tmp_path) as gateway:
                    ready = {
                        "status": "ready",
                        "restart_required": False,
                        "default_scope": {"status": "not_checked"},
                    }
                    await _wait_for_readiness(gateway, 200, ready)
                    path = "/gateway/v1/chat/completions"
                    headers = {"Authorization": "Bearer gateway-key", "X-PowerContext-Scope-ID": scope_id}
                    sources_path = f"/v1/scopes/{scope_id}/sources"
                    assert (
                        await gateway.get("/v1/capabilities", headers={"Authorization": credential})
                    ).status_code == 404
                    assert (
                        await gateway.post(
                            path,
                            headers={"Authorization": "Bearer gateway-key"},
                            json={
                                "model": "test",
                                "max_tokens": 64,
                                "messages": [{"role": "user", "content": "no default"}],
                            },
                        )
                    ).status_code == 503
                    assert provider.received == []
                    for phase, expected_status, sends, sources in (
                        ("prepare", 503, 0, 0),
                        ("before_send", 503, 0, 0),
                        ("before_send_unavailable", 503, 0, 0),
                        ("before_release", 503, 1, 0),
                        ("capture", 200, 2, 0),
                        ("", 200, 3, 1),
                    ):
                        auth_phase = phase
                        response = await gateway.post(
                            path,
                            headers=headers,
                            json={
                                "model": "test",
                                "max_tokens": 64,
                                "messages": [{"role": "user", "content": f"turn {phase or 'authorized'}"}],
                            },
                        )
                        assert response.status_code == expected_status, (phase, response.text)
                        if expected_status == 503:
                            core_status = 503 if phase == "before_send_unavailable" else 403
                            assert response.json() == {
                                "decision": "gate_paused",
                                "detail": f"gate rejected: HTTP {core_status}",
                            }
                            assert "provider answer" not in response.text
                        else:
                            assert "provider answer" in response.text
                        assert len(provider.received) == sends
                        stored = await admin.get(sources_path)
                        assert stored.status_code == 200, stored.text
                        assert len(stored.json()["items"]) == sources

                    authentication.principals[credential] = replacement
                    rejected = await gateway.post(
                        path,
                        headers=headers,
                        json={
                            "model": "test",
                            "max_tokens": 64,
                            "messages": [{"role": "user", "content": "remapped principal"}],
                        },
                    )
                    assert rejected.status_code == 503, rejected.text
                    authentication.principals[credential] = initial
                    await _wait_for_readiness(gateway, 200, ready)
                    assert len(provider.received) == 3
        finally:
            core.should_exit = True
            await server_task


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("gateway_key", "core_token", "reason"),
    [
        (None, "core-token", "PC_GATEWAY_API_KEY is required"),
        ("same-token", "same-token", "must differ"),
    ],
)
async def test_gateway_rejects_missing_or_shared_credentials_before_listening(
    gateway_binary, gateway_key, core_token, reason
):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PC_GATEWAY_")}
    if gateway_key is not None:
        environment["PC_GATEWAY_API_KEY"] = gateway_key
    if core_token is not None:
        environment["PC_GATEWAY_CORE_TOKEN"] = core_token
    process = await asyncio.create_subprocess_exec(
        gateway_binary, env=environment, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        output, error = await asyncio.wait_for(process.communicate(), timeout=5)
        assert process.returncode == 2, (output + error).decode()
        assert reason.encode() in output + error
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
