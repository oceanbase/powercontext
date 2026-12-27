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

"""Gateway authentication through the real executable and listening sockets."""

from __future__ import annotations

import errno
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from base64 import b64encode
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from tests.e2e.gateway_recall.evaluate import observe_core
from tests.e2e.gateway_tck import core_and_recordings
from tests.e2e.test_rfc2086_transport_acceptance import completion, upstream
from tests.e2e.test_server_uds import _TOKEN, _check_mcp, _environment, _running_server

_ROOT = Path(__file__).resolve().parents[2]
_KEY = "synthetic-gateway-key+/=="
_PROVIDER_KEY = "synthetic-provider-key"
pytestmark = pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="Gateway Core link requires UDS")


@pytest.fixture(scope="session")
def gateway_binary() -> Path:
    cargo = shutil.which("cargo")
    if cargo is None:
        pytest.skip("Gateway process acceptance requires the Rust toolchain")
    build = subprocess.run(
        [
            cargo,
            "build",
            "--locked",
            "--manifest-path",
            str(_ROOT / "gateway/Cargo.toml"),
            "-p",
            "pc-gateway-app",
            "--bin",
            "pc-gateway",
            "--message-format=json-render-diagnostics",
        ],
        check=True,
        timeout=300,
        stdout=subprocess.PIPE,
        text=True,
    )
    for line in build.stdout.splitlines():
        message = json.loads(line)
        if (
            message["reason"] == "compiler-artifact"
            and message["target"]["name"] == "pc-gateway"
            and (executable := message["executable"])
        ):
            return Path(executable)
    pytest.fail("Cargo did not report a pc-gateway executable")


def gateway_environment() -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PC_GATEWAY_") and key.upper() not in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}
    }
    environment.update({
        "PC_GATEWAY_CORE_BASE": "http://127.0.0.1:1",
        "PC_GATEWAY_CORE_TOKEN": _TOKEN,
        "RUST_LOG": "info",
    })
    return environment


def rejected_gateway(gateway_binary: Path, environment: dict[str, str], setting: str = "PC_GATEWAY_API_KEY") -> bytes:
    with subprocess.Popen(
        [gateway_binary], env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    ) as process:
        try:
            output, _ = process.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            output, _ = process.communicate(timeout=5)
            pytest.fail(f"Gateway accepted invalid authentication configuration: {output.decode()}")
        assert process.returncode == 2, output.decode()
        assert setting.encode() in output
        return output


@pytest.mark.parametrize("listen", ["0.0.0.0:0", "[::]:0", "192.0.2.1:0", "[::ffff:127.0.0.1]:0"])
@pytest.mark.parametrize("key", [None, ""])
def test_external_listener_requires_key_before_startup(gateway_binary: Path, listen: str, key: str | None) -> None:
    environment = gateway_environment() | {"PC_GATEWAY_LISTEN": listen}
    if key is not None:
        environment["PC_GATEWAY_API_KEY"] = key
    rejected_gateway(gateway_binary, environment)


@pytest.mark.parametrize("listen", ["127.0.0.1:0", "[::]:0"])
@pytest.mark.parametrize("key", ["   ", " padded", "padded ", "in valid", "中文", "=bad", "bad=tail"])
def test_invalid_key_configuration_is_rejected_without_disclosure(gateway_binary: Path, listen: str, key: str) -> None:
    environment = gateway_environment() | {"PC_GATEWAY_LISTEN": listen, "PC_GATEWAY_API_KEY": key}
    output = rejected_gateway(gateway_binary, environment)
    assert key.encode() not in output


