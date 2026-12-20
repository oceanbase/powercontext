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
import io
import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from pydantic import SecretStr
from starlette.responses import JSONResponse, StreamingResponse

from powercontext.builtin.authz.composition import open_builtin_access_control
from powercontext.builtin.inference.privacy import InferenceProtectionConfig, UpstreamProfile
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import InferenceConfig, RuntimeConfig
from powercontext.env_file import read_environment_file
from powercontext.server.configuration import server_settings_context
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings
from powercontext.service.controller import ServiceController
from tests.builtin.artifacts.atomic_memory.test_prefixed_extraction import CANDIDATE, ENTRIES, OPERATIONS
from tests.e2e.server_startup import SERVER_STARTUP_TIMEOUT_SECONDS
from tests.e2e.server_storage import prepare_server_database
from tests.e2e.test_context_protection_transports import _ADMIN, _Authentication, _create_scope, _settings
from tests.test_service import FakeAdapter, _manager_probe

_ROOT = Path(__file__).resolve().parents[2]
GATEWAY_BINARY = Path(os.environ.get("CARGO_TARGET_DIR", _ROOT / "gateway/target")) / "debug/pc-gateway"


@pytest.fixture(scope="module", autouse=True)
def gateway_binary() -> Path:
    """Build the current checkout so a restored CI artifact cannot mask source changes."""
    cargo = shutil.which("cargo")
    if cargo is None:
        pytest.skip("Gateway acceptance requires the Rust toolchain")
    subprocess.run(
        [
            cargo,
            "build",
            "--locked",
            "-p",
            "pc-gateway-app",
            "--manifest-path",
            str(_ROOT / "gateway/Cargo.toml"),
        ],
        check=True,
        timeout=600,
    )
    return GATEWAY_BINARY


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def _wait_for_core_startup(core: uvicorn.Server, task: asyncio.Task[None]) -> None:
    deadline = asyncio.get_running_loop().time() + SERVER_STARTUP_TIMEOUT_SECONDS
    while not core.started:
        if task.done():
            await task
            pytest.fail("Core stopped before startup completed")
        if asyncio.get_running_loop().time() >= deadline:
            stacks = io.StringIO()
            for pending in asyncio.all_tasks():
                pending.print_stack(file=stacks)
            pytest.fail(f"Core did not start within {SERVER_STARTUP_TIMEOUT_SECONDS:g} seconds:\n{stacks.getvalue()}")
        await asyncio.sleep(0.05)


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["chat/completions", "responses"])
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
async def test_real_gateway_sends_only_to_core_approved_a_and_never_to_b(tmp_path, route, mode):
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
            await _wait_for_core_startup(core, core_task)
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
                "PC_GATEWAY_TARGET_BINDING": "required",
                "PC_GATEWAY_UPSTREAM_URL_CHAT": "",
                "PC_GATEWAY_UPSTREAM_URL_RESPONSES": "",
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
                assert (await gateway.get("/readyz")).status_code == 200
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


_LISTEN_TIMEOUT_SECONDS = 5.0


async def _wait_until_listening(process, port):
    async with httpx.AsyncClient(trust_env=False) as client:
        deadline = asyncio.get_running_loop().time() + _LISTEN_TIMEOUT_SECONDS
        while asyncio.get_running_loop().time() < deadline:
            if process.returncode is not None:
                output, error = await process.communicate()
                pytest.fail(f"Gateway exited before listening: {(output + error).decode()}")
            try:
                response = await client.get(f"http://127.0.0.1:{port}/healthz")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.05)
        pytest.fail("Gateway did not listen in time")


