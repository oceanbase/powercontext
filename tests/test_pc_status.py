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

"""Read-only ``pc status`` against a fake service manager and real loopback listeners."""

from __future__ import annotations

import json
import socket
import sys
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import powercontext.service.adapters as service_adapters
from powercontext.cli.pc import endpoints
from powercontext.cli.pc import status as status_module
from powercontext.cli.pc.app import app
from powercontext.service.model import (
    DEFINITION_VERSION,
    OWNERSHIP_MARKER,
    ManagerOwnershipState,
    ManagerRegistration,
    ManagerState,
    NativeRegistration,
    RegistrationState,
    ServiceDefinition,
    SupportState,
)

MISSING_SERVER_REQUIREMENT = "powercontext-missing-server-dependency>=1; extra == 'server'"
CORE_ROUTES = {
    "/health/live": (200, {"status": "ok"}),
    "/health/ready": (200, {"status": "ready", "checks": {}}),
}


@dataclass
class Listener:
    url: str
    listen: str


class _Handler(BaseHTTPRequestHandler):
    routes: Mapping[str, tuple[int, object]] = {}

    def do_GET(self) -> None:
        status, payload = self.routes.get(self.path, (404, {"error": "not found"}))
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-PowerContext-Request-ID", "0123456789abcdef")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - BaseHTTPRequestHandler signature.
        pass


@pytest.fixture
def serve() -> Iterator[object]:
    servers: list[ThreadingHTTPServer] = []

    def start(routes: Mapping[str, tuple[int, object]]) -> Listener:
        handler = type("Handler", (_Handler,), {"routes": dict(routes)})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        return Listener(url=f"http://127.0.0.1:{port}", listen=f"127.0.0.1:{port}")

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _unused_listener() -> Listener:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return Listener(url=f"http://127.0.0.1:{port}", listen=f"127.0.0.1:{port}")


@pytest.fixture
def non_http() -> Iterator[Listener]:
    """A local listener that answers every connection with an SSH banner instead of HTTP."""

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]

    def answer() -> None:
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            with connection:
                connection.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")

    threading.Thread(target=answer, daemon=True).start()
    yield Listener(url=f"http://127.0.0.1:{port}", listen=f"127.0.0.1:{port}")
    server.close()