def test_non_unicode_key_configuration_is_rejected(gateway_binary: Path) -> None:
    environment = gateway_environment() | {"PC_GATEWAY_API_KEY": os.fsdecode(b"synthetic-invalid-\xff")}
    assert b"synthetic-invalid-" not in rejected_gateway(gateway_binary, environment)


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("PC_GATEWAY_CORE_TOKEN", "synthetic invalid core token"),
        ("PC_GATEWAY_CORE_TOKEN", _KEY),
        ("PC_GATEWAY_CORE_UDS", ""),
        ("PC_GATEWAY_CORE_UDS", os.fsdecode(b"synthetic-invalid-\xff")),
        ("PC_GATEWAY_CORE_UDS", "/" + "synthetic-uds-path" * 10),
        ("PC_GATEWAY_CORE_BASE", "http://synthetic-unsafe-core.example/v1"),
        ("PC_GATEWAY_DEFAULT_SCOPE", "   "),
        ("PC_GATEWAY_MAX_ATTEMPTS", "0"),
        ("PC_GATEWAY_STEERING", "synthetic-unknown-switch"),
        ("PC_GATEWAY_PREFIX_EXTRACTION", "synthetic-unknown-switch"),
        ("PC_GATEWAY_UPSTREAM_API_KEY", "synthetic-invalid\nkey"),
    ],
)
def test_invalid_deployment_configuration_cannot_listen_or_fall_back(gateway_binary, setting, value):
    environment = gateway_environment() | {"PC_GATEWAY_API_KEY": _KEY, setting: value}
    output = rejected_gateway(gateway_binary, environment, setting)
    if value.startswith(("synthetic", "/synthetic", "http://synthetic")):
        assert os.fsencode(value) not in output
    assert _KEY.encode() not in output


@contextmanager
def running_gateway(
    binary: Path, environment: dict[str, str], directory: Path, *, host: str = "127.0.0.1"
) -> Iterator[httpx.Client]:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family) as reserved:
        try:
            reserved.bind((host, 0))
        except OSError as error:
            if error.errno == errno.EADDRNOTAVAIL and host == "127.23.45.67":
                pytest.skip("host does not bind arbitrary IPv4 loopback aliases")
            if family == socket.AF_INET6:
                pytest.skip("IPv6 loopback is unavailable on this host")
            raise
        port = reserved.getsockname()[1]
    listen = f"[{host}]:{port}" if family == socket.AF_INET6 else f"{host}:{port}"
    address = f"127.0.0.1:{port}" if host == "0.0.0.0" else listen  # noqa: S104 - test the external-listener policy
    environment = environment | {"PC_GATEWAY_LISTEN": listen}
    with (directory / "gateway.log").open("w+") as output:
        process = subprocess.Popen([binary], env=environment, stdin=subprocess.DEVNULL, stdout=output, stderr=output)
        try:
            with httpx.Client(base_url=f"http://{address}", trust_env=False, timeout=5) as client:
                deadline = time.monotonic() + 20
                while True:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        pytest.fail("Gateway did not become ready")
                    try:
                        if client.get("/healthz").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.05)
                yield client
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


@pytest.mark.parametrize("host", ["127.0.0.1", "127.23.45.67", "::1"])
def test_loopback_listener_requires_key_before_startup(gateway_binary: Path, host: str) -> None:
    listen = f"[{host}]:0" if ":" in host else f"{host}:0"
    rejected_gateway(gateway_binary, gateway_environment() | {"PC_GATEWAY_LISTEN": listen})