@pytest.mark.anyio
async def test_legacy_gateway_destination_configuration_still_starts():
    """Legacy URL settings remain accepted without opting in to target binding."""

    async def unavailable(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    core = await asyncio.start_server(unavailable, "127.0.0.1", 0)
    port = _free_port()
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PC_GATEWAY_")}
    environment["PC_GATEWAY_LISTEN"] = f"127.0.0.1:{port}"
    environment["PC_GATEWAY_CORE_BASE"] = f"http://127.0.0.1:{core.sockets[0].getsockname()[1]}"
    environment["PC_GATEWAY_UPSTREAM_URL_CHAT"] = "http://127.0.0.1:1/v1/chat/completions"
    environment["PC_GATEWAY_API_KEY"] = "gateway-key"
    environment["PC_GATEWAY_CORE_TOKEN"] = "core-token"  # noqa: S105 - synthetic test token
    process = await asyncio.create_subprocess_exec(
        str(GATEWAY_BINARY), env=environment, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        await _wait_until_listening(process, port)
    finally:
        if process.returncode is None:
            process.terminate()
            with suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=5)
            if process.returncode is None:
                process.kill()
                await process.wait()
        core.close()
        await core.wait_closed()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("gateway_key", "core_token", "listen_host", "reason"),
    [
        # Model listeners require a valid Gateway key distinct from any Core token.
        (None, "core-token", "0.0.0.0", "PC_GATEWAY_API_KEY is required"),  # noqa: S104 - non-loopback listener is the point
        ("same-token", "same-token", "127.0.0.1", "must differ"),
        ("gateway-key", "legacy:core-token", "127.0.0.1", "PC_GATEWAY_CORE_TOKEN must be a valid Bearer token"),
    ],
)
@pytest.mark.parametrize("binding", ["compatible", "required"])
async def test_gateway_rejects_unsafe_credentials_before_listening(
    gateway_key, core_token, listen_host, reason, binding
):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PC_GATEWAY_")}
    environment["PC_GATEWAY_LISTEN"] = f"{listen_host}:{_free_port()}"
    environment["PC_GATEWAY_TARGET_BINDING"] = binding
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