@dataclass
class FakeServiceManager:
    """A native service manager that reports one registration and never changes it."""

    lock_path: Path
    registration: RegistrationState = RegistrationState.NOT_INSTALLED
    definition: ServiceDefinition | None = None
    ownership: ManagerOwnershipState = ManagerOwnershipState.OWNED
    manager: ManagerState = ManagerState.ACTIVE
    broken: bool = False
    # `pc status` catches every error from the service manager, so unexpected calls are recorded, not raised.
    unexpected: list[str] = field(default_factory=list)

    artifact_path = Path("/fake/powercontext")

    def support(self) -> tuple[SupportState, str]:
        return SupportState.SUPPORTED, "fake manager available"

    def platform_support(self) -> tuple[SupportState, str]:
        return SupportState.SUPPORTED, "fake platform available"

    def inspect(self) -> NativeRegistration:
        if self.broken:
            raise OSError("service manager unavailable")  # noqa: TRY003
        return NativeRegistration(self.registration, self.definition, None, None)

    def loaded_registration(self) -> ManagerRegistration:
        return ManagerRegistration(self.ownership, definition=self.definition)

    def manager_state(self) -> ManagerState:
        return self.manager

    def log_location(self, definition: ServiceDefinition | None) -> str | None:
        return "/fake/logs/server.log" if definition is not None else None

    def __getattr__(self, name: str) -> object:
        # Any other manager call, such as write, start or stop, would break the read-only promise of `pc status`.
        if name.startswith("__"):
            raise AttributeError(name)
        self.unexpected.append(name)
        return lambda *_args, **_kwargs: None


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeServiceManager]:
    fake = FakeServiceManager(lock_path=tmp_path / "service" / ".powercontext.lock")
    monkeypatch.setattr(service_adapters, "native_service_adapter", lambda: fake)
    monkeypatch.setenv("POWERCONTEXT_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("PC_GATEWAY_TARGET_BINDING", raising=False)
    # Nothing on the developer machine may answer for the defaults.
    monkeypatch.setattr(endpoints, "DEFAULT_CORE_ENDPOINT", _unused_listener().url)
    monkeypatch.setattr(endpoints, "DEFAULT_GATEWAY_LISTEN", _unused_listener().listen)
    yield fake
    assert fake.unexpected == [], "pc status called service manager operations beyond reading"


def _register(
    fake: FakeServiceManager,
    endpoint: str,
    *,
    python: str = sys.executable,
    isolated_runtime: bool = False,
) -> None:
    fake.registration = RegistrationState.INSTALLED
    fake.definition = ServiceDefinition(
        ownership=OWNERSHIP_MARKER,
        definition_version=DEFINITION_VERSION,
        package_version=version("powercontext"),
        python_executable=python,
        endpoint=endpoint,
        data_dir=str(fake.lock_path.parent),
        isolated_runtime=isolated_runtime,
    )


def _gateway_env(tmp_path: Path, content: str) -> None:
    directory = tmp_path / "config"
    directory.mkdir(exist_ok=True)
    (directory / "gateway.env").write_text(content)


def _gateway_health(*, model_ready: bool) -> dict[str, tuple[int, object]]:
    return {
        "/healthz": (
            200,
            {"status": "ok", "service": "pc-gateway", "model_ready": model_ready, "last_recall_succeeded": None},
        )
    }


def _status(*arguments: str) -> tuple[int, dict[str, Any]]:
    result = CliRunner().invoke(app, ["status", "--json", *arguments])
    return result.exit_code, json.loads(result.output)


def _text() -> tuple[int, str]:
    result = CliRunner().invoke(app, ["status"])
    return result.exit_code, result.output


def test_fresh_machine_is_not_installed_and_exits_zero(manager: FakeServiceManager) -> None:
    code, report = _status()

    assert code == 0
    assert report["ok"] is True
    assert report["install"] == "full"
    assert report["core"]["managed_by"] == "not_installed"
    assert report["core"]["endpoint_source"] == "default"
    assert report["gateway"]["state"] == "not_configured"
    assert report["gateway"]["endpoint_source"] == "default"


def test_json_report_keeps_a_stable_shape(manager: FakeServiceManager) -> None:
    _, report = _status()

    assert set(report) == {"schema_version", "ok", "install", "core", "gateway", "components", "paths", "notices"}
    assert report["schema_version"] == 1
    # The Core block keeps the `powercontext service status --json` field names.
    assert set(report["core"]) == {
        "managed_by",
        "state",
        "readiness",
        "endpoint",
        "endpoint_source",
        "mcp_url",
        "support",
        "registration",
        "definition",
        "manager_ownership",
        "manager",
        "server_liveness",
        "log_location",
        "recovery_action",
        "detail",
    }
    assert set(report["gateway"]) == {
        "state",
        "configured",
        "endpoint",
        "endpoint_source",
        "model_url",
        "model_ready",
        "core_base",
        "target_binding",
        "service",
        "recovery_action",
        "detail",
    }


def test_cli_managed_core_reports_its_registered_endpoint(manager: FakeServiceManager, serve) -> None:
    core = serve(CORE_ROUTES)
    _register(manager, core.url)

    code, report = _status()

    assert code == 0
    assert report["core"]["managed_by"] == "cli"
    assert report["core"]["state"] == "running"
    assert report["core"]["readiness"] == "ready"
    assert report["core"]["endpoint"] == core.url
    assert report["core"]["endpoint_source"] == "registration"
    assert report["core"]["mcp_url"] == f"{core.url}/mcp/"
    assert report["core"]["registration"] == "installed"


@pytest.mark.parametrize("variant", ["isolated_runtime", "managed_programs_path"])
def test_desktop_managed_core_is_recognized(manager: FakeServiceManager, serve, tmp_path: Path, variant: str) -> None:
    core = serve(CORE_ROUTES)
    if variant == "isolated_runtime":
        _register(manager, core.url, isolated_runtime=True)
    else:
        python = tmp_path / "PowerContextManaged" / "programs" / "server" / "r1" / "bin" / "python3"
        _register(manager, core.url, python=str(python))

    code, report = _status()

    assert code == 0
    assert report["core"]["managed_by"] == "desktop"
    assert report["core"]["state"] == "running"
    assert report["core"]["recovery_action"] is None


def test_stopped_desktop_core_never_suggests_reinstalling_it_from_the_cli(manager: FakeServiceManager) -> None:
    _register(manager, _unused_listener().url, isolated_runtime=True)
    manager.manager = ManagerState.INACTIVE

    code, report = _status()

    assert code == 1
    assert report["core"]["managed_by"] == "desktop"
    assert report["core"]["state"] == "stopped"
    assert "Desktop" in report["core"]["recovery_action"]
    assert "service install" not in report["core"]["recovery_action"]


@pytest.mark.parametrize("case", ["foreign_manager", "foreign_listener"])
def test_desktop_core_in_conflict_never_suggests_reinstalling_it_from_the_cli(
    manager: FakeServiceManager, serve, case: str
) -> None:
    if case == "foreign_manager":
        _register(manager, serve(CORE_ROUTES).url, isolated_runtime=True)
        manager.ownership = ManagerOwnershipState.FOREIGN
    else:
        _register(manager, serve({"/health/live": (200, {"hello": "world"})}).url, isolated_runtime=True)

    code, report = _status()
    _, text = _text()

    assert code == 2
    assert report["core"]["managed_by"] == "conflict"
    assert "Desktop" in report["core"]["recovery_action"]
    assert "service install" not in text
    assert "service install" not in json.dumps(report)


def test_degraded_core_is_reported_and_still_counts_as_working(manager: FakeServiceManager, serve) -> None:
    core = serve({**CORE_ROUTES, "/health/ready": (200, {"status": "degraded", "checks": {}})})
    _register(manager, core.url)

    code, report = _status()

    assert code == 0
    assert report["core"]["state"] == "running"
    assert report["core"]["readiness"] == "degraded"


@pytest.mark.parametrize("place", ["core_default", "core_registered", "gateway"])
def test_non_http_listener_is_a_conflict_not_a_crash(
    manager: FakeServiceManager, non_http: Listener, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    if place == "core_default":
        monkeypatch.setattr(endpoints, "DEFAULT_CORE_ENDPOINT", non_http.url)
    elif place == "core_registered":
        _register(manager, non_http.url)
    else:
        _gateway_env(tmp_path, f"PC_GATEWAY_LISTEN={non_http.listen}\n")

    code, report = _status()

    assert code == 2
    component = report["gateway"] if place == "gateway" else report["core"]
    assert component["state"] == "conflict"


def test_unregistered_core_answering_on_the_default_address_is_external(
    manager: FakeServiceManager, serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = serve(CORE_ROUTES)
    monkeypatch.setattr(endpoints, "DEFAULT_CORE_ENDPOINT", core.url)

    code, report = _status()

    assert code == 0
    assert report["core"]["managed_by"] == "external"
    assert report["core"]["state"] == "running"
    assert report["core"]["readiness"] == "ready"


def test_registered_core_that_is_stopped_exits_one(manager: FakeServiceManager) -> None:
    _register(manager, _unused_listener().url)
    manager.manager = ManagerState.INACTIVE

    code, report = _status()

    assert code == 1
    assert report["ok"] is False
    assert report["core"]["managed_by"] == "cli"
    assert report["core"]["state"] == "stopped"
    assert report["core"]["recovery_action"]


@pytest.mark.parametrize("case", ["invalid_registration", "foreign_manager", "foreign_listener", "default_port_taken"])
def test_core_conflicts_exit_two(
    manager: FakeServiceManager, serve, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    foreign = serve({"/health/live": (200, {"hello": "world"})})
    if case == "invalid_registration":
        manager.registration = RegistrationState.INVALID
    elif case == "foreign_manager":
        _register(manager, _unused_listener().url)
        manager.ownership = ManagerOwnershipState.FOREIGN
    elif case == "foreign_listener":
        _register(manager, foreign.url)
    else:
        monkeypatch.setattr(endpoints, "DEFAULT_CORE_ENDPOINT", foreign.url)

    code, report = _status()

    assert code == 2
    assert report["core"]["managed_by"] == "conflict"
    assert report["core"]["recovery_action"]


def test_unreadable_service_manager_is_reported_instead_of_crashing(manager: FakeServiceManager) -> None:
    manager.broken = True

    code, report = _status()

    assert code == 1
    assert report["core"]["managed_by"] == "unknown"
    assert "OSError" in report["core"]["detail"]


def test_client_only_install_degrades_without_import_errors(
    manager: FakeServiceManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A `powercontext[cli]` install cannot import the Server-side service controller.
    monkeypatch.setitem(sys.modules, "powercontext.service.controller", None)

    code, report = _status()
    text_code, text = _text()

    assert code == 0
    assert text_code == 0
    assert report["install"] == "client-only"
    assert report["core"]["managed_by"] == "not_installed"
    assert report["core"]["registration"] is None
    assert any("client-only install" in notice for notice in report["notices"])
    assert "client-only install" in text
    assert "Traceback" not in text


def test_install_without_the_server_extra_is_client_only(
    manager: FakeServiceManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `powercontext[cli]` can import the controller, but `powercontext service` is not offered without `server`.
    monkeypatch.setattr(status_module, "requires", lambda _name: [MISSING_SERVER_REQUIREMENT])

    code, report = _status()
    _, text = _text()

    assert code == 0
    assert report["install"] == "client-only"
    assert report["core"]["managed_by"] == "not_installed"
    assert "powercontext[cli,server]" in report["core"]["recovery_action"]
    assert "powercontext service" not in text
    assert "powercontext service" not in json.dumps(report)


def test_client_only_install_never_points_to_service_commands(
    manager: FakeServiceManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another install registered this Core; this one has no `powercontext service` to fix it with.
    monkeypatch.setattr(status_module, "requires", lambda _name: [MISSING_SERVER_REQUIREMENT])
    _register(manager, _unused_listener().url)
    manager.manager = ManagerState.INACTIVE

    code, report = _status()
    _, text = _text()

    assert code == 1
    assert report["core"]["managed_by"] == "cli"
    assert "powercontext[cli,server]" in report["core"]["recovery_action"]
    assert "powercontext service" not in text
    assert "powercontext service" not in json.dumps(report)


def test_client_only_install_still_recognizes_a_desktop_core(
    manager: FakeServiceManager, serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(status_module, "requires", lambda _name: [MISSING_SERVER_REQUIREMENT])
    core = serve(CORE_ROUTES)
    _register(manager, core.url, isolated_runtime=True)

    code, report = _status()

    assert code == 0
    assert report["install"] == "client-only"
    assert report["core"]["managed_by"] == "desktop"
    assert report["core"]["endpoint"] == core.url


def test_healthy_gateway_uses_the_listen_address_from_gateway_env(
    manager: FakeServiceManager, serve, tmp_path: Path
) -> None:
    gateway = serve(_gateway_health(model_ready=True))
    _gateway_env(tmp_path, f"PC_GATEWAY_LISTEN={gateway.listen}\n")

    code, report = _status()

    assert code == 0
    assert report["gateway"]["state"] == "running"
    assert report["gateway"]["configured"] is True
    assert report["gateway"]["model_ready"] is True
    assert report["gateway"]["endpoint"] == gateway.url
    assert report["gateway"]["endpoint_source"] == "gateway.env"
    assert report["gateway"]["model_url"] == f"{gateway.url}/gateway/v1"


def test_gateway_without_model_routing_exits_one(manager: FakeServiceManager, serve, tmp_path: Path) -> None:
    gateway = serve(_gateway_health(model_ready=False))
    _gateway_env(tmp_path, f"PC_GATEWAY_LISTEN={gateway.listen}\n")

    code, report = _status()

    assert code == 1
    assert report["gateway"]["state"] == "running"
    assert report["gateway"]["model_ready"] is False


def test_configured_gateway_that_is_not_running_exits_one(manager: FakeServiceManager, tmp_path: Path) -> None:
    _gateway_env(tmp_path, f"PC_GATEWAY_LISTEN={_unused_listener().listen}\n")

    code, report = _status()

    assert code == 1
    assert report["gateway"]["state"] == "not_running"
    assert report["gateway"]["recovery_action"]


@pytest.mark.parametrize(
    "routes",
    [
        {"/healthz": (200, {"status": "ok", "service": "something-else"})},
        {"/other": (200, {})},
    ],
)
def test_gateway_port_held_by_another_program_exits_two(
    manager: FakeServiceManager, serve, tmp_path: Path, routes: dict[str, tuple[int, object]]
) -> None:
    other = serve(routes)
    _gateway_env(tmp_path, f"PC_GATEWAY_LISTEN={other.listen}\n")

    code, report = _status()

    assert code == 2
    assert report["gateway"]["state"] == "conflict"


def test_gateway_pointing_at_a_moved_core_is_noted(manager: FakeServiceManager, serve, tmp_path: Path) -> None:
    core = serve(CORE_ROUTES)
    gateway = serve(_gateway_health(model_ready=True))
    _register(manager, core.url)
    stale = _unused_listener().url
    _gateway_env(tmp_path, f"PC_GATEWAY_LISTEN={gateway.listen}\nPC_GATEWAY_CORE_BASE={stale}\n")

    _, report = _status()

    assert report["gateway"]["core_base"] == stale
    assert any(stale in notice and core.url in notice for notice in report["notices"])


def test_gateway_using_localhost_for_the_same_core_is_not_noted(
    manager: FakeServiceManager, serve, tmp_path: Path
) -> None:
    core = serve(CORE_ROUTES)
    gateway = serve(_gateway_health(model_ready=True))
    _register(manager, core.url)
    port = core.listen.rsplit(":", 1)[1]
    _gateway_env(tmp_path, f"PC_GATEWAY_LISTEN={gateway.listen}\nPC_GATEWAY_CORE_BASE=http://localhost:{port}\n")

    _, report = _status()

    assert report["gateway"]["core_base"] == f"http://localhost:{port}"
    assert not any("connects to Core" in notice for notice in report["notices"])


@pytest.mark.parametrize(
    ("line", "notice"),
    [
        ("PC_GATEWAY_LISTEN=[::1:8787", "PC_GATEWAY_LISTEN in"),
        ("PC_GATEWAY_CORE_BASE=http://[::1", "PC_GATEWAY_CORE_BASE in"),
    ],
)
def test_a_malformed_gateway_address_is_noted_instead_of_breaking_the_report(
    manager: FakeServiceManager, tmp_path: Path, line: str, notice: str
) -> None:
    _gateway_env(tmp_path, f"{line}\n")

    result = CliRunner().invoke(app, ["status", "--json"])

    report = json.loads(result.output)
    assert report["gateway"]["core_base"] is None
    assert any(item.startswith(notice) for item in report["notices"])


def test_target_binding_is_hidden_unless_someone_set_it(manager: FakeServiceManager) -> None:
    _, report = _status()
    _, text = _text()

    assert report["gateway"]["target_binding"] is None
    # The temporary paths on the config and data lines contain this test's name.
    shown = "\n".join(line for line in text.splitlines() if not line.startswith(("config", "data")))
    for word in ("binding", "compatible", "required"):
        assert word not in shown


def test_target_binding_from_the_environment_is_shown_with_its_source(
    manager: FakeServiceManager, serve, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = serve(_gateway_health(model_ready=True))
    _gateway_env(tmp_path, f"PC_GATEWAY_LISTEN={gateway.listen}\n")
    monkeypatch.setenv("PC_GATEWAY_TARGET_BINDING", "required")

    _, report = _status()
    _, text = _text()

    assert report["gateway"]["target_binding"] == {"value": "required", "source": "env"}
    assert "required (from environment variable PC_GATEWAY_TARGET_BINDING)" in text


def test_status_never_prints_secrets(
    manager: FakeServiceManager, serve, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = serve(CORE_ROUTES)
    gateway = serve(_gateway_health(model_ready=True))
    _register(manager, core.url)
    secrets = ("sk-gateway-ingress-secret", "sk-upstream-secret", "core-token-secret", "url-password", "url-token")
    _gateway_env(
        tmp_path,
        f"PC_GATEWAY_LISTEN={gateway.listen}\n"
        "PC_GATEWAY_API_KEY=sk-gateway-ingress-secret\n"
        "PC_GATEWAY_UPSTREAM_API_KEY=sk-upstream-secret\n"
        "PC_GATEWAY_CORE_TOKEN=core-token-secret\n"
        f"PC_GATEWAY_CORE_BASE=http://user:url-password@{core.listen}/?token=url-token\n",
    )
    (tmp_path / "config" / "core.env").write_text("POWERCONTEXT_SERVER_GENERATION__API_KEY=sk-upstream-secret\n")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-upstream-secret")
    monkeypatch.setenv("PC_GATEWAY_TARGET_BINDING", "sk-upstream-secret")

    _, json_output = _status()
    _, text = _text()

    rendered = json.dumps(json_output)
    for secret in secrets:
        assert secret not in rendered
        assert secret not in text
    assert json_output["gateway"]["core_base"] == core.url
    assert json_output["gateway"]["target_binding"] == {"value": "invalid", "source": "env"}


@pytest.mark.parametrize("content", ["{not json", "[]", "", '{"gateway": "../../etc/passwd"}'])
def test_a_damaged_state_file_is_reported_instead_of_looking_unconfigured(
    manager: FakeServiceManager, tmp_path: Path, content: str
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "state.json").write_text(content)

    code, report = _status()

    assert code == 1
    assert report["ok"] is False
    assert any("state.json" in notice for notice in report["notices"])
    _text_code, text = _text()
    assert "action    run `pc gateway --base-url URL --api-key -` again" in text


def test_a_pointer_to_a_missing_revision_is_reported_with_the_newest_backup(
    manager: FakeServiceManager, tmp_path: Path
) -> None:
    revisions = tmp_path / "config" / "revisions"
    revisions.mkdir(parents=True)
    backup = revisions / "gateway-0123456789abcdef.env"
    backup.write_text("PC_GATEWAY_LISTEN=127.0.0.1:18791\n")
    (tmp_path / "config" / "state.json").write_text('{"gateway": "gateway-fedcba9876543210.env", "version": 1}')

    code, report = _status()

    assert code == 1
    assert any("gateway-fedcba9876543210.env" in notice and "missing" in notice for notice in report["notices"])
    _text_code, text = _text()
    assert str(backup) in text


def test_a_fresh_server_install_is_pointed_at_pc_up(manager: FakeServiceManager) -> None:
    code, report = _status()
    _, text = _text()

    assert code == 0
    assert report["core"]["recovery_action"] == "run `pc up` to install and start Core and the Gateway"
    assert "powercontext service install" not in text


def test_a_configured_gateway_that_is_not_running_is_pointed_at_pc_up(
    manager: FakeServiceManager, tmp_path: Path
) -> None:
    _gateway_env(tmp_path, "PC_GATEWAY_UPSTREAM_URL_CHAT=https://api.example.com/v1/chat/completions\n")

    code, report = _status()

    assert code == 1
    assert report["gateway"]["recovery_action"] == "the Gateway is configured but not running; run `pc up`"


def test_settings_the_registered_gateway_service_does_not_use_yet_ask_for_pc_up(
    manager: FakeServiceManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    from powercontext.cli.pc import gateway_service, profiles
    from powercontext.service.environment import read_protected_file

    adapter = gateway_service.SystemdGatewayAdapter(config_home=tmp_path / "systemd-home")
    monkeypatch.setattr(adapter, "support", lambda: (True, "test"))
    monkeypatch.setattr(adapter, "state", lambda: gateway_service.ManagerState.ACTIVE)
    monkeypatch.setattr(gateway_service, "native_gateway_adapter", lambda: adapter)
    running = profiles.commit("gateway", "PC_GATEWAY_LISTEN=127.0.0.1:18791\n")
    binary = tmp_path / "pc-gateway"
    binary.write_bytes(b"binary")
    definition = gateway_service.GatewayDefinition(
        python_executable=sys.executable,
        binary=str(binary),
        binary_sha256=hashlib.sha256(b"binary").hexdigest(),
        version="1.2.3",
        env_file=read_protected_file(running).identity,
        log_dir=str(tmp_path / "logs"),
    )
    adapter.artifact_path.parent.mkdir(parents=True)
    adapter.artifact_path.write_bytes(adapter.render(definition))
    # `pc gateway` then moves the settings on without `pc up`.
    profiles.commit("gateway", "PC_GATEWAY_LISTEN=127.0.0.1:18792\n")

    _code, report = _status()

    assert report["gateway"]["service"]["env_file"] == str(running)
    assert "still uses the previous ones; run `pc up`" in report["gateway"]["recovery_action"]