@pytest.mark.parametrize("route", ["chat/completions", "responses"])
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
def test_model_ingress_authentication_with_real_core_and_provider(
    gateway_binary: Path, tmp_path: Path, short_tmp_path: Path, route: str, mode: str
) -> None:
    response_body = (
        completion("gateway accepted")
        if route == "chat/completions"
        else json.dumps({
            "id": "resp-auth",
            "object": "response",
            "model": "rfc2086-controlled-model",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "gateway accepted", "annotations": []}],
                }
            ],
            "usage": {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15},
        }).encode()
    )
    with upstream(response_body) as provider:
        endpoint = f"http://127.0.0.1:{provider.server_address[1]}/v1/{route}"
        environment = _environment(tmp_path)
        environment["POWERCONTEXT_SERVER_MCP_ENABLED"] = "true"
        environment["POWERCONTEXT_SERVER_INFERENCE"] = json.dumps({
            "protection": {
                "mode": mode,
                "policy_version": "gateway-auth.v1",
                "targets": {
                    "auth-test": {
                        "endpoint": endpoint,
                        "model": "rfc2086-controlled-model",
                        "protocol": "openai-chat" if route == "chat/completions" else "openai-responses",
                        "context_window_tokens": 65536,
                        "max_output_tokens": 64,
                        "validated_utf8_token_bound": True,
                    }
                },
            }
        })
        socket_path = short_tmp_path / "core.sock"
        with _running_server(tmp_path, socket_path, environment) as (_, core):
            scopes = {}
            for label in ("default", "second", "denied"):
                created = core.post(
                    "/v1/scopes",
                    json={
                        "title": f"Gateway auth {label}",
                        "summary": "Authentication acceptance",
                        "idempotency_key": f"gateway-auth-{label}",
                    },
                )
                assert created.status_code == 201, created.text
                scopes[label] = created.json()["scope_id"]
                if label != "denied":
                    for role in ("scope.contributor", "gateway.user"):
                        granted = core.post(
                            "/v1/access/bindings/create",
                            json={
                                "subject": {"type": "service", "id": "server-token"},
                                "resource": {"type": "scope", "scope_id": scopes[label]},
                                "role": role,
                                "idempotency_key": f"gateway-auth-{label}-{role}",
                            },
                        )
                        assert granted.status_code == 201, granted.text
                    remembered = core.post(
                        "/v1/memory/remember",
                        json={
                            "scope_id": scopes[label],
                            "kind": "fact",
                            "text": f"The gateway fixture's answer in this Scope is marker-{label}-scope.",
                        },
                    )
                    assert remembered.status_code == 200, remembered.text
            gateway_env = gateway_environment() | {
                "PC_GATEWAY_CORE_UDS": str(socket_path),
                "PC_GATEWAY_CORE_BASE": "not a TCP URL",
                "PC_GATEWAY_CORE_TOKEN": _TOKEN,
                "PC_GATEWAY_API_KEY": _KEY,
                "PC_GATEWAY_UPSTREAM_API_KEY": _PROVIDER_KEY,
                "PC_GATEWAY_DEFAULT_SCOPE": scopes["default"],
                "PC_GATEWAY_UPSTREAM_PROFILE": "auth-test",
                "PC_GATEWAY_UPSTREAM_URL_CHAT": endpoint,
                "PC_GATEWAY_UPSTREAM_URL_RESPONSES": endpoint,
                "PC_GATEWAY_INJECTION": "on",
                "PC_GATEWAY_SEDIMENT": "on",
            }
            payload: dict[str, object] = {"model": "rfc2086-controlled-model", "stream": False}
            payload["expected_gateway_identity"] = {
                "server_id": "client-declared-server",
                "principal": {"type": "service", "id": "client-declared-principal"},
            }
            prompt = "What is the gateway fixture's answer?"
            payload |= (
                {"messages": [{"role": "user", "content": prompt}], "max_tokens": 64}
                if route == "chat/completions"
                else {
                    "input": [{"role": "user", "content": prompt}],
                    "store": False,
                    "max_output_tokens": 64,
                }
            )
            with running_gateway(gateway_binary, gateway_env, tmp_path, host="0.0.0.0") as client:  # noqa: S104
                path = f"/gateway/v1/{route}"
                for headers in [
                    [],
                    [("Authorization", "")],
                    [("Authorization", "Bearer wrong")],
                    [("Authorization", f"Bearer {_KEY.rstrip('=')}extra")],
                    [("Authorization", f"Bearer {_KEY.swapcase()}")],
                    [("Authorization", "Bearer")],
                    [("Authorization", "Basic abc")],
                    [("Authorization", "Bearer invalid token")],
                    [("Authorization", f"Bearer\t{_KEY}")],
                    [("Authorization", f"Bearer {_KEY}"), ("Authorization", f"Bearer {_KEY}")],
                    [("Authorization", f"Bearer {_KEY}"), ("Authorization", "Bearer wrong")],
                ]:
                    response = client.post(path, headers=headers, json=payload)
                    assert response.status_code == 401, response.text
                    assert response.json() == {"error": "invalid_gateway_key"}
                    assert response.headers["www-authenticate"] == "Bearer"
                    assert provider.received == []
                with socket.create_connection(("127.0.0.1", client.base_url.port), timeout=5) as connection:
                    connection.sendall(
                        (
                            f"POST {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: 512\r\n"
                            "Authorization: Bearer wrong\r\n\r\n"
                        ).encode()
                    )
                    with http.client.HTTPResponse(connection) as rejected:
                        rejected.begin()
                        assert rejected.status == 401
                        assert json.loads(rejected.read()) == {"error": "invalid_gateway_key"}
                    assert provider.received == []
                conversation = {"X-PowerContext-Conversation-ID": "shared-conversation"}
                for scheme, scope in zip(["Bearer ", "bearer ", "BEARER   "], (None, "default", "second"), strict=True):
                    headers = conversation | {"Authorization": scheme + _KEY}
                    if scope:
                        headers["X-PowerContext-Scope-ID"] = scopes[scope]
                    response = client.post(path, headers=headers, json=payload)
                    assert response.status_code == 200, response.text
                    assert "gateway accepted" in response.text
                assert len(provider.received) == 3
                assert all(b"marker-default-scope" in body for body in provider.received[:2])
                assert b"marker-second-scope" in provider.received[2]
                assert b"marker-default-scope" not in provider.received[2]
                assert all(b"expected_gateway_identity" not in body for body in provider.received)
                assert provider.authorizations == [f"Bearer {_PROVIDER_KEY}"] * 3
                _assert_scope_boundary(client, core, provider, scopes, path, payload)
                assert client.get("/v1/capabilities").status_code == 401
                assert client.get("/v1/capabilities", headers={"Authorization": f"Bearer {_KEY}"}).status_code == 401
                assert client.get("/v1/capabilities", headers={"Authorization": f"Bearer {_TOKEN}"}).status_code == 200
                client.headers["Authorization"] = f"Bearer {_TOKEN}"
                _check_mcp(client)