@pytest.mark.anyio
@pytest.mark.parametrize(
    "configuration,chat_url_setting,core_startup_delay",
    [
        ("separate-token", "PC_GATEWAY_UPSTREAM_URL_CHAT", 0),
        ("default-chat", "PC_GATEWAY_UPSTREAM_URL_CHAT", 0),
        ("legacy-chat-url", "PC_GATEWAY_UPSTREAM_URL", 0),
        pytest.param("legacy-chat-url", "PC_GATEWAY_UPSTREAM_URL", 6, id="slow-core-startup"),
    ],
)
async def test_compatible_destinations_keep_model_routes_and_authenticated_uds_forwarding(
    tmp_path, monkeypatch, configuration, chat_url_setting, core_startup_delay
):
    received: list[bytes] = []

    async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.append(await reader.read(65536))
        writer.write(
            b'HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: 19\r\nConnection: close\r\n\r\n{"error":"fixture"}'
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    default_chat = configuration == "default-chat"
    core_token = "core-token"  # noqa: S105 - synthetic test credential
    provider = await asyncio.start_server(upstream, "127.0.0.1", 9000 if default_chat else 0)
    provider_port = provider.sockets[0].getsockname()[1]
    original = _settings(tmp_path)
    settings = original.model_copy(
        update={
            "auth": original.auth.model_copy(
                update={"enabled": bool(core_token), "token": SecretStr(core_token or "")}
            ),
            "inference": InferenceConfig(
                protection=InferenceProtectionConfig(
                    mode="disabled",
                    targets={
                        "default": UpstreamProfile(
                            endpoint=f"http://127.0.0.1:{provider_port}/v1/chat/completions",
                            model="test",
                            protocol="openai-chat",
                        )
                    },
                )
            ),
        }
    )
    await asyncio.to_thread(prepare_server_database, settings)
    app = create_server_app(settings=settings)
    # Keep the private UDS below the platform's socket path limit.
    with tempfile.TemporaryDirectory(prefix="pc-paused-") as directory:
        uds = str(Path(directory) / "core.sock")
        core = uvicorn.Server(uvicorn.Config(app, uds=uds, log_level="error"))
        if core_startup_delay:
            original_startup = core.startup

            async def delayed_startup(sockets=None):
                await asyncio.sleep(core_startup_delay)
                await original_startup(sockets=sockets)

            monkeypatch.setattr(core, "startup", delayed_startup)
        core_task = asyncio.create_task(core.serve())
        process: asyncio.subprocess.Process | None = None
        try:
            await _wait_for_core_startup(core, core_task)
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=uds),
                base_url="http://core",
                headers={"Authorization": f"Bearer {core_token}"} if core_token else {},
                trust_env=False,
            ) as core_client:
                scope = await _create_scope(core_client, "gateway-legacy-compatible")
                granted = await core_client.post(
                    "/v1/access/bindings/create",
                    json={
                        "subject": {"type": "service", "id": "server-token"},
                        "resource": {"type": "scope", "scope_id": scope},
                        "role": "gateway.user",
                        "idempotency_key": "compatible-invocation",
                    },
                )
                assert granted.status_code == 201, granted.text
            gateway_port = _free_port()
            environment = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith(("PC_GATEWAY_", "POWERCONTEXT_SERVER_", "OPENAI_"))
            }
            environment.update({
                "PC_GATEWAY_CORE_UDS": uds,
                "PC_GATEWAY_LISTEN": f"127.0.0.1:{gateway_port}",
                "PC_GATEWAY_API_KEY": "gateway-key",
                "PC_GATEWAY_DEFAULT_SCOPE": scope,
                "PC_GATEWAY_INJECTION": "off",
                # A route-specific URL must take priority over the legacy alias.
                "PC_GATEWAY_UPSTREAM_URL": f"http://127.0.0.1:{provider_port}/unselected-chat-alias",
                chat_url_setting: f"http://127.0.0.1:{provider_port}/v1/chat/completions",
                "PC_GATEWAY_UPSTREAM_URL_RESPONSES": f"http://127.0.0.1:{provider_port}/v1/responses",
                "PC_GATEWAY_UPSTREAM_API_KEY": "provider-key",
            })
            if default_chat:
                del environment["PC_GATEWAY_UPSTREAM_URL_CHAT"]
                del environment["PC_GATEWAY_UPSTREAM_URL"]
                del environment["PC_GATEWAY_UPSTREAM_URL_RESPONSES"]
            if core_token:
                environment["PC_GATEWAY_CORE_TOKEN"] = core_token
            process = await asyncio.create_subprocess_exec(
                str(GATEWAY_BINARY),
                env=environment,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await _wait_until_listening(process, gateway_port)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway_port}", trust_env=False) as client:
                for route, body in [
                    ("chat/completions", {"model": "test", "messages": [{"role": "user", "content": "hi"}]}),
                    *([] if default_chat else [("responses", {"model": "test", "input": "hi"})]),
                ]:
                    response = await client.post(
                        f"/gateway/v1/{route}",
                        headers={"Authorization": "Bearer gateway-key"},
                        json=body,
                    )
                    assert response.status_code == 503, response.text
                    assert response.json() == {"error": "fixture"}
                forwarded = await client.get(
                    "/v1/capabilities", headers={"Authorization": f"Bearer {core_token}"} if core_token else {}
                )
                assert forwarded.status_code == 200, forwarded.text
                assert "powercontext.context-target.v1" in forwarded.json()["context_protection"]["check_versions"]
                assert (await client.get("/healthz")).status_code == 200
            assert len(received) == (1 if default_chat else 2)
            assert received[0].startswith(b"POST /v1/chat/completions HTTP/1.1")
            assert all(b"Bearer provider-key" in request for request in received)
        finally:
            if process is not None and process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except TimeoutError:
                    process.kill()
                    await process.wait()
            core.should_exit = True
            await asyncio.wait_for(core_task, timeout=10)
            provider.close()
            await provider.wait_closed()


@asynccontextmanager
async def _http_listener(app):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, access_log=False, log_level="error"))
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(30):
            while not server.started:
                if task.done():
                    await task
                    pytest.fail("Listener stopped during startup")
                await asyncio.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=15)


