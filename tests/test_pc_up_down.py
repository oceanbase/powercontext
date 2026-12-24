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

"""``pc up`` and ``pc down`` against a fake Core service, a fake Gateway service manager and real private files."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from powercontext.cli.pc import components, endpoints, gateway_release, gateway_service, profiles, status
from powercontext.cli.pc import up as up_module
from powercontext.cli.pc.app import app
from powercontext.cli.pc.status import CoreOwner, GatewayState
from powercontext.env_file import parse_environment
from powercontext.service.environment import read_protected_file, write_protected_file
from powercontext.service.model import DEFINITION_VERSION, OWNERSHIP_MARKER, ServiceDefinition

CORE_URL = "http://127.0.0.1:8123"
DESKTOP_URL = "http://127.0.0.1:8456"
TARGET = "x86_64-unknown-linux-gnu"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the Gateway service exists on macOS and Linux only")


@dataclass
class Calls:
    """One ordered log of every service change, Core and Gateway alike."""

    log: list[str] = field(default_factory=list)

    def changes(self, prefix: str) -> list[str]:
        return [entry for entry in self.log if entry.startswith(prefix)]


@dataclass
class FakeCore:
    calls: Calls
    # Where Core keeps its data when its settings name no POWERCONTEXT_HOME: the platform's user data directory.
    default_data_dir: Path
    owner: CoreOwner = CoreOwner.NOT_INSTALLED
    running: bool = False
    endpoint: str = CORE_URL
    definition: ServiceDefinition | None = None
    configure_error: up_module.CoreActionError | None = None
    install_error: up_module.CoreActionError | None = None

    def inspect(self) -> up_module.CoreSnapshot:
        return up_module.CoreSnapshot(
            owner=self.owner,
            running=self.running,
            ready=self.running,
            endpoint=self.endpoint,
            definition=self.definition,
        )

    @contextmanager
    def mutation(self) -> Iterator[None]:
        self.calls.log.append("core:lock")
        yield

    def _register(self, env_file: Path) -> None:
        # Like the real controller, the service ignores this shell's POWERCONTEXT_HOME and reads its settings.
        home = parse_environment(read_protected_file(env_file).content.decode()).get("POWERCONTEXT_HOME")
        data_dir = Path(home) if home else self.default_data_dir
        self.definition = ServiceDefinition(
            ownership=OWNERSHIP_MARKER,
            definition_version=DEFINITION_VERSION,
            package_version=version("powercontext"),
            python_executable=sys.executable,
            endpoint=self.endpoint,
            data_dir=str(data_dir),
            env_file=read_protected_file(env_file).identity,
            isolated_runtime=self.owner is CoreOwner.DESKTOP,
        )

    def install(self, env_file: Path) -> None:
        self.calls.log.append("core:install")
        if self.install_error is not None:
            raise self.install_error
        self.owner = CoreOwner.CLI
        self._register(env_file)
        self.running = True

    def configure(self, env_file: Path, *, start_on_login: bool, running: bool) -> None:
        self.calls.log.append(f"core:configure:{env_file.name}")
        if self.configure_error is not None:
            raise self.configure_error
        self._register(env_file)

    def start(self) -> None:
        self.calls.log.append("core:start")
        self.running = True

    def stop(self) -> None:
        self.calls.log.append("core:stop")
        self.running = False

    def ready(self, endpoint: str) -> bool:
        return self.running


class FakeGatewayAdapter(gateway_service.SystemdGatewayAdapter):
    """Real unit rendering and files; starting and stopping only flip a flag."""

    def __init__(self, root: Path, calls: Calls) -> None:
        super().__init__(config_home=root)
        self.calls = calls
        self.running = False
        self.fail_starts = 0
        # When set, a failed start writes this line to the Gateway's log, as a crashing pc-gateway would.
        self.log_file: Path | None = None
        self.failure_log = ""

    def support(self) -> tuple[bool, str]:
        return True, "fake"

    def write(self, content: bytes) -> None:
        self.calls.log.append("gateway:write")
        self.artifact_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifact_path.write_bytes(content)

    def remove(self) -> None:
        self.calls.log.append("gateway:remove")
        self.artifact_path.unlink(missing_ok=True)

    def start(self) -> None:
        self.calls.log.append("gateway:start")
        if self.fail_starts:
            self.fail_starts -= 1
            self.running = False
            if self.log_file is not None:
                self.log_file.write_text(f"starting\n{self.failure_log}\n")
            return
        self.running = True

    def stop(self) -> None:
        self.calls.log.append("gateway:stop")
        self.running = False

    def state(self) -> gateway_service.ManagerState:
        return gateway_service.ManagerState.ACTIVE if self.running else gateway_service.ManagerState.INACTIVE

    def log_location(self, definition: gateway_service.GatewayDefinition | None) -> str | None:
        return str(self.log_file) if self.log_file is not None else super().log_location(definition)


@dataclass
class World:
    root: Path
    calls: Calls
    core: FakeCore
    gateway: FakeGatewayAdapter
    binary: Path
    foreign_listener: bool = False
    # Addresses where a pc-gateway that pc does not manage answers.
    independent_gateways: set[str] = field(default_factory=set)
    # `create` of every default-Scope lookup, and every dependency install that would have run uv.
    scope_creates: list[bool] = field(default_factory=list)
    installs: list[tuple[str, ...]] = field(default_factory=list)

    @property
    def config(self) -> Path:
        return self.root / "config"

    def state(self) -> dict[str, Any]:
        return json.loads((self.config / "state.json").read_text())

    def active(self, kind: str) -> Path:
        return self.config / "revisions" / self.state()[kind]

    def values(self, kind: str) -> dict[str, str]:
        return parse_environment(read_protected_file(self.active(kind)).content.decode())


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setenv("POWERCONTEXT_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    for name in ("OPENAI_BASE_URL", "PC_GATEWAY_TARGET_BINDING", gateway_release.DOWNLOAD_URL_ENV):
        monkeypatch.delenv(name, raising=False)
    calls = Calls()
    core = FakeCore(calls, default_data_dir=tmp_path / "platform-default")
    gateway = FakeGatewayAdapter(tmp_path / "systemd-home", calls)
    binary = tmp_path / "build" / "pc-gateway"
    binary.parent.mkdir()
    binary.write_text(f'#!/bin/sh\necho "pc-gateway 1.2.3 (0123abc; {TARGET})"\n')
    binary.chmod(0o755)
    current = World(tmp_path, calls, core, gateway, binary)

    def listening() -> str:
        # The managed Gateway answers only on the address of the settings file its service starts with.
        env_file = gateway_service.registered_env_file(gateway)
        return endpoints.gateway_endpoint(endpoints.read_gateway_env(env_file) if env_file else {}).url

    def probe(url: str) -> tuple[GatewayState, bool | None, str | None]:
        if any(endpoints.same_origin(url, other) for other in current.independent_gateways):
            return GatewayState.RUNNING, True, None
        if gateway.running and endpoints.same_origin(url, listening()):
            return GatewayState.RUNNING, True, None
        if current.foreign_listener:
            return GatewayState.CONFLICT, None, "another program answers there"
        return GatewayState.NOT_RUNNING, None, "nothing is listening"

    monkeypatch.setattr(up_module, "_platform", lambda: "linux")
    monkeypatch.setattr(up_module, "_interactive", lambda: False)
    monkeypatch.setattr(up_module, "core_control", lambda: core)
    monkeypatch.setattr(up_module, "gateway_service_manager", lambda: gateway_service.GatewayService(gateway))

    def scope(_url: str, _token: str | None, *, create: bool = True) -> tuple[str | None, str | None]:
        current.scope_creates.append(create)
        return "scope-default", None

    def install(extras: tuple[str, ...], **_: object) -> list[str]:
        current.installs.append(tuple(extras))
        return ["uv", "pip", "install"]

    def no_network(command: object) -> object:
        raise AssertionError(f"tests must not run installers: {command}")  # noqa: TRY003

    monkeypatch.setattr(up_module, "default_scope", scope)
    monkeypatch.setattr(up_module, "HEALTH_TIMEOUT", 0.3)
    monkeypatch.setattr(up_module, "MODEL_READY_TIMEOUT", 0.3)
    monkeypatch.setattr(status, "probe_gateway", probe)
    monkeypatch.setattr(gateway_release, "platform_target", lambda: TARGET)
    monkeypatch.setattr(gateway_release, "release_version", lambda: "1.2.3")
    # Dependencies count as installed, and installing is only recorded: the tests never run uv or reach the network.
    monkeypatch.setattr(components, "extras_installed", lambda _extras: True)
    monkeypatch.setattr(components, "install_extras", install)
    monkeypatch.setattr(components, "_run_installer", no_network)
    return current


def _up(world: World, *arguments: str, binary: bool = True) -> tuple[int, dict[str, Any]]:
    extra = ["--gateway-binary", str(world.binary)] if binary else []
    result = CliRunner().invoke(app, ["up", *extra, *arguments, "--json"])
    return result.exit_code, json.loads(result.output)


def _down(*arguments: str) -> tuple[int, dict[str, Any]]:
    result = CliRunner().invoke(app, ["down", *arguments, "--json"])
    return result.exit_code, json.loads(result.output)


def _registered_desktop(world: World) -> None:
    env_file = world.root / "PowerContextManaged" / "config" / "server.env"
    write_protected_file(env_file, b"POWERCONTEXT_SERVER_HTTP_PORT=8456\n")
    world.core.owner = CoreOwner.DESKTOP
    world.core.endpoint = DESKTOP_URL
    world.core.running = True
    world.core._register(env_file)


def test_first_up_starts_core_then_the_gateway_with_a_fresh_access_key(world: World) -> None:
    code, result = _up(world, "--without", "seekdb")

    assert code == 0, result
    assert result["core"]["action"] == "installed"
    assert result["gateway"]["action"] == "installed"
    assert result["gateway"]["model_ready"] is True
    assert world.calls.log == ["core:lock", "core:install", "gateway:write", "gateway:start"]
    core = world.values("core")
    assert core["POWERCONTEXT_SERVER_DATABASE_KIND"] == "sqlite"
    assert core["POWERCONTEXT_SERVER_DASHBOARD_ENABLED"] == "true"
    assert not any(name.startswith("PC_GATEWAY_") for name in core)
    gateway = world.values("gateway")
    assert gateway["PC_GATEWAY_CORE_BASE"] == CORE_URL
    assert gateway["PC_GATEWAY_INJECTION"] == "conversations"
    assert gateway["PC_GATEWAY_DEFAULT_SCOPE"] == "scope-default"
    access_key = gateway["PC_GATEWAY_API_KEY"]
    assert len(access_key) >= 32
    assert access_key != gateway.get("PC_GATEWAY_CORE_TOKEN")
    unit = world.gateway.artifact_path.read_bytes()
    for forbidden in (access_key, "PC_GATEWAY_API_KEY", "PC_GATEWAY_UPSTREAM_API_KEY"):
        assert forbidden.encode() not in unit
    assert access_key not in json.dumps(result)
    # The local build was copied into the managed directory, so later edits of the original cannot change it.
    assert result["gateway"]["binary"] == str(world.root / "data" / "gateway" / "1.2.3" / "pc-gateway")
    assert world.state()["up"]["database"] == "sqlite"


def test_a_first_up_defaults_to_seekdb(world: World) -> None:
    code, result = _up(world)

    assert code == 0, result
    assert world.values("core")["POWERCONTEXT_SERVER_DATABASE_KIND"] == "seekdb"


def test_a_first_up_keeps_existing_seekdb_data_in_use(world: World) -> None:
    # Core's own default is SQLite, so data found only in seekdb/ must be named in its settings.
    (world.root / "data" / "seekdb").mkdir(parents=True)
    (world.root / "data" / "seekdb" / "data.bin").write_bytes(b"x")

    code, result = _up(world)

    assert code == 0, result
    assert result["core"]["database"] == "seekdb"
    assert world.values("core")["POWERCONTEXT_SERVER_DATABASE_KIND"] == "seekdb"


def test_up_again_with_nothing_to_change_restarts_nothing(world: World) -> None:
    assert _up(world, "--without", "seekdb")[0] == 0
    world.calls.log.clear()

    # The second run does not even need --gateway-binary: it reuses the installed copy.
    code, result = _up(world, binary=False)

    assert code == 0, result
    assert result["changed"] is False
    assert result["core"]["action"] == "unchanged"
    assert result["gateway"]["action"] == "unchanged"
    assert [entry for entry in world.calls.log if entry != "core:lock"] == []


def test_a_gateway_that_fails_to_start_leaves_core_running_and_is_stopped(world: World) -> None:
    world.gateway.fail_starts = 1

    code, result = _up(world, "--without", "seekdb")

    assert code == 1
    assert result["core"]["action"] == "installed"
    assert world.core.running is True
    assert "core:stop" not in world.calls.log
    assert result["gateway"]["action"] == "failed"
    assert "Core is ready" in result["gateway"]["detail"]
    assert world.calls.log[-1] == "gateway:stop"


def test_a_failed_gateway_change_puts_the_previous_one_back(world: World) -> None:
    assert _up(world, "--without", "seekdb")[0] == 0
    previous_unit = world.gateway.artifact_path.read_bytes()
    previous_profile = world.active("gateway")
    world.calls.log.clear()
    world.gateway.fail_starts = 1

    code, result = _up(world, "--gateway-port", "8799")

    assert code == 1
    assert result["gateway"]["action"] == "rolled_back"
    assert world.gateway.artifact_path.read_bytes() == previous_unit
    assert world.active("gateway") == previous_profile
    assert world.gateway.running is True
    assert world.calls.changes("core:") == ["core:lock"]


def test_a_core_that_rolls_back_leaves_the_gateway_alone(world: World) -> None:
    assert _up(world, "--without", "seekdb")[0] == 0
    world.calls.log.clear()
    world.core.configure_error = up_module.CoreActionError("did not become ready", restored=True)
    plugin = world.root / "kb"
    plugin.mkdir()
    (plugin / "plugin.py").write_text("# plugin\n")

    code, result = _up(world, "--add", "knowledge-base", "--plugin-source", str(plugin))

    assert code == 1
    assert result["core"]["action"] == "rolled_back"
    assert result["gateway"]["action"] == "skipped"
    assert world.calls.changes("gateway:") == []


def test_a_desktop_core_is_only_read(world: World) -> None:
    _registered_desktop(world)
    definition = world.core.definition

    code, result = _up(world, "--without", "seekdb")

    assert code == 0, result
    assert result["core"]["managed_by"] == "desktop"
    assert result["core"]["action"] == "unchanged"
    assert world.calls.changes("core:") == []
    assert world.core.definition == definition
    assert not list((world.config / "revisions").glob("core-*.env"))
    assert world.values("gateway")["PC_GATEWAY_CORE_BASE"] == DESKTOP_URL
    # The default Scope is only read from a Core that pc does not manage, never created in it.
    assert world.scope_creates == [False]


@pytest.mark.parametrize(
    "arguments",
    [("--add", "knowledge-base"), ("--switch-database", "seekdb")],
)
def test_desktop_core_settings_are_refused_before_anything_changes(world: World, arguments: tuple[str, ...]) -> None:
    _registered_desktop(world)

    code, result = _up(world, *arguments)

    assert code == 2
    assert "Desktop" in result["error"]
    assert world.calls.log == []


def test_down_stops_the_gateway_first_and_leaves_a_desktop_core(world: World) -> None:
    _registered_desktop(world)
    assert _up(world)[0] == 0
    world.calls.log.clear()

    code, result = _down()

    assert code == 0
    assert result["gateway"] == "stopped"
    assert result["core"] == "left_running"
    assert world.calls.log == ["gateway:stop"]
    assert world.core.running is True

    world.calls.log.clear()
    assert _down("--all")[0] == 0
    assert world.calls.log == ["core:lock", "gateway:stop", "core:stop"]


def test_down_stops_a_cli_core_after_the_gateway(world: World) -> None:
    assert _up(world, "--without", "seekdb")[0] == 0
    world.calls.log.clear()

    code, result = _down()

    assert code == 0
    assert (result["gateway"], result["core"]) == ("stopped", "stopped")
    assert world.calls.log == ["core:lock", "gateway:stop", "core:stop"]


def test_up_after_down_starts_both_again(world: World) -> None:
    assert _up(world, "--without", "seekdb")[0] == 0
    assert _down()[0] == 0
    world.calls.log.clear()

    code, result = _up(world, binary=False)

    assert code == 0, result
    assert result["core"]["action"] == "started"
    assert world.calls.log == ["core:lock", "core:start", "gateway:write", "gateway:start"]


@pytest.mark.parametrize(
    "where",
    [
        "environment",
        "OPENAI_BASE_URL",
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL",
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BASE_URL",
    ],
)
def test_model_urls_pointing_at_the_gateway_are_refused(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    loop = "http://localhost:8787/gateway/v1"
    if where == "environment":
        monkeypatch.setenv("OPENAI_BASE_URL", loop)
    else:
        write_protected_file(world.config / "core.env", f"{where}={loop}\n".encode())

    code, result = _up(world)

    assert code == 2
    assert "loop" in result["error"]
    assert world.calls.log == []


def test_native_windows_exits_two_and_points_to_wsl(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(up_module, "_platform", lambda: "win32")

    code, result = _up(world)

    assert code == 2
    assert "WSL2" in result["error"]
    assert "--without gateway" in result["error"]
    assert world.calls.log == []


def _existing_sqlite(world: World) -> None:
    database = world.root / "data" / "powercontext.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    database.write_bytes(b"SQLite format 3\x00" + b"\x00" * 4096)
    write_protected_file(world.config / "core.env", b"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\n")


def test_existing_sqlite_data_is_never_switched_silently(world: World) -> None:
    _existing_sqlite(world)

    code, result = _up(world, "--switch-database", "seekdb")

    assert code == 2
    assert "does not migrate" in result["error"]
    assert world.calls.log == []
    assert not (world.config / "revisions").exists()

    # Plain `pc up` keeps SQLite even though seekdb is the default for new installs.
    code, result = _up(world)
    assert code == 0, result
    assert world.values("core")["POWERCONTEXT_SERVER_DATABASE_KIND"] == "sqlite"


def test_a_confirmed_switch_changes_only_the_database_kind(world: World) -> None:
    _existing_sqlite(world)
    assert _up(world)[0] == 0
    before = world.values("core")
    world.calls.log.clear()

    code, result = _up(world, "--switch-database", "seekdb", "--yes")

    assert code == 0, result
    after = world.values("core")
    assert after["POWERCONTEXT_SERVER_DATABASE_KIND"] == "seekdb"
    assert {k: v for k, v in after.items() if k != "POWERCONTEXT_SERVER_DATABASE_KIND"} == {
        k: v for k, v in before.items() if k != "POWERCONTEXT_SERVER_DATABASE_KIND"
    }
    assert world.calls.changes("core:configure")
    assert (world.root / "data" / "powercontext.db").exists()
    # seekdb's dependencies were already installed, so the switch installs nothing (and works offline).
    assert world.installs == []


def test_a_switch_to_seekdb_installs_its_dependencies_only_when_missing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _existing_sqlite(world)
    assert _up(world)[0] == 0
    monkeypatch.setattr(components, "extras_installed", lambda extras: tuple(extras) != components.SEEKDB_EXTRAS)

    code, result = _up(world, "--switch-database", "seekdb", "--yes")

    assert code == 0, result
    assert world.installs == [components.SEEKDB_EXTRAS]


def test_a_first_up_after_pc_gateway_shared_settings_is_still_a_first_install(world: World) -> None:
    # `pc gateway --share-with-core` before any `pc up` leaves an active Core profile with only the model.
    revision = profiles.publish("core", "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-test\n")
    profiles.activate("core", revision)

    code, result = _up(world)

    assert code == 0, result
    assert result["core"]["action"] == "installed"
    assert result["core"]["database"] == "seekdb"
    core = world.values("core")
    assert core["POWERCONTEXT_SERVER_DATABASE_KIND"] == "seekdb"
    assert core["POWERCONTEXT_SERVER_DASHBOARD_ENABLED"] == "true"
    assert core["POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL"] == "openai-chat:gpt-test"


def test_without_seekdb_on_an_existing_seekdb_install_asks_for_an_explicit_switch(world: World) -> None:
    assert _up(world)[0] == 0
    (world.root / "data" / "seekdb").mkdir(parents=True)
    (world.root / "data" / "seekdb" / "data.bin").write_bytes(b"x")
    world.calls.log.clear()

    code, result = _up(world, "--without", "seekdb")

    assert code == 2
    assert "--switch-database sqlite" in result["error"]
    assert world.calls.log == []


def test_knowledge_base_plugin_is_placed_atomically_and_configured(world: World) -> None:
    plugin = world.root / "kb"
    (plugin / "pc_knowledge_base").mkdir(parents=True)
    (plugin / "plugin.py").write_text("# plugin\n")
    (plugin / "pc_knowledge_base" / "__init__.py").write_text("")
    (plugin / "node_modules").mkdir()

    code, result = _up(world, "--add", "knowledge-base", "--plugin-source", str(plugin))

    assert code == 0, result
    installed = world.root / "data" / "plugins" / "knowledge-base"
    assert (installed / "plugin.py").read_text() == "# plugin\n"
    assert not (installed / "node_modules").exists()
    assert [entry.name for entry in (world.root / "data" / "plugins").iterdir()] == ["knowledge-base"]
    assert world.values("core")["POWERCONTEXT_SERVER_PLUGINS_DIR"] == str(world.root / "data" / "plugins")
    assert result["components"] == ["knowledge-base"]

    world.calls.log.clear()
    code, result = _up(world, "--add", "knowledge-base", "--plugin-source", str(plugin))
    assert code == 0
    assert result["changed"] is False


def test_plugin_source_without_add_is_a_usage_error(world: World) -> None:
    code, result = _up(world, "--plugin-source", str(world.root))

    assert code == 2
    assert "--add knowledge-base" in result["error"]


def test_a_foreign_listener_on_the_gateway_port_stops_before_any_change(world: World) -> None:
    world.foreign_listener = True

    code, result = _up(world)

    assert code == 2
    assert "--gateway-port" in result["error"]
    assert world.calls.log == []


def test_a_port_held_by_an_unmanaged_gateway_is_refused_before_the_running_one_is_touched(world: World) -> None:
    assert _up(world, "--without", "seekdb", "--gateway-port", "9100")[0] == 0
    unit = world.gateway.artifact_path.read_bytes()
    profile = world.active("gateway")
    world.independent_gateways.add("http://127.0.0.1:9200")
    world.calls.log.clear()

    code, result = _up(world, "--gateway-port", "9200")

    assert code == 2
    assert "http://127.0.0.1:9200 is already in use" in result["error"]
    assert world.calls.log == []
    assert world.gateway.artifact_path.read_bytes() == unit
    assert world.active("gateway") == profile
    assert world.gateway.running is True


def test_a_gateway_that_does_not_stay_running_is_not_taken_for_one_answering_its_port(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.gateway.fail_starts = 1
    original_start = world.gateway.start

    def start() -> None:
        # Another pc-gateway takes the port between planning and starting; the managed one exits.
        world.independent_gateways.add(endpoints.gateway_endpoint({}).url)
        original_start()

    monkeypatch.setattr(world.gateway, "start", start)

    code, result = _up(world, "--without", "seekdb")

    assert code == 1
    assert result["gateway"]["action"] == "failed"
    assert world.calls.log[-1] == "gateway:stop"


def test_a_running_pc_up_blocks_a_second_one(world: World) -> None:
    lock = world.config / "pc-up.lock"
    with profiles.exclusive_lock(lock):
        code, result = _up(world)

    assert code == 2
    assert "another `pc up`" in result["error"]
    assert world.calls.log == []


def test_without_gateway_manages_core_alone(world: World) -> None:
    code, result = _up(world, "--without", "gateway", "--without", "seekdb", binary=False)

    assert code == 0, result
    assert result["gateway"]["action"] == "skipped"
    assert world.calls.changes("gateway:") == []
    assert world.state()["up"]["gateway"]["enabled"] is False


def test_gateway_log_lines_shown_after_a_failed_start_hide_every_secret(world: World) -> None:
    upstream_key, header_token = "sk-upstream-SECRET-5d1e", "hdr-SECRET-9a0b"
    write_protected_file(
        world.config / "gateway.env",
        (
            f"PC_GATEWAY_UPSTREAM_API_KEY={upstream_key}\n"
            f'PC_GATEWAY_UPSTREAM_HEADERS=\'{{"Authorization":"Bearer {header_token}"}}\'\n'
        ).encode(),
    )
    world.gateway.log_file = world.root / "gateway.stderr.log"
    world.gateway.failure_log = f"upstream rejected key {upstream_key} (Authorization: Bearer {header_token})"
    world.gateway.fail_starts = 1

    result = CliRunner().invoke(app, ["up", "--gateway-binary", str(world.binary)])

    assert result.exit_code == 1
    assert "upstream rejected key ***" in result.output
    assert upstream_key not in result.output
    assert header_token not in result.output


def test_a_local_gateway_build_for_another_platform_is_refused(world: World) -> None:
    world.binary.write_text('#!/bin/sh\necho "pc-gateway 1.2.3 (0123abc; aarch64-apple-darwin)"\n')

    code, result = _up(world)

    assert code == 1
    assert "aarch64-apple-darwin" in result["error"]
    assert "rebuild it on this machine" in result["error"]
    assert world.calls.changes("gateway:") == []
    assert world.calls.changes("core:install") == []


def test_down_reports_a_gateway_service_it_cannot_inspect(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> gateway_service.ManagerState:
        raise gateway_service.GatewayServiceError("cannot run systemctl: TimeoutExpired")  # noqa: TRY003

    # The service manager's status query times out.
    monkeypatch.setattr(world.gateway, "state", broken)

    result = CliRunner().invoke(app, ["down"])

    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert "could not be inspected" in result.output


def test_default_scope_is_only_read_from_a_core_pc_does_not_manage() -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    requests: list[str] = []

    class NoDefaultScope(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            requests.append(f"{self.command} {self.path}")
            self.send_response(404 if self.command == "GET" else 201)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"scope_id": "created"}')

        do_GET = do_POST = do_PUT = _answer

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - BaseHTTPRequestHandler signature.
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), NoDefaultScope)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        scope, notice = up_module.default_scope(url, None, create=False)
        assert (scope, requests) == (None, ["GET /v1/scopes/default"])
        assert notice is not None

        requests.clear()
        up_module.default_scope(url, None, create=True)
        assert requests[:2] == ["GET /v1/scopes/default", "POST /v1/scopes"]
    finally:
        server.shutdown()
        server.server_close()


def test_a_local_cargo_build_that_reports_only_its_architecture_is_accepted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `cargo build` without the release metadata prints just `std::env::consts::ARCH`.
    monkeypatch.setattr(gateway_release, "platform_target", lambda: "aarch64-apple-darwin")
    world.binary.write_text('#!/bin/sh\necho "pc-gateway 0.1.0 (unknown; aarch64)"\n')

    code, result = _up(world, "--without", "seekdb")

    assert code == 0, result
    assert result["gateway"]["action"] == "installed"


def test_the_dashboard_is_switched_with_a_flag(world: World) -> None:
    assert _up(world, "--without", "seekdb")[0] == 0
    assert world.values("core")["POWERCONTEXT_SERVER_DASHBOARD_ENABLED"] == "true"
    world.calls.log.clear()

    code, result = _up(world, "--dashboard", "off")

    assert code == 0, result
    assert world.values("core")["POWERCONTEXT_SERVER_DASHBOARD_ENABLED"] == "false"
    assert world.calls.changes("core:configure")

    world.calls.log.clear()
    assert _up(world, "--dashboard", "off")[1]["changed"] is False
    assert world.calls.changes("core:") == ["core:lock"]


def test_the_dashboard_flag_is_refused_for_a_desktop_core(world: World) -> None:
    _registered_desktop(world)

    code, result = _up(world, "--dashboard", "on")

    assert code == 2
    assert "Desktop" in result["error"]
    assert world.calls.log == []


def test_gateway_port_never_replaces_an_address_beyond_this_machine(world: World) -> None:
    write_protected_file(world.config / "gateway.env", b"PC_GATEWAY_LISTEN=0.0.0.0:9000\n")

    code, result = _up(world, "--gateway-port", "8787")

    assert code == 2
    assert "pc gateway --listen" in result["error"]
    assert world.calls.log == []


def test_gateway_port_says_when_it_moves_the_gateway(world: World) -> None:
    write_protected_file(world.config / "gateway.env", b"PC_GATEWAY_LISTEN=127.0.0.1:9000\n")

    code, result = _up(world, "--gateway-port", "8799", "--without", "seekdb")

    assert code == 0, result
    assert "the Gateway moves from 127.0.0.1:9000 to 127.0.0.1:8799" in result["notices"]
    assert world.values("gateway")["PC_GATEWAY_LISTEN"] == "127.0.0.1:8799"


def test_pc_up_writes_settings_under_the_state_lock_pc_gateway_uses(world: World) -> None:
    import subprocess
    import time

    world.config.mkdir(parents=True, exist_ok=True)
    world.config.chmod(0o700)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('locked', flush=True)\n"
            "time.sleep(1.5)\n",
            str(world.config / ".state.lock"),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        started = time.monotonic()
        code, result = _up(world, "--without", "seekdb")
        waited = time.monotonic() - started
    finally:
        holder.wait(timeout=10)

    assert code == 0, result
    assert waited >= 1.0
    assert world.active("gateway").is_file()
    assert world.active("core").is_file()


def test_committing_identical_settings_keeps_the_registered_revision_runnable(world: World) -> None:
    assert _up(world, "--without", "seekdb")[0] == 0
    revision = world.active("gateway")
    before = revision.stat().st_mtime_ns

    # `pc gateway` saving the same settings again must not change the file the service pinned.
    assert profiles.commit("gateway", revision.read_text()) == revision

    assert revision.stat().st_mtime_ns == before
    world.calls.log.clear()
    assert _up(world, binary=False)[1]["changed"] is False


def test_a_first_up_keeps_the_shells_data_directory_for_the_service(world: World) -> None:
    code, result = _up(world, "--without", "seekdb")

    assert code == 0, result
    data_dir = str((world.root / "data").resolve())
    assert world.values("core")["POWERCONTEXT_HOME"] == data_dir
    assert world.core.definition is not None
    assert world.core.definition.data_dir == data_dir


def test_a_first_up_finds_existing_data_in_the_directory_the_core_settings_name(world: World) -> None:
    other = world.root / "other"
    other.mkdir()
    (other / "powercontext.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * 4096)
    write_protected_file(world.config / "core.env", f"POWERCONTEXT_HOME={other}\n".encode())

    code, result = _up(world)

    assert code == 0, result
    assert result["core"]["database"] == "sqlite"
    assert "POWERCONTEXT_SERVER_DATABASE_KIND" not in world.values("core")
    assert world.values("core")["POWERCONTEXT_HOME"] == str(other)


def test_a_relative_data_directory_in_the_core_settings_is_refused(world: World) -> None:
    write_protected_file(world.config / "core.env", b"POWERCONTEXT_HOME=relative/data\n")

    code, result = _up(world)

    assert code == 2
    assert "absolute path" in result["error"]
    assert world.calls.log == []
    assert not (world.config / "revisions").exists()


@pytest.mark.parametrize(
    "setting",
    [
        'POWERCONTEXT_SERVER_DATABASE=\'{"kind":"sqlite","url":"sqlite+aiosqlite:///{root}/data/j.db"}\'',
        "POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{root}/data/j.db",
    ],
)
def test_a_first_up_keeps_a_sqlite_database_configured_without_its_kind(world: World, setting: str) -> None:
    write_protected_file(world.config / "core.env", (setting.replace("{root}", str(world.root)) + "\n").encode())

    code, result = _up(world)

    assert code == 0, result
    assert result["core"]["database"] == "sqlite"
    assert "POWERCONTEXT_SERVER_DATABASE_KIND" not in world.values("core")


def test_core_settings_that_would_not_load_are_refused_before_anything_changes(world: World) -> None:
    write_protected_file(
        world.config / "core.env",
        b"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nPOWERCONTEXT_SERVER_DATABASE_PATH=/tmp/seekdb-SECRET\n",
    )

    code, result = _up(world)

    assert code == 2
    assert "would not load" in result["error"]
    assert "path" in result["error"]
    # Only the field is named; its value is never shown.
    assert "SECRET" not in result["error"]
    assert world.calls.log == []
    assert not (world.config / "revisions").exists()


def test_a_failed_first_install_does_not_leave_its_settings_active(world: World) -> None:
    world.core.install_error = up_module.CoreActionError("the service failed readiness")

    code, result = _up(world, "--without", "seekdb")

    assert code == 1
    assert result["core"]["action"] == "failed"
    assert "core" not in world.state()


def test_a_switch_removes_the_database_settings_the_new_database_does_not_accept(world: World) -> None:
    custom = world.root / "data" / "custom.db"
    write_protected_file(
        world.config / "core.env",
        f"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nPOWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{custom}\n"
        "POWERCONTEXT_SERVER_DATABASE_ECHO=false\n".encode(),
    )
    assert _up(world)[0] == 0

    code, result = _up(world, "--switch-database", "seekdb", "--yes")

    assert code == 0, result
    after = world.values("core")
    assert after["POWERCONTEXT_SERVER_DATABASE_KIND"] == "seekdb"
    assert "POWERCONTEXT_SERVER_DATABASE_URL" not in after
    assert after["POWERCONTEXT_SERVER_DATABASE_ECHO"] == "false"
    assert any("removed POWERCONTEXT_SERVER_DATABASE_URL" in notice for notice in result["notices"])
    assert world.calls.changes("core:configure")


def test_a_switch_names_the_settings_it_removes_before_it_is_confirmed(world: World) -> None:
    custom = world.root / "data" / "custom.db"
    write_protected_file(
        world.config / "core.env",
        f"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nPOWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{custom}\n".encode(),
    )
    assert _up(world)[0] == 0

    code, result = _up(world, "--switch-database", "seekdb")

    assert code == 2
    assert "removes POWERCONTEXT_SERVER_DATABASE_URL" in result["error"]
    assert "Switching back later shows it again" not in result["error"]


def test_a_switch_of_a_json_database_configuration_is_refused(world: World) -> None:
    write_protected_file(
        world.config / "core.env",
        f'POWERCONTEXT_SERVER_DATABASE=\'{{"kind":"sqlite","url":"sqlite+aiosqlite:///{world.root}/data/j.db"}}\'\n'.encode(),
    )
    assert _up(world)[0] == 0
    world.calls.log.clear()

    code, result = _up(world, "--switch-database", "seekdb", "--yes")

    assert code == 2
    assert "POWERCONTEXT_SERVER_DATABASE" in result["error"]
    assert world.calls.changes("core:configure") == []


def test_core_settings_saved_by_another_pc_while_pc_up_prepares_are_not_overwritten(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _existing_sqlite(world)
    assert _up(world)[0] == 0
    world.calls.log.clear()
    monkeypatch.setattr(components, "extras_installed", lambda extras: tuple(extras) != components.SEEKDB_EXTRAS)
    newer: list[Path] = []

    def install(extras: tuple[str, ...], **_: object) -> list[str]:
        # `pc gateway --share-with-core` saves new Core settings while the dependencies install.
        newer.append(profiles.commit("core", world.active("core").read_text() + "# shared by pc gateway\n"))
        return ["uv", "pip", "install"]

    monkeypatch.setattr(components, "install_extras", install)

    code, result = _up(world, "--switch-database", "seekdb", "--yes")

    assert code == 1
    assert "changed by another pc command" in result["error"]
    assert world.active("core") == newer[0]
    assert world.calls.changes("core:configure") == []


def test_gateway_settings_saved_by_another_pc_while_pc_up_runs_are_not_overwritten(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    newer: list[Path] = []
    add_secret = up_module._add_secret

    def concurrent(redact: Any, value: str) -> None:
        # `pc gateway` saves new Gateway settings after pc up read them, before it commits its own.
        if not newer:
            newer.append(profiles.commit("gateway", "PC_GATEWAY_UPSTREAM_API_KEY=sk-newer\n"))
        add_secret(redact, value)

    monkeypatch.setattr(up_module, "_add_secret", concurrent)
    write_protected_file(world.config / "gateway.env", b"PC_GATEWAY_UPSTREAM_API_KEY=sk-older\n")

    code, result = _up(world, "--without", "seekdb")

    assert code == 1
    assert "the Gateway was not changed" in result["error"]
    assert world.active("gateway") == newer[0]
    assert world.calls.changes("gateway:") == []


@pytest.mark.parametrize("secret", ["1", "true", 'ab"c\\d'])
def test_json_output_stays_valid_and_hides_a_key_that_looks_like_json(world: World, secret: str) -> None:
    import shlex

    write_protected_file(world.config / "gateway.env", f"PC_GATEWAY_UPSTREAM_API_KEY={shlex.quote(secret)}\n".encode())
    world.gateway.log_file = world.root / "gateway.stderr.log"
    world.gateway.failure_log = f"upstream rejected key {secret}"
    world.gateway.fail_starts = 1

    output = CliRunner().invoke(app, ["up", "--gateway-binary", str(world.binary), "--without", "seekdb", "--json"])

    result = json.loads(output.output)
    assert output.exit_code == 1
    assert result["schema_version"] == 1
    assert result["ok"] is False
    assert isinstance(result["changed"], bool)
    assert "upstream rejected key ***" in output.output
    if secret not in {"1", "true"}:
        assert secret not in output.output
        assert json.dumps(secret)[1:-1] not in output.output
