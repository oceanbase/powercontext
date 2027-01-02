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

"""Spawned Rust Gateway + actual Python Core UDS + controlled local provider.

Core startup/build failures fail acceptance; this suite never substitutes a mock Core.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import time
from contextlib import ExitStack, closing, contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock, Thread

import httpx
import pytest

from tests.e2e.test_server_uds import _HEADERS, _TOKEN, _environment, _running_server

_ROOT = Path(__file__).resolve().parents[2]
_KEY = "disposable-gateway-lifecycle-key"


@pytest.fixture(scope="module")
def gateway_binary():
    cargo = shutil.which("cargo") or str(Path.home() / ".cargo/bin/cargo")
    subprocess.run(
        [
            cargo,
            "build",
            "--locked",
            "--manifest-path",
            str(_ROOT / "gateway/Cargo.toml"),
            "--target-dir",
            str(_ROOT / "gateway/target"),
            "-p",
            "pc-gateway-app",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return _ROOT / "gateway/target/debug/pc-gateway"


class _Provider(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, protocol, reply=None):
        super().__init__(("127.0.0.1", 0), _ProviderHandler)
        self.protocol = protocol
        self.reply = reply
        self.usage = None
        self.stream_reply = None
        self.lock = Lock()
        self.sends = 0
        self.hold = False
        self.hold_timeout = 15
        self.received = Event()
        self.release = Event()
        self.finished = Event()


class _ProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002 - stdlib override signature
        pass

    def do_POST(self):
        provider = self.server
        assert isinstance(provider, _Provider)
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert request["model"] == "test"
        streaming = request["stream"]
        assert provider.protocol == "openai-chat" or streaming is False
        with provider.lock:
            provider.sends += 1
            hold = provider.hold
        if hold:
            provider.received.set()
            assert provider.release.wait(provider.hold_timeout), "test did not release the remote provider"
        content = provider.reply(request) if provider.reply else "已检查"
        body = json.dumps(
            {
                **({"usage": provider.usage} if provider.usage else {}),
                "model": "test",
                "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            }
            if provider.protocol == "openai-chat"
            else {
                **({"usage": provider.usage} if provider.usage else {}),
                "id": "resp-local",
                "object": "response",
                "model": "test",
                "status": "completed",
                "output": [content]
                if isinstance(content, dict)
                else [
                    {
                        "type": "message",
                        "id": "msg-local",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": content, "annotations": []}],
                    }
                ],
            },
            ensure_ascii=False,
        ).encode()
        content_type = "application/json"
        if streaming and provider.stream_reply is not None:
            content_type, body = provider.stream_reply
        elif streaming:
            content_type = "text/event-stream"
            body = (
                "data: "
                + json.dumps(
                    {
                        "model": "test",
                        "choices": [
                            {"index": 0, "delta": {"role": "assistant", "content": "已检查"}, "finish_reason": None}
                        ],
                    },
                    ensure_ascii=False,
                )
                + "\n\ndata: "
                + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                + "\n\ndata: [DONE]\n\n"
            ).encode()
        try:
            self.send_response(200 if streaming or provider.protocol == "openai-responses" else 201)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # Local cancellation does not claim provider rollback.
        finally:
            if hold:
                provider.finished.set()


@contextmanager
def _gateway(binary, directory, uds, upstream, scope, *, disambiguation=False, extra_env=None):
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        address = reserved.getsockname()
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PC_GATEWAY_")}
    environment.update({
        "PC_GATEWAY_LISTEN": f"{address[0]}:{address[1]}",
        "PC_GATEWAY_CORE_UDS": str(uds),
        "PC_GATEWAY_CORE_TOKEN": _TOKEN,
        "PC_GATEWAY_UPSTREAM_URL": upstream,
        "PC_GATEWAY_UPSTREAM_URL_RESPONSES": upstream,
        "PC_GATEWAY_UPSTREAM_PROFILE": "model",
        "PC_GATEWAY_DEFAULT_SCOPE": scope,
        "PC_GATEWAY_API_KEY": _KEY,
        "PC_GATEWAY_INJECTION": "off",
        "PC_GATEWAY_MAX_CONCURRENT": "1",
    })
    if disambiguation:
        environment.update(PC_GATEWAY_INJECTION="on", PC_GATEWAY_CONTEXT_DISAMBIGUATION="on", PC_GATEWAY_STEERING="off")
    if extra_env:
        environment.update(extra_env)
    log = directory / "gateway.log"
    with log.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            [str(binary)], env=environment, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT
        )
        try:
            with httpx.Client(base_url=f"http://{address[0]}:{address[1]}", trust_env=False, timeout=5) as client:
                deadline = time.monotonic() + 15
                while True:
                    assert process.poll() is None and time.monotonic() < deadline, log.read_text()
                    try:
                        if client.get("/healthz").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.02)
                yield address, client, process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


def _raw_request(address, path, body, *, incomplete=False):
    payload = json.dumps(body, ensure_ascii=False).encode()
    connection = socket.create_connection(address, timeout=5)
    connection.sendall(
        f"POST {path} HTTP/1.1\r\nHost: local\r\nAuthorization: Bearer {_KEY}\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
        + (payload[:1] if incomplete else payload)
    )
    return connection


def _recovered(client, path, body):
    deadline = time.monotonic() + 5
    while True:
        response = client.post(path, headers={"Authorization": f"Bearer {_KEY}"}, json=body)
        if response.status_code != 503 or response.json().get("error") != "concurrency_limit":
            return response
        assert time.monotonic() < deadline, response.text
        time.sleep(0.01)


@pytest.mark.parametrize(
    ("protocol", "route", "items", "limit"),
    [
        ("openai-chat", "chat/completions", "messages", "max_tokens"),
        ("openai-chat", "chat/completions", "messages", "max_completion_tokens"),
        ("openai-responses", "responses", "input", "max_output_tokens"),
    ],
)
def test_disambiguation_respects_enforcing_core_output_limit(
    tmp_path, short_tmp_path, gateway_binary, protocol, route, items, limit
):
    calls = []

    def reply(request):
        calls.append(request)
        if len(request[items]) > 1:
            return '{"recall":false,"query":null}'
        return "Done."

    with _Provider(protocol, reply) as provider:
        worker = Thread(target=provider.serve_forever)
        worker.start()
        endpoint = f"http://127.0.0.1:{provider.server_port}/provider"
        environment = _environment(tmp_path)
        environment["POWERCONTEXT_SERVER_INFERENCE"] = json.dumps({
            "protection": {
                "mode": "enforcing",
                "targets": {
                    "model": {
                        "endpoint": endpoint,
                        "model": "test",
                        "protocol": protocol,
                        "context_window_tokens": 65536,
                        "max_output_tokens": 256,
                        "validated_utf8_token_bound": True,
                    }
                },
            }
        })
        uds = short_tmp_path / "core.sock"
        try:
            with _running_server(tmp_path, uds, environment) as (_, core):
                created = core.post(
                    "/v1/scopes",
                    json={
                        "title": "Gateway recall budget",
                        "summary": "Validate auxiliary admission during recall",
                        "idempotency_key": "recall-budget",
                    },
                )
                assert created.status_code == 201, created.text
                scope = created.json()["scope_id"]
                granted = core.post(
                    "/v1/access/bindings/create",
                    json={
                        "subject": {"type": "service", "id": "server-token"},
                        "resource": {"type": "scope", "scope_id": scope},
                        "role": "scope.contributor",
                        "idempotency_key": "gateway-recall-contributor",
                    },
                )
                assert granted.status_code == 201, granted.text
                with _gateway(gateway_binary, tmp_path, uds, endpoint, scope, disambiguation=True) as (_, client, _):
                    body = {"model": "test", limit: 256, items: [{"role": "user", "content": "Continue."}]}
                    if protocol == "openai-responses":
                        body["store"] = False
                    response = client.post(
                        f"/gateway/v1/{route}", headers={"Authorization": f"Bearer {_KEY}"}, json=body
                    )
                    assert response.is_success, response.text
                    assert [call[limit] for call in calls] == [256, 256]
                    assert len(calls[0][items]) == 2
                    assert calls[1][items] == body[items]
                    assert "Done." in response.text
        finally:
            provider.shutdown()
            worker.join()


def _model_request(protocol):
    messages = [{"role": "user", "content": "hello"}]
    if protocol == "openai-chat":
        return "/gateway/v1/chat/completions", {"model": "test", "max_tokens": 64, "messages": messages}
    return "/gateway/v1/responses", {"model": "test", "max_output_tokens": 64, "input": messages, "store": False}


@contextmanager
def _lifecycle_core(
    tmp_path,
    uds,
    endpoint,
    protocol,
    *,
    epoch_key=None,
    forbidden_values=(),
    native_codex=False,
    protection="enforcing",
):
    environment = _environment(tmp_path)
    environment["POWERCONTEXT_SERVER_INFERENCE"] = json.dumps({
        "protection": {
            "mode": protection,
            "forbidden_values": forbidden_values,
            "targets": {
                "model": {
                    "endpoint": endpoint,
                    "model": "test",
                    "protocol": protocol,
                    "context_window_tokens": 160000 if native_codex else 65536,
                    "allowed_cache_retention": ["provider-default"] if native_codex else [],
                    "max_output_tokens": 64,
                    "validated_utf8_token_bound": True,
                    "allow_streaming": native_codex or protocol == "openai-chat",
                }
            },
        }
    })
    roles = ["scope.contributor"]
    if native_codex:
        environment["POWERCONTEXT_SERVER_GATEWAY_TOOL_KEY"] = secrets.token_hex(32)
    if epoch_key:
        environment["POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN"] = epoch_key
        roles.append("gateway.user")
    with _running_server(tmp_path, uds, environment) as (_, core):
        created = core.post(
            "/v1/scopes",
            json={
                "title": "Gateway lifecycle",
                "summary": "HTTP/1 lifecycle acceptance",
                "idempotency_key": "gateway-lifecycle",
            },
        )
        assert created.status_code == 201, created.text
        scope = created.json()["scope_id"]
        for role in roles:
            granted = core.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": "service", "id": "server-token"},
                    "resource": {"type": "scope", "scope_id": scope},
                    "role": role,
                    "idempotency_key": f"gateway-{role}",
                },
            )
            assert granted.status_code == 201, granted.text
        yield core, scope


def _epoch_session(core, scope, epochs, headers):
    generation = core.get(f"{epochs}/process", headers=headers).raise_for_status().json()["generation"]
    return {"scope_id": scope, "conversation_id": "powercontext:session", "generation": generation}


def _open_session_epoch(core, scope, protocol, epoch_key):
    epochs = "/_powercontext/private/gateway-epochs"
    headers = {"X-PowerContext-Gateway-State": epoch_key}
    session = _epoch_session(core, scope, epochs, headers)
    opened = core.post(
        f"{epochs}/open",
        headers=headers,
        json={
            **session,
            "establishment_reference": "lifecycle-session",
            "expires_at": int(time.time()) + 3600,
            "compatibility": json.dumps([protocol, "model", "test", "epoch-v1"], separators=(",", ":")),
        },
    )
    assert opened.status_code == 200, opened.text
    return session, opened.json()["handle"]


@pytest.mark.parametrize("protocol", ["openai-chat", "openai-responses"])
@pytest.mark.parametrize("internal_first", [False, True], ids=["turn-first", "internal-first"])
def test_internal_requests_share_the_session_epoch(tmp_path, short_tmp_path, gateway_binary, protocol, internal_first):
    epoch_key = "disposable-epoch-key"
    uds = short_tmp_path / "core.sock"
    path, body = _model_request(protocol)
    headers = {
        "Authorization": f"Bearer {_KEY}",
        "Content-Type": "application/json",
        "X-PowerContext-Conversation-ID": "session",
    }
    internal = headers | {"X-PowerContext-Turn": "internal"}
    first, competing = (internal, headers) if internal_first else (headers, internal)
    settings = {"PC_GATEWAY_STATE_TOKEN": epoch_key, "PC_GATEWAY_MAX_CONCURRENT": "2"}
    with _Provider(protocol) as provider:
        endpoint = f"http://127.0.0.1:{provider.server_port}/provider"
        with (
            _lifecycle_core(tmp_path, uds, endpoint, protocol, epoch_key=epoch_key) as (core, scope),
            _gateway(gateway_binary, tmp_path, uds, endpoint, scope, extra_env=settings) as (address, client, _),
        ):
            _open_session_epoch(core, scope, protocol, epoch_key)
            provider.hold = True
            worker = Thread(target=provider.serve_forever)
            worker.start()
            try:
                with closing(http.client.HTTPConnection(*address, timeout=5)) as active:
                    active.request("POST", path, body=json.dumps(body), headers=first)
                    assert provider.received.wait(5), "provider did not receive the first request"
                    with provider.lock:
                        provider.hold = False
                    conflict = client.post(path, headers=competing, json=body)
                    assert conflict.status_code == 409, conflict.text
                    assert conflict.json()["code"] == "epoch_conflict"
                    provider.release.set()
                    with active.getresponse() as response:
                        assert response.status == (201 if protocol == "openai-chat" else 200)
                        assert "已检查" in response.read().decode()
                    assert provider.sends == 1
            finally:
                provider.release.set()
                provider.shutdown()
                worker.join()


def test_epoch_release_refusal_allows_a_new_request_without_resending(tmp_path, short_tmp_path, gateway_binary):
    epoch_key = "disposable-epoch-key"
    protocol = "openai-chat"
    uds = short_tmp_path / "core.sock"
    path, body = _model_request(protocol)
    headers = {"Authorization": f"Bearer {_KEY}", "X-PowerContext-Conversation-ID": "session"}
    settings = {"PC_GATEWAY_STATE_TOKEN": epoch_key}
    forbidden = "private-provider-output"
    with _Provider(protocol, reply=lambda request: forbidden) as provider:
        endpoint = f"http://127.0.0.1:{provider.server_port}/provider"
        with (
            _lifecycle_core(tmp_path, uds, endpoint, protocol, epoch_key=epoch_key, forbidden_values=[forbidden]) as (
                core,
                scope,
            ),
            _gateway(gateway_binary, tmp_path, uds, endpoint, scope, extra_env=settings) as (_, client, _),
        ):
            _open_session_epoch(core, scope, protocol, epoch_key)
            worker = Thread(target=provider.serve_forever)
            worker.start()
            try:
                refused = client.post(path, headers=headers, json=body)
                assert refused.status_code == 403, refused.text
                assert "forbidden_content" in refused.text
                assert forbidden not in refused.text
                assert provider.sends == 1

                provider.reply = None
                following = client.post(path, headers=headers, json=body)
                assert following.status_code == 201, following.text
                assert provider.sends == 2
            finally:
                provider.shutdown()
                worker.join()


@pytest.mark.parametrize(
    ("protection", "content_type", "wire", "status", "reason"),
    [
        (
            "enforcing",
            "application/json",
            b'{"choices":[{"index":0,"message":{"role":"assistant","content":"partial"},"finish_reason":null}]}',
            400,
            "response_incomplete",
        ),
        (
            "enforcing",
            "text/event-stream",
            b'data: {"choices":[{"index":0,"delta":{"content":"partial"},"finish_reason":null}]}\n\n',
            400,
            "carrier_unsupported",
        ),
        (
            "disabled",
            "text/event-stream",
            b'data: {"choices":[{"index":0,"delta":{"content":"partial"},"finish_reason":"stop"}]}\n\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":',
            502,
            "send_indeterminate",
        ),
    ],
    ids=["refused-json", "refused-sse", "truncated-usage"],
)
def test_incomplete_chat_stream_prevents_epoch_retry(
    tmp_path, short_tmp_path, gateway_binary, protection, content_type, wire, status, reason
):
    epoch_key = "disposable-epoch-key"
    protocol = "openai-chat"
    uds = short_tmp_path / "core.sock"
    path, body = _model_request(protocol)
    body.update(stream=True, stream_options={"include_usage": True})
    headers = {"Authorization": f"Bearer {_KEY}", "X-PowerContext-Conversation-ID": "session"}
    settings = {"PC_GATEWAY_STATE_TOKEN": epoch_key}
    with _Provider(protocol) as provider:
        provider.stream_reply = content_type, wire
        endpoint = f"http://127.0.0.1:{provider.server_port}/provider"
        with (
            _lifecycle_core(tmp_path, uds, endpoint, protocol, epoch_key=epoch_key, protection=protection) as (
                core,
                scope,
            ),
            _gateway(gateway_binary, tmp_path, uds, endpoint, scope, extra_env=settings) as (_, client, _),
        ):
            session, _ = _open_session_epoch(core, scope, protocol, epoch_key)
            worker = Thread(target=provider.serve_forever)
            worker.start()
            try:
                response = client.post(path, headers=headers, json=body)
                assert response.status_code == status, response.text
                assert reason in response.text
                assert "partial" not in response.text
                resolved = core.post(
                    "/_powercontext/private/gateway-epochs/resolve",
                    headers={"X-PowerContext-Gateway-State": epoch_key},
                    json=session,
                ).raise_for_status()
                assert resolved.json()["execution_state"] == "unknown"
                retry = client.post(path, headers=headers, json=body)
                assert retry.status_code == 409, retry.text
                assert retry.json()["code"] == "epoch_conflict"
                assert provider.sends == 1
            finally:
                provider.shutdown()
                worker.join()


def test_epoch_gateway_requires_restart_after_core_restarts(tmp_path, short_tmp_path, gateway_binary):
    epoch_key = "disposable-epoch-key"
    protocol = "openai-chat"
    uds = short_tmp_path / "core.sock"
    path, body = _model_request(protocol)
    headers = {"Authorization": f"Bearer {_KEY}", "X-PowerContext-Conversation-ID": "session"}
    settings = {"PC_GATEWAY_STATE_TOKEN": epoch_key}
    with _Provider(protocol) as provider, ExitStack() as gateway:
        endpoint = f"http://127.0.0.1:{provider.server_port}/provider"
        worker = Thread(target=provider.serve_forever)
        worker.start()
        try:
            with _lifecycle_core(tmp_path, uds, endpoint, protocol, epoch_key=epoch_key) as (_, scope):
                _, client, _ = gateway.enter_context(
                    _gateway(gateway_binary, tmp_path, uds, endpoint, scope, extra_env=settings)
                )
                missing = client.post(path, headers=headers, json=body)
                assert missing.status_code == 409, missing.text
                assert missing.json()["code"] == "epoch_conflict"

            with _lifecycle_core(tmp_path, uds, endpoint, protocol, epoch_key=epoch_key) as (core, current_scope):
                assert current_scope == scope
                _open_session_epoch(core, scope, protocol, epoch_key)
                stale = client.post(path, headers=headers, json=body)
                assert stale.status_code == 503, stale.text
                assert stale.json() == {"decision": "gate_paused", "detail": "gateway_restart_required"}
                assert provider.sends == 0

                gateway.close()
                with _gateway(gateway_binary, tmp_path, uds, endpoint, scope, extra_env=settings) as (_, restarted, _):
                    response = restarted.post(path, headers=headers, json=body)
                    assert response.status_code == 201, response.text
                    assert provider.sends == 1
        finally:
            provider.shutdown()
            worker.join()


@pytest.mark.parametrize("protocol", ["openai-chat", "openai-responses"])
def test_real_core_uds_model_disconnect_delivery_and_fallback(tmp_path, short_tmp_path, gateway_binary, protocol):
    provider = _Provider(protocol)
    success_status = 201 if protocol == "openai-chat" else 200
    thread = Thread(target=provider.serve_forever)
    thread.start()
    endpoint = f"http://127.0.0.1:{provider.server_port}/provider"
    uds = short_tmp_path / "core.sock"
    try:
        with _lifecycle_core(tmp_path, uds, endpoint, protocol) as (_, scope):
            path, body = _model_request(protocol)
            with _gateway(gateway_binary, tmp_path, uds, endpoint, scope) as (
                address,
                client,
                _process,
            ):
                # Responses replay checked JSON as SSE. Public Core's JSON
                # carrier still withholds native Chat SSE; preserve that boundary.
                for stream in [False, True]:
                    response = client.post(
                        path, headers={"Authorization": f"Bearer {_KEY}"}, json=body | {"stream": stream}
                    )
                    if stream and protocol == "openai-chat":
                        assert response.status_code == 400, response.text
                        assert response.json() == {"decision": "withhold", "reason_codes": ["carrier_unsupported"]}
                        assert "已检查" not in response.text
                        assert response.headers["connection"] == "close"
                        continue
                    assert response.status_code == success_status, response.text
                    assert response.headers["connection"] == "close"
                    assert response.headers["content-type"].startswith(
                        "text/event-stream" if stream else "application/json"
                    )
                    assert "已检查" in response.text
                    if stream:
                        assert (
                            "data: [DONE]" in response.text
                            if protocol == "openai-chat"
                            else "event: response.completed" in response.text
                        )
                initial = provider.sends
                assert initial == 2
                assert client.post(path, json=body).status_code == 401
                # Incomplete body disconnect cannot authorize or send a model request.
                _raw_request(address, path, body, incomplete=True).close()
                response = _recovered(client, path, body)
                assert response.status_code == success_status, response.text
                assert provider.sends == initial + 1
                # Receiver confirms complete upstream request before the caller disconnects.
                with provider.lock:
                    provider.hold = True
                connection = _raw_request(address, path, body)
                assert provider.received.wait(5)
                refused = client.post(path, headers={"Authorization": f"Bearer {_KEY}"}, json=body)
                assert refused.status_code == 503 and refused.json()["error"] == "concurrency_limit"
                connection.close()
                with provider.lock:
                    provider.hold = False
                response = _recovered(client, path, body)
                assert response.status_code == success_status, response.text
                assert provider.sends == initial + 3  # cancelled send + recovery, no replay
                provider.release.set()
                assert provider.finished.wait(5)
                # Model connection closure leaves Core pools and authenticated fallback usable.
                assert client.get("/v1/capabilities").status_code == 401
                management = http.client.HTTPConnection(*address, timeout=5)
                try:
                    management.request("GET", "/v1/capabilities", headers=_HEADERS)
                    response = management.getresponse()
                    assert response.status == 200
                    assert response.getheader("Connection") != "close"
                    response.read()
                    assert management.sock is not None
                    local = management.sock.getsockname()
                    # Idle keep-alive does not keep the independent fallback quota occupied.
                    assert client.get("/v1/capabilities", headers=_HEADERS).status_code == 200
                    management.request("GET", "/v1/capabilities", headers=_HEADERS)
                    response = management.getresponse()
                    assert response.status == 200
                    response.read()
                    assert management.sock is not None and management.sock.getsockname() == local
                finally:
                    management.close()
    finally:
        provider.release.set()
        provider.shutdown()
        provider.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def _pending_shutdown_request(address, mode, process, provider, body, path, *, earlier_intake_seconds=2.5):
    if mode == "fallback":
        # Actual Core is stateless MCP: GET SSE is intentionally 405. Hold a
        # supported authenticated POST in body intake instead. A separate Rust
        # process test uses the controlled UDS receiver's indefinitely open SSE.
        connection = socket.create_connection(address, timeout=10)
        connection.sendall(
            f"POST /mcp/ HTTP/1.1\r\nHost: local\r\nAuthorization: Bearer {_TOKEN}\r\n"
            "Accept: application/json, text/event-stream\r\nContent-Type: application/json\r\n"
            "Content-Length: 4096\r\n\r\n{".encode()
        )
        connection.settimeout(0.1)
        with pytest.raises(TimeoutError):
            connection.recv(1)
        connection.settimeout(10)
    else:
        connection = _raw_request(address, path, body, incomplete=mode in {"unsent", "earlier_request"})
        connection.settimeout(10)
        if mode == "earlier_request":
            # Consume part of the configured request budget before the first
            # provider attempt, leaving less than the configured drain window.
            intake = time.monotonic() + earlier_intake_seconds
            while time.monotonic() < intake:
                assert process.poll() is None and provider.sends == 0
                time.sleep(0.05)
            connection.sendall(json.dumps(body, ensure_ascii=False).encode()[1:])
        if mode != "unsent":
            assert provider.received.wait(5), "provider did not receive the model request"
        else:
            assert provider.sends == 0
    return connection


def _signal_and_verify_closed_admission(process, address, bypass, body, path):
    # A TCP connection established before shutdown cannot start new
    # model work after the listener and admission have closed.
    started = time.monotonic()
    process.send_signal(signal.SIGTERM)
    while True:
        try:
            probe = socket.create_connection(address, timeout=0.1)
        except OSError:
            break
        else:
            probe.close()
        assert time.monotonic() - started < 2, "listener remained open"
        time.sleep(0.01)
    if process.poll() is None:
        process.send_signal(signal.SIGINT)
    try:
        payload = json.dumps(body).encode()
        bypass.sendall(
            f"POST {path} HTTP/1.1\r\nHost: local\r\nAuthorization: Bearer {_KEY}\r\n"
            f"Content-Length: {len(payload)}\r\n\r\n".encode()
            + payload
        )
        response_started = bypass.recv(1, socket.MSG_PEEK)
    except (BrokenPipeError, ConnectionResetError):
        return started
    if response_started:
        # An accepted connection can still report the shutdown decision after
        # the listener closes. Require a complete refusal once bytes arrive.
        with http.client.HTTPResponse(bypass) as response:
            response.begin()
            assert response.status == 503, response.status
            assert response.getheader("Connection", "").lower() == "close"
            assert json.loads(response.read()) == {"decision": "gateway_shutdown", "model_send": "no_send"}
    return started


@pytest.mark.parametrize("mode", ["normal", "unsent", "expiry", "fallback", "earlier_request"])
def test_real_core_uds_staged_shutdown(tmp_path, short_tmp_path, gateway_binary, mode):
    drain_budget_s = 4
    exit_budget_s = 6
    # Only earlier_request exercises request-deadline expiry before drain; keep
    # other modes' request budget comfortably beyond drain_budget_s + tolerance
    # so expiry cannot pass by hitting the request deadline.
    request_budget_s = 5 if mode == "earlier_request" else 30
    provider = _Provider("openai-chat")
    provider.hold = True
    provider.hold_timeout = 15
    thread = Thread(target=provider.serve_forever)
    thread.start()
    endpoint = f"http://127.0.0.1:{provider.server_port}/provider"
    environment = _environment(tmp_path)
    environment["POWERCONTEXT_SERVER_MCP_ENABLED"] = "true"
    environment["POWERCONTEXT_SERVER_INFERENCE"] = json.dumps({
        "protection": {
            "mode": "enforcing",
            "targets": {
                "model": {
                    "endpoint": endpoint,
                    "model": "test",
                    "protocol": "openai-chat",
                    "context_window_tokens": 65536,
                    "max_output_tokens": 64,
                    "validated_utf8_token_bound": True,
                }
            },
        }
    })
    body = {"model": "test", "max_tokens": 64, "messages": [{"role": "user", "content": "hello"}]}
    path = "/gateway/v1/chat/completions"
    connection = None
    bypass = None
    try:
        with _running_server(tmp_path, short_tmp_path / "core.sock", environment) as (_, core):
            created = core.post(
                "/v1/scopes",
                json={
                    "title": "Staged shutdown",
                    "summary": "Real process shutdown",
                    "idempotency_key": "shutdown",
                },
            )
            assert created.status_code == 201, created.text
            scope = created.json()["scope_id"]
            granted = core.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": "service", "id": "server-token"},
                    "resource": {"type": "scope", "scope_id": scope},
                    "role": "scope.contributor",
                    "idempotency_key": "shutdown-contributor",
                },
            )
            assert granted.status_code == 201, granted.text
            with _gateway(
                gateway_binary,
                tmp_path,
                short_tmp_path / "core.sock",
                endpoint,
                scope,
                extra_env={
                    "PC_GATEWAY_REQUEST_TIMEOUT_SECONDS": str(request_budget_s),
                    "PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS": str(drain_budget_s),
                    "PC_GATEWAY_SHUTDOWN_EXIT_SECONDS": str(exit_budget_s),
                },
            ) as (
                address,
                client,
                process,
            ):
                # Core authentication remains authoritative through the proxy.
                assert client.get("/v1/capabilities").status_code == 401
                assert client.get("/v1/capabilities", headers=_HEADERS).status_code == 200
                request_started = time.monotonic()
                connection = _pending_shutdown_request(
                    address, mode, process, provider, body, path, earlier_intake_seconds=2.5
                )
                bypass = socket.create_connection(address, timeout=2)
                sends_before_shutdown = provider.sends
                started = _signal_and_verify_closed_admission(process, address, bypass, body, path)
                assert provider.sends == sends_before_shutdown, "shutdown admitted a new model request"
                if mode == "normal":
                    assert process.poll() is None, "handed-off model call must keep draining"
                    provider.release.set()
                    assert isinstance(connection, socket.socket)
                    response = http.client.HTTPResponse(connection)
                    response.begin()
                    assert response.status == 201
                    assert "已检查" in response.read().decode()
                # Actual process exit is the evidence; _gateway's final kill is
                # solely cleanup if an assertion or this bounded wait fails.
                assert process.wait(timeout=max(0.1, (exit_budget_s + 2) - (time.monotonic() - started))) == 0
                finished = time.monotonic()
                elapsed = finished - started
                assert elapsed < exit_budget_s + 2, "configured exit budget plus 2s scheduler/measurement tolerance"
                if mode in {"expiry", "fallback"}:
                    assert (drain_budget_s - 0.1) <= elapsed <= (drain_budget_s + 2.0), elapsed
                elif mode == "earlier_request":
                    # Body completion, Core admission and scheduling before the
                    # signal also consume the original request budget.
                    # Allow 0.1s measurement and 3s scheduling tolerance.
                    request_elapsed = finished - request_started
                    assert (request_budget_s - 0.1) <= request_elapsed <= (request_budget_s + 3.0), request_elapsed
                    assert elapsed < drain_budget_s, "original request deadline must win over drain"
                else:
                    assert elapsed < 3, elapsed
                assert provider.sends == int(mode in {"normal", "expiry", "earlier_request"})
                # Rust shutdown does not own the Python Core/database lifecycle.
                assert core.get("/health/ready").status_code == 200
                print(
                    f"linux HTTP/1 Core-UDS mode={mode} budget={drain_budget_s}/{exit_budget_s}s "
                    f"exit=0 elapsed={elapsed:.3f}s"
                )
    finally:
        if connection is not None:
            connection.close()
        if bypass is not None:
            bypass.close()
        provider.release.set()
        provider.shutdown()
        provider.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def _mount_replay_server(monkeypatch):
    import sys

    from tests.e2e import test_server_uds

    # Only this test Server exposes the development replay endpoints.
    script = """