def test_legacy_core_contract_pauses_model_routes_until_gateway_restart(gateway_binary, tmp_path):
    contracts = {}
    with (
        core_and_recordings(feature_contracts=contracts) as core_base,
        upstream(b'{"fixture":"unexpected provider request"}') as provider,
    ):
        environment = gateway_environment() | {
            "PC_GATEWAY_CORE_BASE": core_base,
            "PC_GATEWAY_API_KEY": _KEY,
            "PC_GATEWAY_UPSTREAM_URL_RESPONSES": f"http://127.0.0.1:{provider.server_port}/v1/responses",
        }
        path = "/gateway/v1/responses"
        headers = {"Authorization": f"Bearer {_KEY}"}
        request = {"model": "gpt-4o-mini", "input": "hello"}
        with running_gateway(gateway_binary, environment, tmp_path) as gateway:
            readiness = gateway.get("/readyz")
            assert readiness.status_code == 503
            assert readiness.json() == {
                "status": "not_ready",
                "reason": "core_contract_incompatible",
                "restart_required": True,
                "default_scope": {"status": "not_checked"},
            }
            paused = gateway.post(path, headers=headers, json=request)
            assert paused.status_code == 503
            assert paused.json()["error"] == "input_capacity_unconfirmed"
            contracts["gateway.bound-execution"] = {
                "version": {"major": 1, "minor": 0},
                "operations": ["prepare_context", "check_context"],
            }
            assert gateway.get("/readyz").json() == readiness.json()
            assert gateway.post(path, headers=headers, json=request).status_code == 503
            assert provider.received == []
        environment["PC_GATEWAY_UPSTREAM_URL_RESPONSES"] = f"{core_base}/v1/responses"
        with running_gateway(gateway_binary, environment, tmp_path) as gateway:
            assert gateway.get("/readyz").status_code == 200
            resumed = gateway.post(path, headers=headers, json=request)
            assert resumed.status_code == 200, resumed.text


def test_compatible_gateway_with_both_model_routes_disabled_is_not_ready(gateway_binary, tmp_path):
    with core_and_recordings() as core_base:
        environment = gateway_environment() | {
            "PC_GATEWAY_CORE_BASE": core_base,
            "PC_GATEWAY_API_KEY": _KEY,
            "PC_GATEWAY_UPSTREAM_URL_CHAT": "",
            "PC_GATEWAY_UPSTREAM_URL_RESPONSES": "",
        }
        with running_gateway(gateway_binary, environment, tmp_path) as gateway:
            assert gateway.get("/healthz").json()["model_ready"] is False
            readiness = gateway.get("/readyz")
            assert readiness.status_code == 503
            assert readiness.json()["reason"] == "model_disabled"
            assert readiness.json()["restart_required"] is True