def _responses_result(text, input_tokens):
    return {
        "id": "resp_fixture",
        "object": "response",
        "model": "test",
        "status": "completed",
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        ],
        "usage": {"input_tokens": input_tokens, "output_tokens": 20, "input_tokens_details": {"cached_tokens": 200}},
    }


class _ExtractionProvider:
    """Serve the Agent Responses stream, its prefix continuations, and the ordinary extraction fallback."""

    def __init__(self):
        self.app = FastAPI()
        self.app.post("/v1/chat/completions")(self.generation)
        self.app.post("/responses")(self.agent)
        self.scenario = None
        self.upstream = []
        self.ordinary = []

    async def generation(self, request: Request):
        body = await request.json()
        if self.scenario is None:  # Core's generation readiness probe.
            text = "ok"
        else:
            self.ordinary.append(body)
            text = json.dumps(ENTRIES if len(self.ordinary) == 1 else OPERATIONS)
        return {
            "id": "chatcmpl_fixture",
            "object": "chat.completion",
            "model": "gpt-4o-mini",
            "created": 42,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 13, "total_tokens": 24},
        }

    async def agent(self, request: Request):
        body = await request.json()
        self.upstream.append(body)
        if not body["stream"]:
            if self.scenario == "failed-prefix":
                return JSONResponse({"error": "fixture"}, status_code=502)
            return _responses_result(json.dumps(ENTRIES if len(self.upstream) == 2 else OPERATIONS), 2_000)
        output = _responses_result("Recorded.", 10_000_000 if self.scenario == "costly" else 2_000)

        async def stream():
            for event in (
                {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": "Recorded."},
                {"type": "response.completed", "response": output},
            ):
                yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")


async def _verify_extraction(core, gw, core_calls, provider, scenario, prefixed, fallback):
    provider.scenario = scenario
    upstream = provider.upstream
    upstream.clear()
    provider.ordinary.clear()
    core_calls.clear()
    scope_id = await _create_scope(core, scenario)
    prompt = "We deploy only on Tuesdays. " + "release-" * (26_500 if scenario == "multipart" else 4_000)
    reply = await gw.post(
        "/gateway/v1/responses",
        headers={"X-PowerContext-Conversation-ID": scenario, "X-PowerContext-Scope-ID": scope_id},
        json={"model": "test", "stream": True, "input": prompt, "prompt_cache_key": "stable"},
    )
    assert reply.status_code == 200, reply.text
    assert "response.completed" in reply.text
    async with asyncio.timeout(5):
        while True:
            items = (await core.get(f"/v1/scopes/{scope_id}/sources")).raise_for_status().json()["items"]
            if items:
                break
            await asyncio.sleep(0.02)
    assert (len(items) > 1) == (scenario == "multipart")
    assert all("prefix_handle" not in item["metadata"] for item in items[:-1])
    assert items[-1]["metadata"]["prefix_handle"]
    assert items[-1]["metadata"]["prefix_output_tokens"] == 20
    flushed = (await core.post("/v1/memory/flush", json={"scope_id": scope_id})).raise_for_status()
    assert flushed.json()["processed_source_count"] == len(items)
    assert len(provider.ordinary) == fallback
    assert len(upstream) == 1 + prefixed
    original = upstream[0]
    assert original["stream"] is True
    for extract in upstream[1:]:
        assert extract["input"][: len(original["input"])] == original["input"]
        assert extract["prompt_cache_key"] == "stable"
    if prefixed == 2:
        assert upstream[2]["input"][:-2] == upstream[1]["input"]
    assert core_calls.count("/v1/context/prepare") == 1
    assert core_calls.count("/v1/sources/content/batch") == 1
    assert "/v1/context/check" not in core_calls
    assert "/v1/capabilities" not in core_calls
    memories = await core.post("/v1/memory/entries/list", json={"scope_id": scope_id})
    assert [m["text"] for m in memories.raise_for_status().json()["entries"]] == [CANDIDATE["text"]]


@pytest.mark.anyio
@pytest.mark.parametrize("callback_matches_gateway", [False, True], ids=["missing-callback-key", "installed-key"])
async def test_gateway_key_upgrade_preserves_prefix_reuse_and_memory_readback(
    tmp_path, monkeypatch, gateway_binary, caplog, callback_matches_gateway
):
    """Real Core and Gateway exercise both the legacy callback and the synchronized key."""
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    provider = _ExtractionProvider()
    core_calls = []
    port = _free_port()
    gateway_url = f"http://127.0.0.1:{port}"
    async with _http_listener(provider.app) as endpoint:
        server_file = tmp_path / ".env"
        server_file.write_text(
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini\n"
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={endpoint}/v1\n"
            f"POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL={gateway_url}\n"
        )
        server_file.chmod(0o600)
        gateway_file = tmp_path / "gateway.env"
        gateway_file.write_text(f"PC_GATEWAY_LISTEN=127.0.0.1:{port}\n")
        gateway_file.chmod(0o600)
        if callback_matches_gateway:
            adapter = FakeAdapter(tmp_path)
            ServiceController(adapter, probe=_manager_probe(adapter)).install(env_file=server_file)
            gateway_key = read_environment_file(gateway_file)["PC_GATEWAY_API_KEY"]
        else:
            gateway_key = "upgrade-gateway-key"
        with server_settings_context(env_file=server_file) as installed:
            inference = installed.inference
        settings = ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'capture.db'}"),
            mcp=McpConfig(enabled=False),
            # Flush each isolated window explicitly so the assertions can read its captured parts first.
            runtime=RuntimeConfig(artifact_processing_families=()),
            inference=inference,
        )
        app = create_server_app(settings=settings)

        async def observe(scope, receive, send):
            if scope["type"] == "http":
                core_calls.append(scope["path"])
            await app(scope, receive, send)

        async with (
            _http_listener(observe) as core_url,
            httpx.AsyncClient(base_url=core_url, trust_env=False, timeout=30) as core,
            httpx.AsyncClient(
                base_url=gateway_url, headers={"Authorization": f"Bearer {gateway_key}"}, trust_env=False
            ) as gw,
        ):
            env = {key: value for key, value in os.environ.items() if not key.startswith("PC_GATEWAY_")}
            env.update({
                "PC_GATEWAY_CORE_BASE": core_url,
                "PC_GATEWAY_LISTEN": f"127.0.0.1:{port}",
                "PC_GATEWAY_API_KEY": gateway_key,
                "PC_GATEWAY_UPSTREAM_URL_RESPONSES": f"{endpoint}/responses",
                "PC_GATEWAY_UPSTREAM_API_KEY": "fixture-key",
                "PC_GATEWAY_UPSTREAM_PROFILE_RESPONSES": "responses",
                "PC_GATEWAY_UPSTREAM_PROXY": "direct",
                "PC_GATEWAY_INJECTION": "on",
                "PC_GATEWAY_SEDIMENT": "on",
            })
            process = await asyncio.create_subprocess_exec(
                str(gateway_binary), env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            try:
                await _wait_until_listening(process, port)
                assert core_calls == ["/v1/capabilities"]
                if callback_matches_gateway:
                    for scenario, prefixed, fallback in (
                        ("upgrade", 2, 0),
                        ("multipart", 2, 0),
                        ("failed-prefix", 1, 2),
                        ("costly", 0, 2),
                    ):
                        await _verify_extraction(core, gw, core_calls, provider, scenario, prefixed, fallback)
                else:
                    with caplog.at_level(logging.INFO):
                        await _verify_extraction(core, gw, core_calls, provider, "upgrade", 0, 2)
                    assert any(
                        getattr(record, "fallback_reason", None) == "gateway_key_rejected"
                        for record in caplog.records
                        if getattr(record, "event", None) == "atomic_memory.prefixed_extraction"
                    )
            finally:
                if process.returncode is None:
                    process.terminate()
                    with suppress(TimeoutError):
                        await asyncio.wait_for(process.wait(), timeout=5)
                    if process.returncode is None:
                        process.kill()
                        await process.wait()