import os
import sys
from pathlib import Path
import uvicorn
from powercontext.server.factory import create_server_app
from powercontext.server.gateway_sessions import install_gateway_session_dev_routes
from powercontext.server.settings import ServerSettings
from powercontext.server.uds import unix_socket_listener
sys.path.insert(0, sys.argv[1])
from tests.e2e.server_storage import prepare_server_database

os.environ["POWERCONTEXT_SERVER_HTTP_UDS"] = sys.argv[-1]
settings = ServerSettings()
prepare_server_database(settings)
app = create_server_app(settings=settings)
install_gateway_session_dev_routes(app, token=os.environ["POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN"], storage_key=b"k" * 32)
with unix_socket_listener(Path(sys.argv[-1])) as listener:
    uvicorn.Server(uvicorn.Config(app, log_level='error', proxy_headers=False)).run(sockets=[listener])
"""
    monkeypatch.setattr(test_server_uds, "_CLI", [sys.executable, "-c", script, str(_ROOT)])


def _replay_usage(protocol, cached_tokens):
    if protocol == "openai-chat":
        return {
            "prompt_tokens": 1536,
            "prompt_tokens_details": {"cached_tokens": cached_tokens},
            "completion_tokens": 8,
            "total_tokens": 1544,
        }
    return {
        "input_tokens": 1536,
        "input_tokens_details": {"cached_tokens": cached_tokens},
        "output_tokens": 8,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 1544,
    }


@pytest.mark.parametrize(
    ("protocol", "items", "success"), [("openai-chat", "messages", 201), ("openai-responses", "input", 200)]
)
def test_durable_recall_survives_gateway_restart(
    tmp_path, short_tmp_path, gateway_binary, monkeypatch, protocol, items, success
):
    import sqlite3

    _mount_replay_server(monkeypatch)
    uds = short_tmp_path / "core.sock"
    path, body = _model_request(protocol)
    body[items][0]["content"] = "Alpha port"
    if items == "input":
        body["instructions"] = "Use this catalog."
        body[items][0]["content"] = [{"type": "input_text", "text": "Alpha "}, {"type": "input_text", "text": "port"}]
    headers = {"Authorization": f"Bearer {_KEY}", "X-PowerContext-Conversation-ID": "session"}
    settings = {
        "PC_GATEWAY_STATE_TOKEN": "disposable-epoch-key",
        "PC_GATEWAY_DEV_REPLAY_KEY": "disposable-replay-key-for-local-processes",
        "PC_GATEWAY_INJECTION": "on",
        "PC_GATEWAY_STEERING": "off",
    }
    requests = []

    def reply(request):
        requests.append(request)
        return "Done."

    with _Provider(protocol, reply) as provider:
        endpoint = f"http://127.0.0.1:{provider.server_port}/provider"
        epoch_key = settings["PC_GATEWAY_STATE_TOKEN"]
        with _lifecycle_core(tmp_path, uds, endpoint, protocol, epoch_key=epoch_key) as (core, scope):
            core.post(
                "/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": "Alpha port stays at 8123."}
            ).raise_for_status()
            worker = Thread(target=provider.serve_forever)
            worker.start()
            try:
                wait_for_delivery = partial(_wait_for_delivery, core, scope, epoch_key)
                # Identical requests can have different provider usage after a restart.
                for turn, cached_tokens in enumerate((0, 1024)):
                    provider.usage = _replay_usage(protocol, cached_tokens)
                    with _gateway(gateway_binary, tmp_path, uds, endpoint, scope, extra_env=settings) as (_, client, _):
                        if turn == 0:
                            _open_session_epoch(core, scope, protocol, epoch_key)
                        response = client.post(path, headers=headers, json=body)
                        assert response.status_code == success, response.text
                        assert response.json()["usage"] == provider.usage
                        wait_for_delivery()
                        content = requests[turn][items][0]["content"]
                        if items == "input":
                            assert content[:-1] == body[items][0]["content"]
                            assert content[-1]["type"] == "input_text"
                            injected = content[-1]["text"]
                        else:
                            injected = content
                        assert "8123" in injected
                        with closing(sqlite3.connect(tmp_path / "runtime.db")) as database:
                            rows = database.execute(
                                "SELECT message_position, content, core_binding, insertion_position, epoch_handle "
                                "FROM pc_gateway_replay_blocks"
                            ).fetchall()
                        assert len(rows) == 1
                        assert rows[0][0] == 0 and rows[0][2] is None
                        assert rows[0][3] == (2 if items == "input" else 0)
                        saved = _read_first_block(core, scope, epoch_key, rows[0][4])
                        assert saved["core_binding"]
                        recall = base64.b64decode(saved["content"])
                        assert recall not in rows[0][1]
                        assert injected.encode() == recall + (b"" if items == "input" else b"\n\nAlpha port")
                        if turn == 1:
                            if items == "input":
                                body[items].extend([
                                    {"type": "function_call", "call_id": "call_1", "name": "lookup", "arguments": "{}"},
                                    {"type": "function_call_output", "call_id": "call_1", "output": "Done."},
                                ])
                            else:
                                body[items].append({"role": "assistant", "content": "Done."})
                            body[items].append({"role": "user", "content": "Alpha port again"})
                            followup = client.post(path, headers=headers, json=body)
                            assert followup.status_code == success, followup.text
                            wait_for_delivery()
                            assert requests[2][items][0] == requests[0][items][0]
                            assert requests[2][items][1:-1] == body[items][1:-1]
                            latest = requests[2][items][-1]["content"]
                            assert "8123" in (latest[-1]["text"] if items == "input" else latest)
                            if items == "input":
                                _assert_incompatible_history_rejected(client, path, headers, body, provider)
                assert requests[0] == requests[1]
                if items == "input":
                    # A third process must recover both anchors, including the
                    # tool pair between them, before extending the same Epoch.
                    with _gateway(gateway_binary, tmp_path, uds, endpoint, scope, extra_env=settings) as (_, client, _):
                        _exercise_responses_history(client, path, headers, body, requests, wait_for_delivery)
            finally:
                provider.shutdown()
                worker.join()


def _wait_for_delivery(core, scope, epoch_key):
    # HTTP receipt can precede asynchronous completion. Each Gateway restart changes the generation.
    epochs = "/_powercontext/private/gateway-epochs"
    headers = {"X-PowerContext-Gateway-State": epoch_key}
    session = _epoch_session(core, scope, epochs, headers)
    deadline = time.monotonic() + 5
    while True:
        resolved = core.post(f"{epochs}/resolve", headers=headers, json=session).raise_for_status()
        state = resolved.json()["execution_state"]
        if state == "completed":
            return
        assert state == "release_authorized"
        assert time.monotonic() < deadline, "Gateway did not complete delivery"
        time.sleep(0.01)


def _exercise_responses_history(client, path, headers, body, requests, wait_for_delivery):
    history = body["input"]
    # Two anchors are already durable. Fill the documented 16-block limit.
    for turn in range(2, 16):
        previous = requests[-1]["input"]
        history.extend([
            {"type": "function_call", "call_id": f"call_{turn}", "name": "lookup", "arguments": "{}"},
            {"type": "function_call_output", "call_id": f"call_{turn}", "output": "结果 " * 80},
            {"role": "user", "content": f"Alpha port {turn}"},
        ])
        response = client.post(path, headers=headers, json=body)
        assert response.status_code == 200, response.text
        wait_for_delivery()
        current = requests[-1]["input"]
        assert current[:-3] == previous
        assert current[-3:-1] == history[-3:-1]
        assert "8123" in current[-1]["content"][-1]["text"]

    sent = len(requests)
    history.append({"role": "user", "content": "Alpha port overflow"})
    assert client.post(path, headers=headers, json=body).status_code == 409
    assert len(requests) == sent
    # The previous snapshot remains usable after refusing a new anchor.
    history.pop()
    assert client.post(path, headers=headers, json=body).status_code == 200
    wait_for_delivery()
    assert requests[-1] == requests[-2]


def _assert_incompatible_history_rejected(client, path, headers, body, provider):
    sent = provider.sends
    for change in (
        {"instructions": "Edited"},
        {"input": [*body["input"], {"type": "item_reference", "id": "msg_external"}]},
        {"conversation": "conv_external"},
        {"previous_response_id": "resp_external"},
        {"store": True},
    ):
        assert client.post(path, headers=headers, json=body | change).status_code == 409
    assert provider.sends == sent


def _read_first_block(core, scope, epoch_key, handle):
    headers = {"X-PowerContext-Gateway-State": epoch_key}
    generation = core.get("/_powercontext/private/gateway-epochs/process", headers=headers).raise_for_status().json()
    response = core.post(
        "/private/gateway-sessions/v1/blocks/read",
        headers=headers,
        json={
            "scope_id": scope,
            "conversation_id": "powercontext:session",
            "generation": generation["generation"],
            "handle": handle,
        },
    )
    return response.raise_for_status().json()["blocks"][0]


@pytest.mark.parametrize("protocol", ["openai-chat", "openai-responses"])
def test_core_window_refusal_signals_host_without_provider_send(tmp_path, short_tmp_path, gateway_binary, protocol):
    uds = short_tmp_path / "core.sock"
    path, body = _model_request(protocol)
    items = "input" if protocol == "openai-responses" else "messages"
    body[items][0]["content"] = "x" * 65536
    with _Provider(protocol) as provider:
        endpoint = f"http://127.0.0.1:{provider.server_port}/provider"
        worker = Thread(target=provider.serve_forever)
        worker.start()
        try:
            with (
                _lifecycle_core(tmp_path, uds, endpoint, protocol) as (_, scope),
                _gateway(gateway_binary, tmp_path, uds, endpoint, scope) as (_, client, _),
            ):
                response = client.post(path, headers={"Authorization": f"Bearer {_KEY}"}, json=body)
                assert response.status_code == 400, response.text
                assert response.headers["x-pc-window-refusal"] == "no-send"
                result = response.json()
                assert result["decision"] == "withhold"
                assert result["reason_codes"] == ["context_window_exceeded"]
                assert result["error"]["code"] == "context_length_exceeded"
                assert "usage" not in result
                assert provider.sends == 0
        finally:
            provider.shutdown()
            worker.join()


@pytest.mark.parametrize("protocol", ["openai-chat", "openai-responses"])
def test_harness_compacts_after_core_window_refusal(tmp_path, short_tmp_path, gateway_binary, monkeypatch, protocol):
    from powercontext.client.gateway_compaction import CompactionHarness, HarnessCheckpoint

    _mount_replay_server(monkeypatch)
    uds = short_tmp_path / "core.sock"
    path, body = _model_request(protocol)
    items = "input" if protocol == "openai-responses" else "messages"
    body[items][0]["content"] = "Alpha port"
    token = secrets.token_hex(32)
    settings = {
        "PC_GATEWAY_STATE_TOKEN": token,
        "PC_GATEWAY_DEV_REPLAY_KEY": "disposable-replay-key-for-local-processes",
        "PC_GATEWAY_INJECTION": "on",
        "PC_GATEWAY_STEERING": "off",
    }
    headers = {"Authorization": f"Bearer {_KEY}", "X-PowerContext-Conversation-ID": "session"}
    sent = []

    def reply(request):
        sent.append(request[items])
        return "Done."

    with _Provider(protocol, reply) as provider:
        worker = Thread(target=provider.serve_forever)
        worker.start()
        endpoint = f"http://127.0.0.1:{provider.server_port}/provider"
        try:
            with (
                _lifecycle_core(tmp_path, uds, endpoint, protocol, epoch_key=token) as (core, scope),
                _gateway(gateway_binary, tmp_path, uds, endpoint, scope, extra_env=settings) as (_, gateway, _),
            ):
                _, first = _open_session_epoch(core, scope, protocol, token)
                core.post(
                    "/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": "Alpha port stays at 8123."}
                ).raise_for_status()
                gateway.post(path, headers=headers, json=body).raise_for_status()
                history = [*body[items], {"role": "assistant", "content": "Keep constraints. " + "x" * 65536}]
                checkpoint_key = secrets.token_bytes(32)
                checkpoint = HarnessCheckpoint(tmp_path / "host.enc", checkpoint_key)
                harness = CompactionHarness(
                    core,
                    state_token=token,
                    scope=scope,
                    conversation="session",
                    handle=first,
                    history=history,
                    checkpoint=checkpoint,
                )
                body[items] = [{"role": "user", "content": "Alpha port again"}]

                def race(_history, _blocks):
                    changed = {**body, items: history + body[items]}
                    refused = gateway.post(path, headers=headers, json=changed)
                    assert refused.headers["x-pc-window-refusal"] == "no-send"
                    return "stale summary"

                stale = CompactionHarness(
                    core,
                    state_token=token,
                    scope=scope,
                    conversation="session",
                    handle=first,
                    history=history,
                    summarize=race,
                )
                with pytest.raises(httpx.HTTPStatusError) as conflict:
                    stale.compact()
                assert conflict.value.response.status_code == 409
                assert stale.history == history
                assert len(sent) == 1

                response = harness.send(gateway, path, body, headers=headers)
                assert response.is_success, response.text
                assert harness.handle != first
                assert len(sent) == 2
                assert harness.history[1] == body[items][0]
                assert "Done." in json.dumps(harness.history[2])
                assert sent[-1][0] == harness.history[0]
                assert "8123" in sent[-1][0]["content"]
                assert "Keep constraints" in sent[-1][0]["content"]
                assert "Alpha port again" in json.dumps(sent[-1][-1])
                assert _read_first_block(core, scope, token, harness.handle)["message_position"] == 1
                body[items] = [{"role": "user", "content": "What next?"}]
                harness.send(gateway, path, body, headers=headers).raise_for_status()
                assert len(sent) == 3
                assert len(harness.history) == 5
                assert "x" * 300 not in json.dumps(sent[-1])
                if protocol == "openai-responses":
                    _crash_after_adoption(uds, scope, token, checkpoint.path, checkpoint_key)
                    restored = CompactionHarness.recover(
                        core, state_token=token, scope=scope, conversation="session", checkpoint=checkpoint
                    )
                    assert restored.handle != harness.handle
                    assert len(restored.history) == 1
                    assert "8123" in restored.history[0]["content"]
                    assert b"8123" not in checkpoint.path.read_bytes()
                else:
                    _check_lost_compaction_ack(core, harness, monkeypatch)
                assert len(sent) == 3
        finally:
            provider.shutdown()
            worker.join()


def _check_lost_compaction_ack(core, harness, monkeypatch):
    post = core.post
    adopted = []
    before = harness.handle

    def lose_ack(path, **kwargs):
        response = post(path, **kwargs)
        if path.endswith("/adopt"):
            response.raise_for_status()
            adopted.append((path, kwargs, response.json()["handle"]))
            raise httpx.ReadTimeout("lost")
        return response

    with monkeypatch.context() as patch:
        patch.setattr(core, "post", lose_ack)
        with pytest.raises(httpx.ReadTimeout):
            harness.compact()
    with pytest.raises(RuntimeError, match="confirmation pending"):
        _ = harness.history
    path, kwargs, successor = adopted[0]
    altered = {**kwargs["json"], "history_digest": "0" * 64}
    assert post(path, headers=kwargs["headers"], json=altered).status_code == 409
    harness.confirm()
    assert before != harness.handle == successor
    assert len(harness.history) == 1


def _crash_after_adoption(uds, scope, token, path, key):
    import sys

    script = """
import json, os, sys
from pathlib import Path
import httpx
from powercontext.client.gateway_compaction import CompactionHarness, HarnessCheckpoint

uds, headers, scope, token, path, key = json.load(sys.stdin)

def crash(response):
    if response.request.url.path.endswith("/adopt") and response.is_success:
        os._exit(73)

with httpx.Client(transport=httpx.HTTPTransport(uds=uds), base_url="http://localhost",
                  headers=headers, event_hooks={"response": [crash]}) as core:
    host = CompactionHarness.recover(core, state_token=token, scope=scope, conversation="session",
                                     checkpoint=HarnessCheckpoint(Path(path), bytes.fromhex(key)))
    host.compact()
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        input=json.dumps([str(uds), _HEADERS, scope, token, str(path), key.hex()]),
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 73