@pytest.mark.parametrize("provider_settings", [{}, {"PC_GATEWAY_UPSTREAM_API_KEY": "unused\nkey"}])
@pytest.mark.parametrize("target_binding", ["compatible", "required"])
def test_disabled_model_listener_is_live_but_not_ready(gateway_binary, tmp_path, provider_settings, target_binding):
    environment = gateway_environment() | {
        "PC_GATEWAY_API_KEY": _KEY,
        "PC_GATEWAY_MAX_BODY_BYTES": "0",
        "PC_GATEWAY_TARGET_BINDING": target_binding,
    }
    with running_gateway(gateway_binary, environment | provider_settings, tmp_path) as gateway:
        assert gateway.get("/healthz").status_code == 200
        readiness = gateway.get("/readyz")
        assert readiness.status_code == 503
        assert readiness.json() == {
            "status": "not_ready",
            "reason": "model_disabled",
            "restart_required": True,
            "default_scope": {"status": "not_checked"},
        }


@pytest.mark.parametrize("path", ["/v1/server-info", "/v1/capabilities"])
@pytest.mark.parametrize("matching", [False, True])
def test_recall_evaluator_preserves_discovery_identity(tmp_path, short_tmp_path, path, matching):
    with _running_server(tmp_path, short_tmp_path / "core.sock", _environment(tmp_path)) as (_, core):
        identity = {
            "server_id": core.get("/v1/server-info").json()["server_id"] if matching else "another-deployment",
            "principal": {"type": "service", "id": "server-token"},
        }
        headers = {"X-PowerContext-Expected-Gateway-Identity": b64encode(json.dumps(identity).encode()).decode()}
        with observe_core("http://localhost", core) as (proxy, _, _):
            response = httpx.get(proxy + path, headers=headers, trust_env=False)
        assert response.status_code == (200 if matching else 403), response.text
        assert response.headers["X-PowerContext-Gateway-Identity-Bound"] == ("true" if matching else "mismatch")
        assert response.headers["Cache-Control"] == "no-store"


def test_recall_evaluator_supports_bound_gateway_calls(gateway_binary, tmp_path, short_tmp_path):
    environment = _environment(tmp_path) | {
        "POWERCONTEXT_SERVER_INFERENCE": json.dumps({
            "protection": {
                "mode": "disabled",
                "targets": {
                    "test": {
                        "endpoint": "http://127.0.0.1:1/v1/chat/completions",
                        "model": "test",
                        "protocol": "openai-chat",
                    }
                },
            }
        })
    }
    with (
        upstream(completion("approved evaluator")) as provider,
        _running_server(tmp_path, short_tmp_path / "core.sock", environment) as (_, core),
    ):
        created = core.post(
            "/v1/scopes",
            json={"title": "Recall evaluator", "summary": "Synthetic acceptance", "idempotency_key": "evaluator"},
        )
        assert created.status_code == 201, created.text
        scope_id = created.json()["scope_id"]
        granted = core.post(
            "/v1/access/bindings/create",
            json={
                "subject": {"type": "service", "id": "server-token"},
                "resource": {"type": "scope", "scope_id": scope_id},
                "role": "gateway.user",
                "idempotency_key": "evaluator-gateway-user",
            },
        )
        assert granted.status_code == 201, granted.text
        with observe_core("http://localhost", core) as (proxy, checks, _):
            environment = gateway_environment() | {
                "PC_GATEWAY_CORE_BASE": proxy,
                "PC_GATEWAY_API_KEY": _KEY,
                "PC_GATEWAY_DEFAULT_SCOPE": scope_id,
                "PC_GATEWAY_UPSTREAM_PROFILE": "test",
                "PC_GATEWAY_UPSTREAM_URL_CHAT": f"http://127.0.0.1:{provider.server_address[1]}/v1/chat/completions",
            }
            with running_gateway(gateway_binary, environment, tmp_path) as gateway:
                assert gateway.get("/readyz").status_code == 200
                response = gateway.post(
                    "/gateway/v1/chat/completions",
                    headers={"Authorization": f"Bearer {_KEY}"},
                    json={"model": "test", "messages": [{"role": "user", "content": "synthetic evaluator"}]},
                )
                assert response.status_code == 200, response.text
            assert [check[0] for check in checks] == ["before_send", "before_release"]
            assert len(provider.received) == 1


