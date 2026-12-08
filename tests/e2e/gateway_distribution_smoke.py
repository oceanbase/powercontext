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

"""Exercise an unpacked Gateway against real disposable Core and a controlled provider."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from typing import Any

import httpx


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


@contextmanager
def process(command: list[str], env: dict[str, str], directory: Path, name: str):
    with (directory / f"{name}.log").open("w") as log:
        child = subprocess.Popen(command, cwd=directory, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        try:
            yield child
        except BaseException:
            log.flush()
            # Only isolated test processes without provider credentials write these logs.
            print(f"--- {name} process diagnostics ---", file=sys.stderr)
            print((directory / f"{name}.log").read_text(errors="replace")[-24000:], file=sys.stderr)
            raise
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


async def ready(child, client: httpx.AsyncClient, path: str) -> dict[str, Any]:
    for _ in range(240):
        require(child.poll() is None, "Distribution process exited before readiness")
        try:
            response = await client.get(path)
            if response.status_code == 200:
                return response.json()
        except httpx.TransportError:
            pass
        await asyncio.sleep(0.25)
    message = "Distribution startup timed out"
    raise RuntimeError(message)


def free_tcp_port() -> int:
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        return int(reserved.getsockname()[1])


def provider_payload(protocol: str) -> dict[str, Any]:
    if protocol == "openai-chat":
        return {
            "id": "chatcmpl-distribution",
            "object": "chat.completion",
            "model": "test",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Windows 网关已检查"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16},
        }
    return {
        "id": "resp-distribution",
        "object": "response",
        "model": "test",
        "status": "completed",
        "output": [
            {
                "type": "message",
                "id": "msg-distribution",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "Windows 网关已检查", "annotations": []}],
            }
        ],
        "usage": {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16},
    }


class ControlledProvider(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, protocol: str):
        super().__init__(("127.0.0.1", 0), ControlledProviderHandler)
        self.protocol = protocol
        self.lock = Lock()
        self.requests: list[dict[str, Any]] = []
        self.authorizations: list[str] = []


class ControlledProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib override signature
        pass

    def do_POST(self) -> None:
        provider = self.server
        assert isinstance(provider, ControlledProvider)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length))
            require(request["model"] == "test", "Gateway changed the controlled model")
            with provider.lock:
                provider.requests.append(request)
                provider.authorizations.append(self.headers.get("Authorization", ""))
            streaming = provider.protocol == "openai-chat" and request.get("stream") is True
            if streaming:
                chunks = [
                    {
                        "model": "test",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": "Windows 网关已检查"},
                                "finish_reason": None,
                            }
                        ],
                    },
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                ]
                body = (
                    "".join(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks).encode()
                    + b"data: [DONE]\n\n"
                )
            else:
                payload = provider_payload(provider.protocol)
                body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(200 if streaming or provider.protocol == "openai-responses" else 201)
            self.send_header("Content-Type", "text/event-stream" if streaming else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass
        except Exception as error:  # Report fixture failures through the HTTP response and test output.
            print(f"controlled provider failure: {error}", file=sys.stderr)
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
        finally:
            self.close_connection = True


@contextmanager
def controlled_provider(protocol: str):
    server = ControlledProvider(protocol)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        require(not thread.is_alive(), "Controlled provider did not stop")


async def smoke(binary: Path, directory: Path, core_transport: str, protocol: str) -> None:
    core_token, gateway_token = secrets.token_hex(24), secrets.token_hex(24)
    # Do not inherit provider credentials, model settings or a personal database.
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME"}
        and not key.startswith((
            "POWERCONTEXT_",
            "PC_GATEWAY_",
            "OPENAI_",
            "ANTHROPIC_",
            "OTEL_",
        ))
    }
    with controlled_provider(protocol) as provider:
        endpoint = f"http://127.0.0.1:{provider.server_port}/provider"
        core_port = free_tcp_port() if core_transport == "http" else None
        listener_env = (
            {
                "POWERCONTEXT_SERVER_HTTP_HOST": "127.0.0.1",
                "POWERCONTEXT_SERVER_HTTP_PORT": str(core_port),
            }
            if core_port is not None
            else {"POWERCONTEXT_SERVER_HTTP_UDS": str(directory / "core.sock")}
        )
        inference = {
            "protection": {
                "mode": "enforcing",
                "targets": {
                    "model": {
                        "endpoint": endpoint,
                        "model": "test",
                        "protocol": protocol,
                        "context_window_tokens": 65536,
                        "max_output_tokens": 64,
                        "validated_utf8_token_bound": True,
                        "allow_streaming": protocol == "openai-chat",
                    }
                },
            }
        }
        core_env = (
            env
            | listener_env
            | {
                "POWERCONTEXT_HOME": str(directory / "home"),
                "POWERCONTEXT_SERVER_DATABASE": json.dumps({
                    "kind": "sqlite",
                    # Forward slashes and a leading drive letter are accepted by SQLAlchemy
                    # on Windows; a backslash path inside a URL is not portable.
                    "url": f"sqlite+aiosqlite:///{(directory / 'core.db').as_posix()}",
                }),
                "POWERCONTEXT_SERVER_AUTH_TOKEN": core_token,
                "POWERCONTEXT_SERVER_ACCESS_MODE": "enforced",
                "POWERCONTEXT_SERVER_MCP_ENABLED": "true",
                "POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true",
                "POWERCONTEXT_SERVER_RUNTIME": json.dumps({"artifact_processing_families": []}),
                "POWERCONTEXT_SERVER_INFERENCE": json.dumps(inference),
                "POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET": secrets.token_hex(32),
            }
        )
        command = [
            sys.executable,
            "-c",
            "from powercontext.cli.app import main; main()",
            "server",
            "run",
            "--no-env-file",
        ]
        with process(command, core_env, directory, "core") as core:
            direct_transport = (
                httpx.AsyncHTTPTransport(uds=str(directory / "core.sock"))
                if core_port is None
                else httpx.AsyncHTTPTransport()
            )
            direct_base_url = "http://localhost" if core_port is None else f"http://127.0.0.1:{core_port}"
            async with httpx.AsyncClient(
                transport=direct_transport,
                base_url=direct_base_url,
                headers={"Authorization": f"Bearer {core_token}"},
                timeout=10,
                trust_env=False,
            ) as direct:
                capabilities = await ready(core, direct, "/v1/capabilities")
                info = (await direct.get("/v1/server-info")).json()
                created = await direct.post(
                    "/v1/scopes",
                    json={
                        "title": "Windows distribution",
                        "summary": "Gateway distribution acceptance",
                        "idempotency_key": f"distribution-{protocol}",
                    },
                )
                require(created.status_code == 201, created.text)
                scope = created.json()["scope_id"]
                granted = await direct.post(
                    "/v1/access/bindings/create",
                    json={
                        "subject": {"type": "service", "id": "server-token"},
                        "resource": {"type": "scope", "scope_id": scope},
                        "role": "scope.contributor",
                        "idempotency_key": f"distribution-{protocol}-contributor",
                    },
                )
                require(granted.status_code == 201, granted.text)

            port = free_tcp_port()
            core_link = (
                {"PC_GATEWAY_CORE_UDS": str(directory / "core.sock")}
                if core_port is None
                else {
                    "PC_GATEWAY_CORE_BASE": f"http://127.0.0.1:{core_port}",
                    "PC_GATEWAY_CORE_PROXY": "on",
                }
            )
            gateway_env = (
                env
                | core_link
                | {
                    "PC_GATEWAY_CORE_TOKEN": core_token,
                    "PC_GATEWAY_API_KEY": gateway_token,
                    "PC_GATEWAY_LISTEN": f"127.0.0.1:{port}",
                    "PC_GATEWAY_DEFAULT_SCOPE": scope,
                    "PC_GATEWAY_UPSTREAM_PROFILE": "model",
                    "PC_GATEWAY_UPSTREAM_URL_CHAT": endpoint,
                    "PC_GATEWAY_UPSTREAM_URL_RESPONSES": endpoint,
                    "PC_GATEWAY_UPSTREAM_API_KEY": "synthetic-distribution-provider-key",
                    "PC_GATEWAY_INJECTION": "off",
                    "PC_GATEWAY_SEDIMENT": "off",
                    "PC_GATEWAY_PREFIX_EXTRACTION": "off",
                    "PC_GATEWAY_STEERING": "off",
                    "RUST_LOG": "warn",
                }
            )
            with process([str(binary)], gateway_env, directory, "gateway") as gateway:
                base_url = f"http://127.0.0.1:{port}"
                async with httpx.AsyncClient(base_url=base_url, timeout=30, trust_env=False) as proxy:
                    health = await ready(gateway, proxy, "/healthz")
                    require(health == {"status": "ok", "service": "pc-gateway"}, "Unexpected Gateway health")
                    require((await proxy.get("/v1/capabilities")).status_code == 401, "Core authentication bypassed")
                    require(
                        (
                            await proxy.get("/v1/capabilities", headers={"Authorization": f"Bearer {gateway_token}"})
                        ).status_code
                        == 401,
                        "Gateway credential replaced Core authentication",
                    )
                    headers = {"Authorization": f"Bearer {core_token}"}
                    proxied = await proxy.get("/v1/capabilities", headers=headers)
                    require(proxied.status_code == 200 and proxied.json() == capabilities, "Core capabilities mismatch")
                    proxied_info = await proxy.get("/v1/server-info", headers=headers)
                    require(proxied_info.status_code == 200 and proxied_info.json() == info, "Core identity mismatch")

                    remembered = await proxy.post(
                        "/v1/memory/remember",
                        headers=headers,
                        json={
                            "scope_id": scope,
                            "kind": "fact",
                            "text": "Windows 11 中文网关保留端口 8123。",
                        },
                    )
                    require(remembered.status_code == 200, remembered.text)
                    prepared_response = await proxy.post(
                        "/v1/context/prepare",
                        headers=headers,
                        json={
                            "scope_id": scope,
                            "query": "端口 8123",
                            "include_reuse": True,
                            "assembly": {"sections": [{"family": "memory", "limit": 8}]},
                        },
                    )
                    require(prepared_response.status_code == 200, prepared_response.text)
                    prepared = prepared_response.json()
                    require("8123" in prepared["context"]["content"], "Prepared memory was not usable through Gateway")

                    chat_body = {
                        "model": "test",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "safe"}],
                    }
                    responses_body = {
                        "model": "test",
                        "max_output_tokens": 64,
                        "input": [{"role": "user", "content": "safe"}],
                        "store": False,
                    }
                    prepared_content = prepared["context"]["content"]
                    if protocol == "openai-chat":
                        check_body = chat_body | {
                            "messages": [{"role": "user", "content": prepared_content}],
                        }
                        pointer = "/messages/0/content"
                    else:
                        check_body = responses_body | {
                            "input": [
                                {
                                    "role": "user",
                                    "content": [{"type": "input_text", "text": prepared_content}],
                                }
                            ],
                        }
                        pointer = "/input/0/content/0/text"
                    check_response = await proxy.post(
                        "/v1/context/check",
                        headers=headers,
                        json={
                            "scope_id": scope,
                            "phase": "before_send",
                            "target_profile": "model",
                            "payload": {
                                "schema": "powercontext.model-json-payload.v1",
                                "headers": {"content-type": "application/json"},
                                "body": json.dumps(check_body, ensure_ascii=False),
                            },
                            "prepared_contexts": [
                                {
                                    "binding": prepared["reuse"]["binding"],
                                    "location": {
                                        "schema": "powercontext.model-json-text-location.v1",
                                        "pointer": pointer,
                                        "start_byte": 0,
                                        "end_byte": len(prepared_content.encode()),
                                    },
                                }
                            ],
                        },
                    )
                    require(check_response.status_code == 200, check_response.text)
                    checked = check_response.json()
                    require(checked["decision"] == "allow" and checked["binding"], checked)

                    capture_response = await proxy.post(
                        "/v1/sources/content/batch",
                        headers=headers,
                        json={
                            "scope_id": scope,
                            "sources": [
                                {
                                    "source_id": "distribution-source",
                                    "content": "Windows 中文捕获证据 8123",
                                    "metadata": {"source": "distribution-smoke"},
                                }
                            ],
                        },
                    )
                    require(capture_response.status_code in {200, 202}, capture_response.text)
                    readback = await proxy.get(
                        f"/v1/scopes/{scope}/sources/content/distribution-source", headers=headers
                    )
                    require(
                        readback.status_code == 200 and readback.json()["content"] == "Windows 中文捕获证据 8123",
                        readback.text,
                    )

                    mcp_request = {
                        "jsonrpc": "2.0",
                        "id": "distribution-initialize",
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {},
                            "clientInfo": {"name": "windows-distribution-smoke", "version": "1"},
                        },
                    }
                    mcp_headers = headers | {"Accept": "application/json, text/event-stream"}
                    require(
                        (
                            await proxy.post(
                                "/mcp",
                                json=mcp_request,
                                headers={"Accept": "application/json, text/event-stream"},
                                follow_redirects=True,
                            )
                        ).status_code
                        == 401,
                        "MCP authentication bypassed",
                    )
                    mcp = await proxy.post("/mcp", json=mcp_request, headers=mcp_headers, follow_redirects=True)
                    require(mcp.status_code == 200, mcp.text)
                    initialized = (
                        mcp.json()
                        if mcp.headers["content-type"].startswith("application/json")
                        else next(json.loads(line[6:]) for line in mcp.text.splitlines() if line.startswith("data: "))
                    )
                    require(initialized["id"] == "distribution-initialize", initialized)

                    dashboard = await proxy.post(
                        "/dashboard/session",
                        data={"token": core_token},
                        headers={"Origin": base_url},
                        follow_redirects=False,
                    )
                    require(
                        dashboard.status_code == 303 and "set-cookie" in dashboard.headers,
                        f"Dashboard route was not forwarded: {dashboard.status_code} {dashboard.text}",
                    )

                    route = "chat/completions" if protocol == "openai-chat" else "responses"
                    path = f"/gateway/v1/{route}"
                    payload = chat_body if protocol == "openai-chat" else responses_body
                    denied = await proxy.post(path, json=payload)
                    require(denied.status_code == 401, "Model route authentication bypassed")
                    for stream in (False, True):
                        response = await proxy.post(
                            path,
                            headers={"Authorization": f"Bearer {gateway_token}"},
                            json=payload | {"stream": stream},
                        )
                        if stream and protocol == "openai-chat":
                            # Core's public Chat carrier still withholds native SSE. Controlled
                            # Gateway tests cover the upstream Chat SSE wire behavior separately.
                            require(response.status_code == 400, response.text)
                            require(
                                response.json() == {"decision": "withhold", "reason_codes": ["carrier_unsupported"]},
                                response.text,
                            )
                            continue
                        expected_status = 201 if protocol == "openai-chat" and not stream else 200
                        require(response.status_code == expected_status, response.text)
                        require("Windows 网关已检查" in response.text, response.text)
                        if stream:
                            require(response.headers["content-type"].startswith("text/event-stream"), response.text)
                            require("event: response.completed" in response.text, response.text)
                        else:
                            require(response.headers["content-type"].startswith("application/json"), response.text)
                    with provider.lock:
                        require(provider.requests, "Model traffic did not reach controlled provider")
                        require(
                            all(
                                value == "Bearer synthetic-distribution-provider-key"
                                for value in provider.authorizations
                            ),
                            "Provider authorization was not preserved",
                        )


def cleanup_directory(directory: Path) -> None:
    # Windows can briefly retain SQLite memory-mapped files after a child exits.
    for attempt in range(40):
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            return
        except OSError:
            if attempt == 39:
                print(f"warning: could not remove temporary Core directory {directory}", file=sys.stderr)
                shutil.rmtree(directory, ignore_errors=True)
                return
            time.sleep(0.25)
        else:
            return


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument(
        "--core-transport",
        choices=("uds", "http"),
        default=None,
        help="Core listener and Gateway transport (default: uds on Unix, http on Windows)",
    )
    parser.add_argument(
        "--protocol",
        choices=("openai-chat", "openai-responses"),
        default=None,
        help="Exercise one provider protocol; default runs both",
    )
    args = parser.parse_args()
    core_transport = args.core_transport or ("http" if os.name == "nt" else "uds")
    if core_transport == "uds" and os.name == "nt":
        parser.error("UDS is not supported on native Windows; use --core-transport http")
    protocols = [args.protocol] if args.protocol else ["openai-chat", "openai-responses"]
    for protocol in protocols:
        directory = Path(tempfile.mkdtemp(prefix="pcg-"))
        try:
            asyncio.run(smoke(args.binary.resolve(), directory, core_transport, protocol))
        finally:
            cleanup_directory(directory)
    print(
        "Gateway distribution: real Core prepare/check/capture, MCP/Dashboard, "
        "Chat/Responses JSON/SSE and authentication checks passed; controlled provider only"
    )


if __name__ == "__main__":
    main()
