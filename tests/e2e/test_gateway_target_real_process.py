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

"""Exercise the Core-owned destination through real Core, Gateway and upstream TCP listeners."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from contextlib import asynccontextmanager, suppress
from pathlib import Path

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

GATEWAY_BINARY = Path(__file__).resolve().parents[2] / "gateway/target/debug/pc-gateway"


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@asynccontextmanager
async def _live_gateway(binary, environment, directory):
    port = _free_port()
    environment |= {"PC_GATEWAY_LISTEN": f"127.0.0.1:{port}"}
    log = directory / "gateway.log"
    with log.open("wb") as output:
        process = await asyncio.create_subprocess_exec(binary, env=environment, stdout=output, stderr=output)
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as gateway:
                for _ in range(100):
                    assert process.returncode is None, log.read_text()
                    try:
                        if (await gateway.get("/healthz")).status_code == 200:
                            break
                    except httpx.ConnectError:
                        await asyncio.sleep(0.05)
                else:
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
                    "PC_GATEWAY_INJECTION": "on",
                    "PC_GATEWAY_SEDIMENT": "on",
                }
                async with _live_gateway(gateway_binary, env, tmp_path) as gateway:
                    ready = {
                        "status": "ready",
                        "restart_required": False,
                        "default_scope": {"status": "not_ready", "reason": "scope_not_found"},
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
                    await _wait_for_readiness(
                        gateway,
                        503,
                        {
                            "status": "not_ready",
                            "restart_required": False,
                            "reason": "core_identity_rejected",
                            "default_scope": {"status": "not_checked"},
                        },
                    )
                    authentication.principals[credential] = initial
                    await _wait_for_readiness(gateway, 200, ready)
                    assert len(provider.received) == 3
        finally:
            core.should_exit = True
            await server_task


@pytest.mark.anyio
@pytest.mark.skipif(not GATEWAY_BINARY.is_file(), reason="Build the real Gateway binary with cargo build first")
@pytest.mark.parametrize("route", ["chat/completions", "responses"])
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
async def test_real_gateway_sends_only_to_core_approved_a_and_never_to_b(tmp_path, route, mode):  # noqa: C901
    received_a: list[bytes] = []
    received_b: list[bytes] = []

    async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, received: list[bytes]) -> None:
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            # Count the request as soon as bytes arrive, including redirected GETs without a body.
            received.append(header)
            length = next(
                (
                    int(line.split(b":", 1)[1].strip())
                    for line in header.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                ),
                0,
            )
            payload = await reader.readexactly(length)
            received[-1] += payload
            if b"redirect-me" in payload and received is received_a:
                writer.write(
                    b"HTTP/1.1 307 Temporary Redirect\r\nLocation: "
                    + f"http://127.0.0.1:{port_b}/v1/{route}".encode()
                    + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                return
            body = json.dumps(
                {
                    "model": "test",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                }
                if route == "chat/completions"
                else {
                    "id": "resp-target",
                    "object": "response",
                    "model": "test",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "ok", "annotations": []}],
                        }
                    ],
                }
            ).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server_a = await asyncio.start_server(lambda rd, wr: upstream(rd, wr, received_a), "127.0.0.1", 0)
    server_b = await asyncio.start_server(lambda rd, wr: upstream(rd, wr, received_b), "127.0.0.1", 0)
    port_a = server_a.sockets[0].getsockname()[1]
    port_b = server_b.sockets[0].getsockname()[1]
    settings = _settings(tmp_path).model_copy(
        update={
            "inference": InferenceConfig(
                protection=InferenceProtectionConfig(
                    mode=mode,
                    targets={
                        "model": UpstreamProfile(
                            endpoint=f"http://127.0.0.1:{port_a}/v1/{route}",
                            model="test",
                            protocol="openai-chat" if route == "chat/completions" else "openai-responses",
                            max_output_tokens=64,
                            context_window_tokens=65536,
                            validated_utf8_token_bound=True,
                        )
                    },
                )
            ),
        }
    )
    await asyncio.to_thread(prepare_server_database, settings)
    async with open_builtin_access_control(
        settings.database, bootstrap_administrators=(_ADMIN,), deployment_id="context-transports"
    ):
        pass
    app = create_server_app(settings=settings, authentication_provider=_Authentication())
    core_port, gateway_port = _free_port(), _free_port()
    core = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=core_port, log_level="error"))
    core_task = asyncio.create_task(core.serve())
    process: asyncio.subprocess.Process | None = None
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{core_port}",
            headers={"Authorization": "Bearer transport-admin"},
            trust_env=False,
        ) as client:
            for _ in range(100):
                if core.started:
                    break
                await asyncio.sleep(0.05)
            assert core.started
            scope = await _create_scope(client, "gateway-real-target")
            for role in ("scope.viewer", "gateway.user"):
                grant = await client.post(
                    "/v1/access/bindings/create",
                    json={
                        "subject": {"type": "service", "id": _ADMIN.id},
                        "resource": {"type": "scope", "scope_id": scope},
                        "role": role,
                        "idempotency_key": f"gateway-real-{role}",
                    },
                )
                assert grant.status_code == 201, grant.text
            invocation_grant = grant.json()
            environment = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith(("PC_GATEWAY_", "POWERCONTEXT_SERVER_", "OPENAI_"))
            }
            environment.update({
                "PC_GATEWAY_CORE_BASE": f"http://127.0.0.1:{core_port}",
                "PC_GATEWAY_CORE_TOKEN": "transport-admin",
                "PC_GATEWAY_LISTEN": f"127.0.0.1:{gateway_port}",
                "PC_GATEWAY_UPSTREAM_PROFILE": "model",
                "PC_GATEWAY_UPSTREAM_PROFILE_RESPONSES": "model",
                "PC_GATEWAY_DEFAULT_SCOPE": scope,
                "PC_GATEWAY_API_KEY": "gateway-key",
            })
            process = await asyncio.create_subprocess_exec(
                str(GATEWAY_BINARY),
                env=environment,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway_port}", trust_env=False) as gateway:
                for _ in range(100):
                    if process.returncode is not None:
                        assert process.stderr is not None
                        pytest.fail(f"Gateway exited before ready: {(await process.stderr.read()).decode()}")
                    try:
                        if (await gateway.get("/healthz")).status_code == 200:
                            break
                    except httpx.ConnectError:
                        await asyncio.sleep(0.05)
                else:
                    pytest.fail("Gateway listener did not start")
                readiness = await gateway.get("/readyz")
                assert readiness.status_code == 200
                assert readiness.json() == {
                    "status": "ready",
                    "restart_required": False,
                    "default_scope": {"status": "ready"},
                }
                assert received_a == received_b == []
                path = f"/gateway/v1/{route}"
                payload = {"model": "test"} | (
                    {"max_tokens": 64, "messages": [{"role": "user", "content": "hello"}]}
                    if route == "chat/completions"
                    else {"max_output_tokens": 64, "store": False, "input": "hello"}
                )
                unauthorized = await gateway.post(path, json=payload)
                assert unauthorized.status_code == 401
                assert received_a == received_b == []
                wrong_model = await gateway.post(
                    path,
                    headers={"Authorization": "Bearer gateway-key"},
                    json=payload | {"model": "unapproved-model"},
                )
                assert wrong_model.status_code == 400, wrong_model.text
                assert wrong_model.json()["reason_codes"] == ["model_mismatch"]
                assert received_a == received_b == []
                if mode == "disabled":
                    other_route, other_payload = (
                        ("responses", {"model": "test", "input": "hello", "max_output_tokens": 64})
                        if route == "chat/completions"
                        else (
                            "chat/completions",
                            {"model": "test", "max_tokens": 64, "messages": [{"role": "user", "content": "hello"}]},
                        )
                    )
                    headers = {"Authorization": "Bearer gateway-key"}
                    mismatch = await gateway.post(f"/gateway/v1/{other_route}", headers=headers, json=other_payload)
                    assert mismatch.status_code == 503, mismatch.text
                    assert mismatch.json() == {
                        "decision": "gate_paused",
                        "detail": "malformed_verdict: target protocol mismatch",
                    }
                    assert received_a == received_b == []

                    unknown = environment | {
                        "PC_GATEWAY_UPSTREAM_PROFILE": "unknown-profile",
                        "PC_GATEWAY_UPSTREAM_PROFILE_RESPONSES": "unknown-profile",
                    }
                    async with _live_gateway(GATEWAY_BINARY, unknown, tmp_path) as unknown_gateway:
                        assert (await unknown_gateway.get("/readyz")).status_code == 200
                        rejected = await unknown_gateway.post(path, headers=headers, json=payload)
                        assert rejected.status_code == 400, rejected.text
                        assert rejected.json() == {"decision": "withhold", "reason_codes": ["target_unsupported"]}
                        assert received_a == received_b == []
                response = await gateway.post(
                    path,
                    headers={
                        "Authorization": "Bearer gateway-key",
                        "X-Upstream-URL": f"http://127.0.0.1:{port_b}/v1/{route}",
                    },
                    json=payload,
                )
                assert response.status_code == 200, response.text
                value = response.json()
                text = (
                    value["choices"][0]["message"]["content"]
                    if route == "chat/completions"
                    else value["output"][0]["content"][0]["text"]
                )
                assert text == "ok"
                assert len(received_a) == 1
                assert b'"hello"' in received_a[0]
                assert received_b == [], "Core profile A must not send any bytes to listener B"
                redirect_payload = json.loads(json.dumps(payload).replace("hello", "redirect-me"))
                redirected = await gateway.post(
                    path,
                    headers={"Authorization": "Bearer gateway-key"},
                    json=redirect_payload,
                )
                # The empty redirect body cannot form a valid release-check payload in any mode.
                assert redirected.status_code == 503, redirected.text
                assert redirected.json()["decision"] == "gate_paused"
                assert len(received_a) == 2
                assert received_b == [], "An upstream redirect must not reach listener B"
                revoked = await client.post(
                    "/v1/access/bindings/revoke",
                    json={
                        "binding_id": invocation_grant["binding_id"],
                        "expected_version": invocation_grant["version"],
                        "idempotency_key": "revoke-gateway-invocation",
                    },
                )
                assert revoked.status_code == 200, revoked.text
                denied = await gateway.post(path, headers={"Authorization": "Bearer gateway-key"}, json=payload)
                assert denied.status_code == 503, denied.text
                assert denied.json()["decision"] == "gate_paused"
                assert len(received_a) == 2, "A new send must observe revoked Gateway invocation authority"
                assert received_b == []
    finally:
        if process is not None:
            process.terminate()
            with suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=5)
            if process.returncode is None:
                process.kill()
                await process.wait()
        core.should_exit = True
        await core_task
        server_a.close()
        server_b.close()
        await server_a.wait_closed()
        await server_b.wait_closed()


@pytest.mark.anyio
@pytest.mark.skipif(not GATEWAY_BINARY.is_file(), reason="Build the real Gateway binary with cargo build first")
async def test_legacy_gateway_destination_configuration_fails_before_listening(tmp_path):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PC_GATEWAY_")}
    environment["PC_GATEWAY_UPSTREAM_URL_CHAT"] = "http://127.0.0.1:1/v1/chat/completions"
    environment["PC_GATEWAY_API_KEY"] = "gateway-key"
    environment["PC_GATEWAY_CORE_TOKEN"] = "core-token"  # noqa: S105 - synthetic test token
    process = await asyncio.create_subprocess_exec(
        str(GATEWAY_BINARY),
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output, error = await asyncio.wait_for(process.communicate(), timeout=5)
        assert process.returncode == 2, (output + error).decode()
        assert b"Gateway upstream URLs are no longer accepted" in output + error
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.anyio
@pytest.mark.skipif(not GATEWAY_BINARY.is_file(), reason="Build the real Gateway binary with cargo build first")
@pytest.mark.parametrize(
    ("gateway_key", "core_token", "reason"),
    [
        (None, "core-token", "PC_GATEWAY_API_KEY is required"),
        ("gateway-key", None, "PC_GATEWAY_CORE_TOKEN is required"),
        ("same-token", "same-token", "must differ"),
    ],
)
async def test_gateway_rejects_missing_or_shared_credentials_before_listening(gateway_key, core_token, reason):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PC_GATEWAY_")}
    if gateway_key is not None:
        environment["PC_GATEWAY_API_KEY"] = gateway_key
    if core_token is not None:
        environment["PC_GATEWAY_CORE_TOKEN"] = core_token
    process = await asyncio.create_subprocess_exec(
        str(GATEWAY_BINARY), env=environment, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        output, error = await asyncio.wait_for(process.communicate(), timeout=5)
        assert process.returncode == 2, (output + error).decode()
        assert reason.encode() in output + error
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