@pytest.mark.parametrize("target_binding", ["compatible", "required"])
def test_disabled_model_routes_preserve_core_forwarding(gateway_binary, tmp_path, short_tmp_path, target_binding):
    socket_path = short_tmp_path / "core.sock"
    core_environment = _environment(tmp_path) | {
        "POWERCONTEXT_SERVER_INFERENCE": json.dumps({
            "protection": {
                "mode": "disabled",
                "targets": {
                    "test": {
                        "endpoint": "http://127.0.0.1:1/v1/chat/completions",
                        "model": "test",
                        "protocol": "openai-chat",
                    }
                },
            }
        })
    }
    with _running_server(tmp_path, socket_path, core_environment) as (_, core):
        capabilities = core.get("/v1/capabilities").json()
        assert "powercontext.context-target.v1" in capabilities["context_protection"]["check_versions"]
        environment = gateway_environment() | {
            "PC_GATEWAY_CORE_UDS": str(socket_path),
            "PC_GATEWAY_MAX_BODY_BYTES": "0",
            "PC_GATEWAY_TARGET_BINDING": target_binding,
            "PC_GATEWAY_SUBSCRIPTION": "claude",
            "PC_GATEWAY_UPSTREAM_URL_CHAT": "claude-cli://unused",
        }
        environment.pop("PC_GATEWAY_CORE_TOKEN", None)
        with running_gateway(gateway_binary, environment, tmp_path) as gateway:
            assert gateway.get("/healthz").status_code == 200
            readiness = gateway.get("/readyz")
            assert readiness.status_code == 503
            assert readiness.json()["reason"] == "model_disabled"
            for route in ("chat/completions", "responses"):
                response = gateway.post(f"/gateway/v1/{route}", headers={"Authorization": f"Bearer {_KEY}"}, json={})
                assert response.status_code == 503
                assert response.json()["error"] == "input_capacity_disabled"
            assert gateway.get("/health/ready").status_code == 200
            assert gateway.get("/v1/capabilities").status_code == 401
            forwarded = gateway.get("/v1/capabilities", headers={"Authorization": f"Bearer {_TOKEN}"})
            assert forwarded.status_code == 200
            assert forwarded.json() == capabilities


@pytest.mark.parametrize("default_case", ["missing_scope", "missing_invoke", "missing_static_presets"])
def test_default_scope_authorization_does_not_gate_startup_or_other_scopes(
    gateway_binary, tmp_path, short_tmp_path, default_case
):
    def create_scope(core, label):
        created = core.post(
            "/v1/scopes",
            json={"title": label, "summary": "Readiness acceptance", "idempotency_key": f"readiness-{label}"},
        )
        assert created.status_code == 201, created.text
        return created.json()["scope_id"]

    with upstream(completion("approved scope")) as provider:
        endpoint = f"http://127.0.0.1:{provider.server_address[1]}/v1/chat/completions"
        environment = _environment(tmp_path) | {
            "POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID": "gateway-readiness",
            "POWERCONTEXT_SERVER_INFERENCE": json.dumps({
                "protection": {
                    "mode": "disabled",
                    "targets": {"test": {"endpoint": endpoint, "model": "test", "protocol": "openai-chat"}},
                }
            }),
        }
        socket_path = short_tmp_path / "core.sock"
        default = "synthetic-absent-scope"
        if default_case == "missing_static_presets":
            setup = environment | {"POWERCONTEXT_SERVER_ACCESS_MODE": "disabled"}
            del setup["POWERCONTEXT_SERVER_AUTH_TOKEN"]
            with _running_server(tmp_path, socket_path, setup) as (_, core):
                default = create_scope(core, "unbound")

        with _running_server(tmp_path, socket_path, environment) as (_, core):
            allowed_scope = create_scope(core, "allowed")
            if default_case == "missing_invoke":
                default = create_scope(core, "default")
            grant = core.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": "service", "id": "server-token"},
                    "resource": {"type": "scope", "scope_id": allowed_scope},
                    "role": "gateway.user",
                    "idempotency_key": "readiness-allowed-scope",
                },
            )
            assert grant.status_code == 201, grant.text
            gateway_env = gateway_environment() | {
                "PC_GATEWAY_CORE_UDS": str(socket_path),
                "PC_GATEWAY_API_KEY": _KEY,
                "PC_GATEWAY_UPSTREAM_API_KEY": _PROVIDER_KEY,
                "PC_GATEWAY_UPSTREAM_PROFILE": "test",
                "PC_GATEWAY_UPSTREAM_URL_CHAT": endpoint,
                "PC_GATEWAY_DEFAULT_SCOPE": default,
            }
            server_resource = {"type": "server", "deployment_id": "gateway-readiness"}

            def bindings():
                response = core.post("/v1/access/bindings/list", json={"management_resource": server_resource})
                assert response.status_code == 200, response.text
                return response.json()

            def probe_audit():
                response = core.post("/v1/access/audit/list", json={"resource": server_resource, "limit": 500})
                assert response.status_code == 200, response.text
                return [event for event in response.json()["items"] if event["operation"] != "list_access_audit"]

            original_bindings, original_audit = bindings(), probe_audit()
            with running_gateway(gateway_binary, gateway_env, tmp_path) as gateway:
                health = gateway.get("/healthz").json()
                assert health["status"] == "ok"
                assert health["service"] == "pc-gateway"
                audit_after_start = probe_audit()
                assert audit_after_start != original_audit
                expected = {
                    "status": "ready",
                    "restart_required": False,
                    "default_scope": {"status": "not_checked"},
                }
                for _ in range(5):
                    readiness = gateway.get("/readyz")
                    assert readiness.status_code == 200
                    assert readiness.json() == expected
                assert probe_audit() == audit_after_start
                assert bindings() == original_bindings
                assert provider.received == []
                for path in ("/health/live", "/health/ready"):
                    direct, forwarded = core.get(path), gateway.get(path)
                    assert forwarded.status_code == direct.status_code
                    assert forwarded.headers["content-type"] == direct.headers["content-type"]
                    assert forwarded.json() == direct.json()

                path = "/gateway/v1/chat/completions"
                headers = {"Authorization": f"Bearer {_KEY}"}
                payload = {"model": "test", "messages": [{"role": "user", "content": "hello"}], "max_tokens": 32}
                refused = gateway.post(path, headers=headers, json=payload)
                assert refused.status_code == 503, refused.text
                assert provider.received == []
                allowed = gateway.post(path, headers=headers | {"X-PowerContext-Scope-ID": allowed_scope}, json=payload)
                assert allowed.status_code == 200, allowed.text
                assert "approved scope" in allowed.text
                assert len(provider.received) == 1


def _assert_scope_boundary(client, core, provider, scopes, path, payload):
    headers = {
        "Authorization": f"Bearer {_KEY}",
        "X-PowerContext-Conversation-ID": "shared-conversation",
        "X-PowerContext-Principal": "service:client-asserted",
    }
    for rejected in ([("X-PowerContext-Scope-ID", "a,b")], [("X-PowerContext-Scope-ID", scopes["second"])] * 2):
        response = client.post(path, headers=[*headers.items(), *rejected], json=payload)
        assert response.status_code == 400
        assert response.json() == {"error": "invalid_scope_id"}
    denied = client.post(path, headers=headers | {"X-PowerContext-Scope-ID": scopes["denied"]}, json=payload)
    assert denied.status_code == 503, denied.text
    assert len(provider.received) == 3
    sources = {}
    for label, scope_id in scopes.items():
        listed = core.get(f"/v1/scopes/{scope_id}/sources")
        assert listed.status_code == 200, listed.text
        sources[label] = [source for source in listed.json()["items"] if source["source_id"].startswith("gw-turn-")]
    assert len(sources["default"]) == len(sources["second"]) == 1
    assert sources["denied"] == []
    if path.endswith("/chat/completions"):
        handle = sources["second"][0]["metadata"]["prefix_handle"]
        extraction = {"handle": handle, "instruction": "Extract memory.", "max_output_tokens": 64}
        url = "/gateway/v1/extract"
        unauthorized = client.post(url, headers={"Authorization": "Bearer wrong"}, json=extraction)
        assert unauthorized.status_code == 401, unauthorized.text
        wrong_scope = client.post(url, headers=headers, json=extraction)
        assert wrong_scope.status_code == 404
        assert wrong_scope.json() == {"error": "prefix_unavailable"}
        assert len(provider.received) == 3
        matched = client.post(url, headers=headers | {"X-PowerContext-Scope-ID": scopes["second"]}, json=extraction)
        assert matched.status_code == 200, matched.text
        assert len(provider.received) == 4
