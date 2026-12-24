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

"""``pc update`` end to end against a fake ``uv``, a fake installed ``powercontext``, a loopback Release server and fake
service managers. The fake ``powercontext`` keeps the database revision in the real SQLite file (``user_version``) or
seekdb directory, so a restore that misses a file is caught by the old release's ``db-migrate verify``."""

from __future__ import annotations

import dataclasses
import hashlib
import importlib
import io
import json
import os
import shutil
import sqlite3
import stat
import sys
import tarfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from powercontext import paths as core_paths
from powercontext.cli.pc import components, gateway_release, gateway_service, status, update_journal
from powercontext.cli.pc import up as up_module
from powercontext.cli.pc import update as update_module
from powercontext.cli.pc.app import app
from powercontext.cli.pc.status import CoreOwner, GatewayState
from powercontext.service.environment import read_protected_file, write_protected_file
from powercontext.service.model import DEFINITION_VERSION, OWNERSHIP_MARKER, ServiceDefinition

OLD, NEW = "1.0.0", "1.1.0"
TARGET = "x86_64-unknown-linux-gnu"
CORE_URL = "http://127.0.0.1:8123"
CORE_SECRET = "sk-core-secret-0123456789"  # noqa: S105 - a fake key the tests look for.
UPSTREAM_SECRET = "sk-upstream-secret-9876543210"  # noqa: S105
INDEX_SECRET = "idx-secret-24680"  # noqa: S105

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fakes are POSIX shell wrappers")

FAKE_POWERCONTEXT = r"""
import hashlib, json, os, sqlite3, sys
from pathlib import Path

VERSION = os.environ["FAKE_PC_VERSION"]
WORLD = Path(os.environ["FAKE_WORLD"])
world = json.loads(WORLD.read_text())
args = sys.argv[1:]
world["log"].append(f"{VERSION}:" + " ".join(args))
# Shell variables that would change which Core configuration this command reads.
ambient = sorted(name for name in os.environ if name == "POWERCONTEXT_HOME" or name.startswith("POWERCONTEXT_SERVER_"))
world.setdefault("ambient", []).append(ambient)
WORLD.write_text(json.dumps(world))


def save():
    WORLD.write_text(json.dumps(world))


def option(name):
    return args[args.index(name) + 1] if name in args else None


def env_file():
    value = option("--env-file")
    assert value != "", "an empty --env-file names the working directory"
    return Path(value) if value else None


def settings():
    if env_file() is None:
        return {}
    return dict(line.split("=", 1) for line in env_file().read_text().splitlines() if "=" in line)


# Like the Server: the settings file names the data directory first, then this process's POWERCONTEXT_HOME.
home = settings().get("POWERCONTEXT_HOME") or os.environ.get("POWERCONTEXT_HOME")
location = Path(home) / Path(world["db_path"]).name if home else Path(world["db_path"])
state_dir = location.with_name(location.name + ".pc-migration-state")


def revision():
    if world["db_kind"] == "sqlite":
        with sqlite3.connect(location) as connection:
            return connection.execute("PRAGMA user_version").fetchone()[0]
    return int((location / "revision").read_text())


def set_revision(value):
    if world["db_kind"] == "sqlite":
        with sqlite3.connect(location) as connection:
            connection.execute(f"PRAGMA user_version={int(value)}")
            connection.execute("INSERT INTO notes VALUES ('migrated')")
    else:
        (location / "revision").write_text(str(value))
        (location / "migrated.dat").write_text("new layout")


def maintenance():
    path = state_dir / "maintenance.json"
    return json.loads(path.read_text()).get("state") if path.is_file() else None


def history():
    path = state_dir / "history.json"
    return json.loads(path.read_text())["applied"] if path.is_file() else None


def state():
    head = world["heads"][VERSION]
    if maintenance() == "active":
        return "recovery_required"
    # The migration records must match the database, as the real checksum check requires.
    if history() is None or len(history()) != revision():
        return "blocked"
    current = revision()
    if current == head:
        return "ready"
    return "migration_required" if current < head else "blocked"


def recovery_point():
    backups = location.with_name(location.name + ".pc-migration-backups")
    backups.mkdir(exist_ok=True)
    point = backups / "rp-1.sqlite3"
    if not point.exists():
        with sqlite3.connect(location) as source, sqlite3.connect(point) as copy:
            source.backup(copy)
        digest = hashlib.sha256(point.read_bytes()).hexdigest()
        (backups / "rp-1.json").write_text(json.dumps({"location": str(point), "checksum": digest}))
    return point


def secret_in_settings():
    return settings().get("OPENAI_API_KEY", "")


def db_migrate(command):
    managed = "--manage-service" in args and world.get("real_service")
    if env_file() is None and Path(".env").is_file():
        # Without --env-file the real command reads ./.env, which is not Core's settings.
        print(json.dumps({"state": "blocked", "error": "env_mismatch", "message": "read an unrelated ./.env"}))
        sys.exit(1)
    if command in {"plan", "verify", "status"}:
        current = state()
        if current == "blocked":
            print(json.dumps({"state": "blocked", "error": "checksum_conflict", "message": "records do not match"}))
            sys.exit(1)
        if managed:
            # The real plan validates the service registration against its maintenance record.
            real_controller().maintenance_summary(env_file=env_file())
        ready = current == "ready" and command == "verify"
        print(json.dumps({"state": current, "plan_id": f"plan-{VERSION}-{revision()}", "server_ready": ready}))
        return
    assert "--yes" in args and "--maintenance-confirmed" in args and option("--plan-id")
    backup = option("--backup")
    if backup == "manual":
        assert "--backup-confirmed" in args and Path(option("--backup-ref")).exists()
    if managed:
        controller = real_controller()
        summary = controller.maintenance_summary(env_file=env_file())
        with controller.maintenance(expected_fingerprint=summary.fingerprint, env_file=env_file()) as session:
            result = migrate(backup)
            session.complete()
        save()
    else:
        result = migrate(backup)
    print(json.dumps(result))


def migrate(backup):
    if state() == "ready":
        return {"state": "ready", "server_ready": True, "changed": False}
    if world.get("backup_fail"):
        # db-migrate records that it is preparing, then cannot write its backup: the database is not touched.
        state_dir.mkdir(exist_ok=True)
        evidence = {"state": "preparing", "backup_state": "pending", "backup": None}
        (state_dir / "maintenance.json").write_text(json.dumps(evidence))
        print(json.dumps({"state": "blocked", "error": "backup_failed", "message": "no space for the backup"}))
        sys.exit(1)
    point = recovery_point() if world["db_kind"] == "sqlite" and backup == "auto" else None
    state_dir.mkdir(exist_ok=True)
    (state_dir / "maintenance.json").write_text(json.dumps({"state": "active"}))
    (state_dir / "history.json").write_text(json.dumps({"applied": ["r1", "r2"]}))
    if world.get("apply_fail"):
        # A careless message that quotes a setting: pc update must not print it.
        print(json.dumps({"state": "blocked", "error": "migration_failed", "message": "failed " + secret_in_settings()}))
        sys.exit(1)
    set_revision(world["heads"][VERSION])
    (state_dir / "maintenance.json").write_text(json.dumps({"state": "complete"}))
    if world.pop("crash_after_migrate", False):
        # Killed after the database migrated but before the service switch finished.
        save()
        os._exit(1)
    return {"state": "ready", "server_ready": True, "backup_ref": str(point) if point else option("--backup-ref")}


def real_controller():
    # The real ServiceController over a file-backed fake native service manager.
    from powercontext.service.adapters.base import decode_metadata, encode_metadata
    from powercontext.service.controller import ServiceController
    from powercontext.service.model import (
        ManagerOwnershipState, ManagerRegistration, ManagerState, NativeRegistration, ProbeResult, ProbeState,
        RegistrationState, ServiceError, ServiceTarget, SupportState,
    )

    root = Path(world["service_root"])
    state_file = root / "manager.json"

    class FileAdapter:
        identifier = "powercontext.test"
        artifact_path = root / "powercontext.test"
        lock_path = root / ".powercontext.test.lock"

        def _load(self):
            return json.loads(state_file.read_text())

        def _save(self, **values):
            current = self._load()
            current.update(values)
            state_file.write_text(json.dumps(current))
            world["core_running"] = current["manager"] == "active"

        def support(self):
            return SupportState.SUPPORTED, "fake"

        platform_support = support

        def inspect(self):
            content = self._load()["content"]
            if content is None:
                return NativeRegistration(RegistrationState.NOT_INSTALLED)
            return NativeRegistration(RegistrationState.INSTALLED, decode_metadata(content), content.encode())

        def loaded_registration(self):
            loaded = self._load()["loaded"]
            if loaded is None:
                return ManagerRegistration(ManagerOwnershipState.NOT_LOADED)
            return ManagerRegistration(ManagerOwnershipState.OWNED, definition=decode_metadata(loaded))

        def render(self, definition):
            return encode_metadata(definition).encode()

        def write(self, content):
            self._save(content=content.decode())

        def restore(self, content):
            self._save(content=content.decode() if content is not None else None)

        def reload(self):
            pass

        enable = disable = resume = reload

        def start(self, *, reload_definition):
            content = self._load()["content"]
            if decode_metadata(content).package_version in world.get("start_fail", []) or state() != "ready":
                raise ServiceError("Core refused to start")
            self._save(manager="active", loaded=content)

        def stop(self):
            self._save(manager="inactive", loaded=None)

        def suspend(self, marker):
            self._save(suspended=True)

        def update_suspended(self):
            self._save(loaded=self._load()["content"])

        def remove(self):
            self._save(content=None)

        def manager_state(self):
            return ManagerState.ACTIVE if self._load()["manager"] == "active" else ManagerState.INACTIVE

        def log_location(self, definition):
            return "fake logs"

        def uninstall_recovery(self, stage):
            return "fake recovery"

    adapter = FileAdapter()

    def probe(endpoint):
        if adapter.manager_state() is ManagerState.ACTIVE:
            return ProbeResult(ProbeState.LIVE, f"{endpoint} status=ok")
        return ProbeResult(ProbeState.UNREACHABLE, "down")

    return ServiceController(
        adapter,
        probe=probe,
        readiness_probe=probe,
        sleep=lambda _seconds: None,
        target=ServiceTarget(sys.executable, VERSION),
    )


def service(command):
    if world.get("real_service"):
        from powercontext.service.model import ServiceError

        controller = real_controller()
        try:
            if command == "install":
                controller.install(env_file=env_file())
            else:
                getattr(controller, command)()
        except ServiceError as error:
            save()
            print(f"PowerContext personal service {command} failed: {error}", file=sys.stderr)
            sys.exit(1)
        save()
        return
    if command == "stop":
        world["core_running"] = False
    elif command == "install":
        if env_file() is None and ambient:
            # The real `service install` refuses to copy shell settings into a registration without a settings file.
            print(f"personal services do not copy shell environment variables: {', '.join(ambient)}", file=sys.stderr)
            sys.exit(2)
        world["core_registered_version"] = VERSION
        world.setdefault("observability_homes", []).append(os.environ.get("POWERCONTEXT_OBSERVABILITY_HOME"))
    elif VERSION in world.get("start_fail", []) or state() != "ready":
        print("Core refused to start", file=sys.stderr)
        sys.exit(1)
    else:
        world["core_running"] = True
    save()


if args == ["--version"]:
    print(VERSION)
elif args[:1] == ["service"]:
    service(args[1])
elif args[:2] == ["server", "db-migrate"]:
    db_migrate(args[2])
else:
    sys.exit(f"unexpected {args}")
"""

FAKE_UV = r"""
import json, os, subprocess, sys
from pathlib import Path

WORLD = Path(os.environ["FAKE_WORLD"])
world = json.loads(WORLD.read_text())
args = sys.argv[1:]
world["uv_log"].append(" ".join(args))
WORLD.write_text(json.dumps(world))


def release(spec):
    return spec.split("==", 1)[1]


if args[:3] == ["tool", "dir", "--bin"]:
    print(world["tool_bin"])
elif args[:2] == ["pip", "compile"]:
    pre = args[args.index("--prerelease") + 1] == "allow"
    requested = Path(next(item for item in args if item.endswith("release.in"))).read_text().strip()
    if "==" in requested:
        chosen = requested.split("==", 1)[1]
        if chosen not in world["published"]:
            print(f"error: no version of powercontext=={chosen}", file=sys.stderr)
            sys.exit(1)
    else:
        chosen = world.get("latest_pre") if pre and world.get("latest_pre") else world["latest"]
    Path(args[args.index("--output-file") + 1]).write_text(f"powercontext=={chosen}\n")
elif args[:2] == ["tool", "run"]:
    version = release(args[args.index("--from") + 1])
    rest = args[args.index("powercontext") + 1 :]
    environment = {**os.environ, "FAKE_PC_VERSION": version}
    sys.exit(subprocess.call([sys.executable, world["fake_pc"], *rest], env=environment))
elif args[:2] == ["tool", "install"]:
    version = release(next(item for item in args if item.startswith("powercontext")))
    if version in world.get("install_fail", []):
        print(f"error: no {version} on https://user:{world['index_secret']}@pypi.example/simple", file=sys.stderr)
        sys.exit(1)
    wrapper = Path(world["tool_bin"]) / "powercontext"
    wrapper.write_text(f'#!/bin/sh\nFAKE_PC_VERSION={version} exec "{sys.executable}" "{world["fake_pc"]}" "$@"\n')
    wrapper.chmod(0o755)
else:
    sys.exit(f"unexpected uv {args}")
"""


@dataclass
class FakeCore:
    """Inspection only; Core's lifecycle goes through the fake ``powercontext service`` commands."""

    world: World
    definition: ServiceDefinition | None = None
    owner: CoreOwner = CoreOwner.CLI

    def inspect(self) -> up_module.CoreSnapshot:
        running = self.world.read()["core_running"]
        return up_module.CoreSnapshot(
            owner=self.owner, running=running, ready=running, endpoint=CORE_URL, definition=self.definition
        )


class FakeGatewayAdapter(gateway_service.SystemdGatewayAdapter):
    """Real unit rendering and files; starting and stopping only flip a flag."""

    def __init__(self, root: Path, log: list[str]) -> None:
        super().__init__(config_home=root)
        self.log = log
        self.running = False

    def support(self) -> tuple[bool, str]:
        return True, "fake"

    def write(self, content: bytes) -> None:
        self.log.append("gateway:write")
        self.artifact_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifact_path.write_bytes(content)

    def remove(self) -> None:
        self.artifact_path.unlink(missing_ok=True)

    def start(self) -> None:
        self.log.append("gateway:start")
        self.running = True

    def stop(self) -> None:
        self.log.append("gateway:stop")
        self.running = False

    def state(self) -> gateway_service.ManagerState:
        return gateway_service.ManagerState.ACTIVE if self.running else gateway_service.ManagerState.INACTIVE


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the stdlib signature.
        del format, args


@dataclass
class World:
    root: Path
    server_url: str
    gateway: FakeGatewayAdapter | None = None
    core: FakeCore | None = None
    gateway_log: list[str] = field(default_factory=list)

    @property
    def world_file(self) -> Path:
        return self.root / "world.json"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def config(self) -> Path:
        return self.root / "config"

    @property
    def tool_bin(self) -> Path:
        return self.root / "toolbin"

    @property
    def database(self) -> Path:
        return self.data / "powercontext.db"

    @property
    def releases(self) -> Path:
        return self.root / "releases"

    def read(self) -> dict[str, Any]:
        return json.loads(self.world_file.read_text())

    def set(self, **values: Any) -> None:
        world = self.read()
        world.update(values)
        self.world_file.write_text(json.dumps(world))

    def log(self) -> list[str]:
        return self.read()["log"]

    def service_calls(self) -> list[str]:
        return [entry for entry in self.log() if ":service " in entry]

    def installed(self) -> str:
        wrapper = (self.tool_bin / "powercontext").read_text()
        return wrapper.split("FAKE_PC_VERSION=", 1)[1].split()[0]

    def revision(self) -> int:
        with sqlite3.connect(self.database) as connection:
            return connection.execute("PRAGMA user_version").fetchone()[0]

    def notes(self) -> list[str]:
        with sqlite3.connect(self.database) as connection:
            return [row[0] for row in connection.execute("SELECT note FROM notes ORDER BY rowid")]

    def registered_gateway(self) -> gateway_service.GatewayDefinition:
        assert self.gateway is not None
        return self.gateway.parse(self.gateway.artifact_path.read_bytes())


def _gateway_script(release: str) -> bytes:
    return f'#!/bin/sh\necho "pc-gateway {release} (abc1234; {TARGET})"\n'.encode()


def publish(
    world: World,
    release: str,
    *,
    manifest: dict[str, Any] | None = None,
    bad_checksum: bool = False,
    existing_databases: str = "supported",
    migration_from: list[str] | None = None,
) -> None:
    """Publish a Release directory: the Gateway archive, its checksum and optionally the release manifest."""

    directory = world.releases / f"powercontext-v{release}"
    directory.mkdir(parents=True, exist_ok=True)
    binary = _gateway_script(release)
    digest = hashlib.sha256(binary).hexdigest()
    inner = json.dumps({"version": release, "target": TARGET, "binary_sha256": digest}).encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content, mode in (("pc-gateway", binary, 0o755), ("manifest.json", inner, 0o644)):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(content), mode
            archive.addfile(info, io.BytesIO(content))
    name = f"powercontext-gateway-{release}-{TARGET}.tar.gz"
    (directory / name).write_bytes(buffer.getvalue())
    checksum = "0" * 64 if bad_checksum else hashlib.sha256(buffer.getvalue()).hexdigest()
    (directory / f"{name}.sha256").write_text(f"{checksum}  {name}\n")
    if manifest is None and migration_from is None and existing_databases == "supported":
        return
    document = manifest or {
        "format": 1,
        "release": release,
        "components": {"gateway": {"artifacts": [{"target": TARGET, "binary_sha256": digest}]}},
        "schema": {"existing_databases": existing_databases, "requires_migration_from": migration_from or []},
    }
    (directory / update_module.MANIFEST_NAME).write_text(json.dumps(document))


@pytest.fixture
def release_server(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    root = tmp_path / "releases"
    root.mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_QuietHandler, directory=str(root)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", root
    finally:
        server.shutdown()
        server.server_close()


def _write_executable(path: Path, script: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{script}")
    path.chmod(0o755)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release_server: tuple[str, Path]) -> World:
    server_url, _root = release_server
    current = World(tmp_path, server_url)
    for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in (gateway_release.DOWNLOAD_URL_ENV, "OPENAI_BASE_URL", "PC_GATEWAY_TARGET_BINDING"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("POWERCONTEXT_CONFIG_DIR", str(current.config))
    monkeypatch.setenv("POWERCONTEXT_HOME", str(current.data))
    monkeypatch.setenv(update_module.RELEASE_DOWNLOAD_URL_ENV, f"{server_url}/powercontext-v{{version}}")
    monkeypatch.setenv("FAKE_WORLD", str(current.world_file))
    fake_bin = tmp_path / "fakebin"
    _write_executable(fake_bin / "uv", FAKE_UV)
    (tmp_path / "fakepc.py").write_text(FAKE_POWERCONTEXT)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    current.data.mkdir()
    current.tool_bin.mkdir()
    current.world_file.write_text(
        json.dumps({
            "log": [],
            "uv_log": [],
            "tool_bin": str(current.tool_bin),
            "fake_pc": str(tmp_path / "fakepc.py"),
            "latest": NEW,
            "published": ["0.9.0", OLD, NEW],
            "heads": {OLD: 1, NEW: 1, "0.9.0": 1},
            "core_running": True,
            "db_kind": "sqlite",
            "db_path": str(current.database),
            "index_secret": INDEX_SECRET,
        })
    )
    (current.tool_bin / "powercontext").write_text(
        f'#!/bin/sh\nFAKE_PC_VERSION={OLD} exec "{sys.executable}" "{tmp_path / "fakepc.py"}" "$@"\n'
    )
    (current.tool_bin / "powercontext").chmod(0o755)
    (current.data / "install.json").write_text(
        json.dumps({
            "format": 1,
            "method": "uv-tool",
            "core": {"python": sys.executable, "tool_bin": str(current.tool_bin), "extras": ["cli", "server"]},
        })
    )
    with sqlite3.connect(current.database) as connection:
        connection.execute("CREATE TABLE notes (note TEXT)")
        connection.execute("INSERT INTO notes VALUES ('before')")
        connection.execute("PRAGMA user_version=1")
    state_dir = current.data / "powercontext.db.pc-migration-state"
    state_dir.mkdir()
    (state_dir / "history.json").write_text('{"applied": ["r1"]}')

    core_env = current.config / "core.env"
    write_protected_file(
        core_env,
        f"POWERCONTEXT_HOME={current.data}\nPOWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nOPENAI_API_KEY={CORE_SECRET}\n".encode(),
    )
    current.core = FakeCore(current)
    current.core.definition = ServiceDefinition(
        ownership=OWNERSHIP_MARKER,
        definition_version=DEFINITION_VERSION,
        package_version=OLD,
        python_executable=sys.executable,
        endpoint=CORE_URL,
        data_dir=str(current.data),
        env_file=read_protected_file(core_env).identity,
    )
    current.gateway = FakeGatewayAdapter(tmp_path / "systemd-home", current.gateway_log)
    _register_gateway(current, OLD)
    current.gateway_log.clear()

    gateway = current.gateway

    def probe(url: str) -> tuple[GatewayState, bool | None, str | None]:
        del url
        return (GatewayState.RUNNING, True, None) if gateway.running else (GatewayState.NOT_RUNNING, None, "down")

    monkeypatch.setattr(update_module, "version", lambda _name: OLD)
    monkeypatch.setattr(update_module, "_platform", lambda: "linux")
    monkeypatch.setattr(update_module, "_interactive", lambda: False)
    monkeypatch.setattr(update_module, "_core_ready", lambda _endpoint: current.read()["core_running"])
    monkeypatch.setattr(update_module, "CORE_READY_TIMEOUT", 0.5)
    monkeypatch.setattr(update_module, "GATEWAY_HEALTH_TIMEOUT", 0.5)
    monkeypatch.setattr(update_module, "GITHUB_RELEASE_URL", f"{server_url}/github/powercontext-v{{version}}")
    monkeypatch.setattr(update_journal, "CONTAINER_MARKERS", ())
    monkeypatch.setattr(up_module, "core_control", lambda: current.core)
    monkeypatch.setattr(up_module, "gateway_service_manager", lambda: gateway_service.GatewayService(gateway))
    monkeypatch.setattr(status, "probe_gateway", probe)
    monkeypatch.setattr(gateway_release, "platform_target", lambda: TARGET)
    # The extras of this development environment are not those of the fake installation.
    monkeypatch.setattr(components, "extras_installed", lambda _extras: False)
    monkeypatch.delenv("POWERCONTEXT_OBSERVABILITY_HOME", raising=False)
    return current


def _core_settings(world: World, content: str, *, name_data: bool = True) -> None:
    """Replace Core's registered settings file; like the ones pc up writes, it names Core's data directory."""

    core_env = world.config / "core.env"
    write_protected_file(
        core_env, (f"POWERCONTEXT_HOME={world.data}\n" if name_data else "").encode() + content.encode()
    )
    assert world.core is not None and world.core.definition is not None
    world.core.definition = dataclasses.replace(world.core.definition, env_file=read_protected_file(core_env).identity)


def _register_gateway(world: World, release: str) -> None:
    assert world.gateway is not None
    binary = world.data / "gateway" / release / "pc-gateway"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(_gateway_script(release))
    binary.chmod(0o755)
    gateway_env = world.config / "gateway.env"
    write_protected_file(
        gateway_env, f"PC_GATEWAY_LISTEN=127.0.0.1:8799\nPC_GATEWAY_UPSTREAM_API_KEY={UPSTREAM_SECRET}\n".encode()
    )
    definition = gateway_service.GatewayDefinition(
        python_executable=sys.executable,
        binary=str(binary),
        binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
        version=release,
        env_file=read_protected_file(gateway_env).identity,
        log_dir=str(world.data / "logs"),
    )
    world.gateway.write(world.gateway.render(definition))
    world.gateway.running = True


def _pc(*arguments: str) -> tuple[int, dict[str, Any]]:
    result = CliRunner().invoke(app, ["update", *arguments, "--json"])
    return result.exit_code, json.loads(result.output)


def _real_service(world: World) -> Path:
    """Drive Core's lifecycle through the real ServiceController with a file-backed fake service manager."""

    from powercontext.service.adapters.base import encode_metadata

    assert world.core is not None and world.core.definition is not None
    root = world.root / "service"
    root.mkdir()
    content = encode_metadata(world.core.definition)
    (root / "manager.json").write_text(
        json.dumps({"content": content, "manager": "active", "loaded": content, "suspended": False})
    )
    world.set(real_service=True, service_root=str(root))
    return root


def _registered_core(root: Path) -> tuple[str, str]:
    from powercontext.service.adapters.base import decode_metadata

    manager = json.loads((root / "manager.json").read_text())
    return decode_metadata(manager["content"]).package_version, manager["manager"]


def _maintenance_phase(root: Path) -> str | None:
    record = root / ".powercontext.test.lock.maintenance.json"
    return json.loads(record.read_text()).get("phase") if record.exists() else None


def _sqlite_migration(world: World) -> None:
    world.set(heads={OLD: 1, NEW: 2})
    publish(world, NEW, migration_from=[OLD])


# --check


def test_check_reports_the_latest_release_and_a_gateway_to_repair(world: World) -> None:
    _register_gateway(world, "0.9.0")
    world.gateway_log.clear()
    publish(world, NEW, migration_from=[])

    code, result = _pc("--check")

    assert code == 0, result
    assert result["action"] == "update_available"
    assert result["target"] == result["latest"] == NEW
    assert result["current"] == {"core": OLD, "gateway": "0.9.0"}
    assert result["gateway_repair"] is True
    assert result["manifest"]["found"] is True
    assert result["db_migrate"] == "not_required"
    assert result["install"]["method"] == "uv-tool"
    # Read-only: nothing was stopped, installed or written.
    assert world.service_calls() == []
    assert world.gateway_log == []
    assert not any(entry.startswith("tool install") for entry in world.read()["uv_log"])


def test_check_says_up_to_date_when_core_and_gateway_are_on_the_latest_release(world: World) -> None:
    world.set(latest=OLD)

    code, result = _pc("--check")

    assert code == 0
    assert result["action"] == "up_to_date"
    assert result["update_available"] is False


def test_pre_releases_are_only_considered_with_pre(world: World) -> None:
    world.set(latest_pre="1.2.0rc1")

    assert _pc("--check")[1]["target"] == NEW
    assert _pc("--check", "--pre")[1]["target"] == "1.2.0rc1"


def test_an_explicit_downgrade_is_refused(world: World) -> None:
    code, result = _pc("--version", "0.9.0", "--yes")

    assert code == 2
    assert "never downgrades" in result["message"]
    # There is no update to go back from, so no rollback command is offered.
    assert "--rollback" not in result["message"]
    assert world.service_calls() == []

    code, check = _pc("--check", "--version", "0.9.0")
    assert code == 2
    assert check["action"] == "blocked"
    assert check["update_available"] is False


def test_a_downgrade_refusal_names_the_update_that_can_be_rolled_back(world: World) -> None:
    publish(world, NEW, migration_from=[])
    code, result = _pc("--yes")
    assert code == 0

    world.set(published=["0.9.0", OLD, NEW])
    code, refused = _pc("--version", "0.9.0", "--yes")

    assert code == 2
    assert f"pc update --rollback {result['update_id']}" in refused["message"]


def test_a_core_newer_than_the_latest_release_is_up_to_date(world: World) -> None:
    world.set(latest="0.9.0")

    code, check = _pc("--check")

    assert code == 0
    assert check["action"] == "up_to_date"
    assert check["update_available"] is False
    assert check["blockers"] == []
    text = CliRunner().invoke(app, ["update", "--check"]).output
    assert "up to date (newer than latest release)" in text
    assert "update available" not in text
    assert "--rollback" not in text

    code, result = _pc("--yes")
    assert code == 0
    assert result["action"] == "up_to_date"
    assert world.service_calls() == []


def test_a_version_missing_from_the_index_is_reported_as_not_found(world: World) -> None:
    code, result = _pc("--check", "--version", "9.9.9")

    assert code == 2
    assert result["action"] == "not_found"
    assert "9.9.9 was not found" in result["message"]

    code, result = _pc("--version", "9.9.9", "--yes")
    assert code == 2
    assert "9.9.9 was not found" in result["message"]
    assert world.service_calls() == []


def test_a_new_only_release_is_refused_over_existing_data(world: World) -> None:
    publish(world, NEW, existing_databases="new_only")

    code, check = _pc("--check")
    assert code == 2
    assert check["action"] == "blocked"
    assert any("new databases only" in blocker for blocker in check["blockers"])

    code, result = _pc("--yes", "--accept-db-migrate")
    assert code == 2
    assert "new databases only" in result["message"]
    assert world.service_calls() == []
    assert world.installed() == OLD


@pytest.mark.parametrize(
    ("method", "command"),
    [
        ("homebrew", "brew upgrade powercontext"),
        ("desktop", "PowerContext Desktop"),
        ("container", "PC_VERSION="),
        ("source", "git pull && uv sync"),
    ],
)
def test_installs_pc_does_not_manage_only_get_their_own_command(world: World, method: str, command: str) -> None:
    (world.data / "install.json").write_text(json.dumps({"format": 1, "method": method}))

    code, check = _pc("--check")
    assert code == 0
    assert check["install"]["method"] == method
    assert any(command in notice for notice in check["notices"])
    first = CliRunner().invoke(app, ["update", "--check"]).output.splitlines()[0]
    assert f"pc update does not manage this {method} install" in first

    code, result = _pc("--yes")
    assert code == 2
    assert result["action"] == "manual"
    assert command in result["message"]
    assert world.service_calls() == []
    assert world.installed() == OLD
    # Refused before any lock file was created.
    assert not (world.config / "update.lock").exists()
    assert not (world.config / "pc-up.lock").exists()


def test_install_methods_are_inferred_from_where_powercontext_lives(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (world.data / "install.json").unlink()
    assert (
        update_journal.detect_installation(prefix="/opt/homebrew/Cellar/powercontext/1.0/libexec").method == "homebrew"
    )
    desktop = "/Users/x/Library/Application Support/PowerContextManaged/programs/1.0"
    assert update_journal.detect_installation(prefix=desktop).method == "desktop"
    tool = tmp_path / "uv-tools" / "powercontext"
    tool.mkdir(parents=True)
    (tool / "uv-receipt.toml").write_text(
        '[tool]\nrequirements = [{ name = "powercontext", extras = ["cli"] }]\n'
        f'entrypoints = [{{ name = "pc", install-path = "{world.tool_bin}/pc" }}]\n'
    )
    inferred = update_journal.detect_installation(prefix=str(tool))
    assert (inferred.method, inferred.extras, inferred.tool_bin) == ("uv-tool", ("cli",), world.tool_bin)
    marker = tmp_path / ".dockerenv"
    marker.touch()
    monkeypatch.setattr(update_journal, "CONTAINER_MARKERS", (marker,))
    assert update_journal.detect_installation(prefix=str(tool)).method == "container"


def test_native_windows_checks_but_only_explains_the_update(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update_module, "_platform", lambda: "win32")

    code, check = _pc("--check")
    assert code == 0
    assert check["current"]["gateway"] is None
    assert any("uv tool install --force" in notice for notice in check["notices"])

    code, result = _pc("--yes")
    assert code == 2
    assert "uv tool install --force" in result["message"]
    assert "Gateway" in result["message"]
    assert world.service_calls() == []


# Updates without a migration


def test_an_update_without_migration_moves_core_and_gateway_to_one_release(world: World) -> None:
    publish(world, NEW, migration_from=[])

    code, result = _pc("--yes")

    assert code == 0, result
    assert result["action"] == "updated"
    assert world.installed() == NEW
    registered = world.registered_gateway()
    assert registered.version == NEW
    assert registered.binary == str(world.data / "gateway" / NEW / "pc-gateway")
    assert world.gateway is not None and world.gateway.running is True
    assert world.read()["core_running"] is True
    # The old release stops Core; the new one (after the swap) registers and starts it.
    env = world.config / "core.env"
    assert world.service_calls() == [
        f"{OLD}:service stop",
        f"{NEW}:service install --env-file {env}",
        f"{NEW}:service start",
    ]
    assert f"{NEW}:server db-migrate plan --env-file {world.config / 'core.env'}" in world.log()
    assert world.revision() == 1
    snapshot = Path(result["update"]["snapshot"])
    assert (snapshot / "pc-gateway.prev").read_bytes() == _gateway_script(OLD)
    assert stat.S_IMODE((snapshot / "core.env").stat().st_mode) == 0o600
    journal_file = world.data / "updates" / result["update_id"] / "journal.json"
    assert stat.S_IMODE(journal_file.stat().st_mode) == 0o600
    assert json.loads(journal_file.read_text())["status"] == "completed"
    state = json.loads((world.config / "state.json").read_text())
    assert state["up"]["gateway"]["version"] == NEW


def test_a_gateway_archive_with_a_wrong_checksum_is_refused_before_anything_stops(world: World) -> None:
    publish(world, NEW, bad_checksum=True)

    code, result = _pc("--yes")

    assert code == 1
    assert "SHA-256" in result["message"]
    assert world.service_calls() == []
    assert world.gateway_log == []
    assert world.installed() == OLD
    assert not (world.data / "gateway" / NEW).exists()


def test_a_failed_package_swap_puts_the_old_release_back_and_restarts_it(world: World) -> None:
    publish(world, NEW, migration_from=[])
    world.set(install_fail=[NEW])
    old_unit = world.gateway.artifact_path.read_bytes() if world.gateway else b""

    code, result = _pc("--yes")

    assert code == 1
    assert result["action"] == "rolled_back"
    assert world.installed() == OLD
    assert world.gateway is not None and world.gateway.artifact_path.read_bytes() == old_unit
    assert world.gateway.running is True
    assert world.read()["core_running"] is True
    assert world.service_calls()[-1] == f"{OLD}:service start"
    assert result["update"]["status"] == "rolled_back"


# Updates with a migration


def test_without_a_terminal_a_migration_needs_accept_db_migrate_and_nothing_stops(world: World) -> None:
    _sqlite_migration(world)

    code, result = _pc("--yes")

    assert code == 2
    assert "--accept-db-migrate" in result["message"]
    assert world.service_calls() == []
    assert world.gateway_log == []


def test_an_unexpected_migration_found_after_stopping_brings_the_old_services_back(world: World) -> None:
    # The manifest says no migration from 1.0.0, but the stopped database disagrees.
    world.set(heads={OLD: 1, NEW: 2})
    publish(world, NEW, migration_from=[])

    code, result = _pc("--yes")

    assert code == 1
    assert result["action"] == "aborted"
    assert "not confirmed" in result["message"]
    assert world.installed() == OLD
    assert world.revision() == 1
    assert world.read()["core_running"] is True
    assert world.gateway is not None and world.gateway.running is True
    assert not any("db-migrate apply" in entry for entry in world.log())


def test_a_database_that_needs_recovery_stops_the_update(world: World) -> None:
    publish(world, NEW, migration_from=[])
    (world.data / "powercontext.db.pc-migration-state" / "maintenance.json").write_text('{"state": "active"}')
    world.set(heads={OLD: 1, NEW: 1})

    code, result = _pc("--yes", "--accept-db-migrate")

    assert code == 1
    assert "recovery_required" in result["message"]
    assert any("db-migrate status" in step for step in result["recovery"])
    assert world.installed() == OLD


def test_an_sqlite_migration_backs_up_then_migrates_and_can_be_rolled_back(world: World) -> None:
    _sqlite_migration(world)

    code, result = _pc("--yes", "--accept-db-migrate")

    assert code == 0, result
    assert world.revision() == 2
    assert world.notes() == ["before", "migrated"]
    apply = next(entry for entry in world.log() if "db-migrate apply" in entry)
    assert apply.startswith(f"{NEW}:") and "--backup auto" in apply and "--manage-service" in apply
    assert (world.data / "powercontext.db.pc-migration-backups" / "rp-1.sqlite3").is_file()
    snapshot = Path(result["update"]["snapshot"])
    assert (snapshot / "database" / "powercontext.db.pc-migration-state" / "history.json").is_file()
    assert result["update"]["database"]["recovery_point"].endswith("rp-1.sqlite3")
    update_id = result["update_id"]

    code, rolled = _pc("--rollback", update_id, "--yes")

    assert code == 0, rolled
    assert rolled["action"] == "rolled_back"
    assert world.installed() == OLD
    assert world.revision() == 1
    assert world.notes() == ["before"]
    assert f"{OLD}:server db-migrate verify --env-file {world.config / 'core.env'}" in world.log()
    assert world.registered_gateway().version == OLD
    assert world.read()["core_running"] is True
    # The migrated files were renamed, not deleted.
    assert list(world.data.glob(f"powercontext.db.pc-update-{update_id}.replaced*"))
    assert not (world.data / "powercontext.db.pc-migration-state" / "maintenance.json").exists()


def test_a_failed_apply_starts_nothing_restores_nothing_and_offers_two_ways_on(world: World) -> None:
    _sqlite_migration(world)
    world.set(apply_fail=True)

    code, result = _pc("--yes", "--accept-db-migrate")

    assert code == 1
    assert result["action"] == "migration_failed"
    update_id = result["update_id"]
    assert any("pc update --resume" in step for step in result["recovery"])
    assert any(f"pc update --rollback {update_id}" in step for step in result["recovery"])
    assert world.read()["core_running"] is False
    assert world.gateway is not None and world.gateway.running is False
    assert world.installed() == NEW
    assert result["update"]["status"] == "migration_failed"
    assert CORE_SECRET not in json.dumps(result)
    # A second plain update refuses while this one is unfinished.
    assert "--resume" in _pc("--yes", "--accept-db-migrate")[1]["message"]

    code, rolled = _pc("--rollback", update_id, "--yes")

    assert code == 0, rolled
    assert world.installed() == OLD
    assert world.revision() == 1
    assert world.read()["core_running"] is True
    assert world.gateway.running is True


def test_resume_retries_a_failed_migration_forward(world: World) -> None:
    _sqlite_migration(world)
    world.set(apply_fail=True)
    assert _pc("--yes", "--accept-db-migrate")[0] == 1
    world.set(apply_fail=False)

    code, result = _pc("--resume", "--yes")

    assert code == 0, result
    assert result["action"] == "updated"
    assert world.revision() == 2
    assert world.read()["core_running"] is True
    assert world.gateway is not None and world.gateway.running is True


def test_seekdb_is_copied_cold_and_handed_to_db_migrate_as_a_manual_backup(world: World) -> None:
    seekdb = world.data / "seekdb"
    (seekdb / "sst").mkdir(parents=True)
    (seekdb / "revision").write_text("1")
    (world.data / "seekdb.pc-migration-state").mkdir()
    (world.data / "seekdb.pc-migration-state" / "history.json").write_text('{"applied": ["r1"]}')
    (seekdb / "sst" / "000001.sst").write_bytes(b"x" * 4096)
    _core_settings(world, f"POWERCONTEXT_SERVER_DATABASE_KIND=seekdb\nOPENAI_API_KEY={CORE_SECRET}\n")
    world.set(db_kind="seekdb", db_path=str(seekdb), heads={OLD: 1, NEW: 2})
    publish(world, NEW, migration_from=[OLD])

    code, result = _pc("--yes", "--accept-db-migrate")

    assert code == 0, result
    snapshot = Path(result["update"]["snapshot"])
    copy = snapshot / "database" / "seekdb"
    assert (copy / "sst" / "000001.sst").read_bytes() == b"x" * 4096
    assert (copy / "revision").read_text() == "1"
    apply = next(entry for entry in world.log() if "db-migrate apply" in entry)
    assert "--backup manual" in apply and "--backup-confirmed" in apply
    assert f"--backup-ref {copy}" in apply
    assert (seekdb / "revision").read_text() == "2"


def test_oceanbase_only_gets_the_dba_steps(world: World) -> None:
    _core_settings(
        world,
        "POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase\n"
        "POWERCONTEXT_SERVER_DATABASE_URL=mysql+pymysql://pc:ob-secret-pw-1357@ob.example:2881/pc\n",
    )
    publish(world, NEW, migration_from=[OLD])

    code, result = _pc("--yes", "--accept-db-migrate")

    assert code == 2
    assert result["action"] == "manual_migration"
    assert any("db-migrate plan" in step for step in result["recovery"])
    assert world.service_calls() == []
    assert world.installed() == OLD
    assert "ob-secret-pw-1357" not in json.dumps(result)


def test_no_secret_reaches_the_output_or_the_journal(world: World) -> None:
    _sqlite_migration(world)
    world.set(apply_fail=True)
    index = f"https://user:{INDEX_SECRET}@pypi.example/simple"

    result = CliRunner().invoke(app, ["update", "--yes", "--accept-db-migrate", "--index-url", index])

    assert result.exit_code == 1
    journals = "".join(path.read_text() for path in (world.data / "updates").glob("*/journal.json"))
    for secret in (CORE_SECRET, UPSTREAM_SECRET, INDEX_SECRET):
        assert secret not in result.output
        assert secret not in journals
    assert "--rollback" in result.output

    world.set(install_fail=[OLD])
    update_id = next((world.data / "updates").glob("*/journal.json")).parent.name
    rolled = CliRunner().invoke(app, ["update", "--rollback", update_id, "--yes", "--index-url", index, "--json"])
    assert rolled.exit_code == 1
    for secret in (CORE_SECRET, UPSTREAM_SECRET, INDEX_SECRET):
        assert secret not in rolled.output


def test_prune_keeps_the_latest_completed_snapshot(world: World) -> None:
    publish(world, NEW, migration_from=[])
    code, result = _pc("--yes")
    assert code == 0

    code, pruned = _pc("--prune")

    assert code == 0
    assert pruned["removed"] == []
    assert (world.data / "updates" / result["update_id"]).is_dir()


def test_a_running_update_blocks_another(world: World) -> None:
    from powercontext.cli.pc import profiles

    with profiles.exclusive_lock(update_journal.update_lock_path()):
        code, result = _pc("--yes")

    assert code == 2
    assert "another `pc update`" in result["message"]


def test_one_confirmation_shows_the_migration_backup_and_rollback_before_anything_stops(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sqlite_migration(world)
    monkeypatch.setattr(update_module, "_interactive", lambda: True)

    result = CliRunner().invoke(app, ["update"], input="n\n")

    assert result.exit_code == 2
    page = result.output
    assert f"PowerContext {OLD} -> {NEW} (Core and pc-gateway together)" in page
    assert "db-migrate REQUIRED" in page
    assert "--backup auto" in page and "powercontext.db.pc-migration-state" in page
    assert "pc update --rollback " in page
    assert page.count("Continue?") == 1
    assert world.service_calls() == []
    assert world.gateway_log == []


# Rollback against the real ServiceController


@pytest.mark.parametrize(
    ("failure", "status", "phase"),
    [({"apply_fail": True}, "migration_failed", "stopped"), ({"start_fail": [NEW]}, "start_failed", "database_ready")],
)
def test_rollback_switches_the_real_core_service_back_after_a_failed_migrated_update(
    world: World, failure: dict[str, Any], status: str, phase: str
) -> None:
    root = _real_service(world)
    _sqlite_migration(world)
    world.set(**failure)

    code, result = _pc("--yes", "--accept-db-migrate")

    assert code == 1
    assert result["action"] == status
    # db-migrate's maintenance record is what makes a plain `service install` refuse.
    assert _maintenance_phase(root) == phase
    world.set(apply_fail=False, start_fail=[])

    code, rolled = _pc("--rollback", result["update_id"], "--yes")

    assert code == 0, rolled
    assert _registered_core(root) == (OLD, "active")
    assert _maintenance_phase(root) is None
    assert world.installed() == OLD
    assert world.revision() == 1
    assert world.notes() == ["before"]
    switch = [entry for entry in world.log() if entry.startswith(f"{OLD}:server db-migrate apply")]
    assert switch and "--manage-service" in switch[-1]


def test_resume_finishes_the_service_switch_of_an_apply_killed_after_migrating(world: World) -> None:
    root = _real_service(world)
    _sqlite_migration(world)
    world.set(crash_after_migrate=True)

    code, result = _pc("--yes", "--accept-db-migrate")

    assert code == 1
    assert result["action"] == "migration_failed"
    assert world.revision() == 2
    assert _maintenance_phase(root) == "stopped"

    code, resumed = _pc("--resume", "--yes")

    assert code == 0, resumed
    assert _registered_core(root) == (NEW, "active")
    assert _maintenance_phase(root) is None


def _copy_in_place(path: Path) -> None:
    """Put an identical copy (a new inode) where ``path`` was."""

    original = path.with_name(f"{path.name}.original")
    path.rename(original)
    shutil.copy2(original, path)
    path.chmod(0o600)
    assert read_protected_file(path).content == read_protected_file(original).content


def test_a_migrated_rollback_without_core_settings_file_is_refused_before_anything_stops(world: World) -> None:
    root = _real_service(world)
    _sqlite_migration(world)
    code, result = _pc("--yes", "--accept-db-migrate")
    assert code == 0, result
    env = world.config / "core.env"
    moved = env.with_name("core.env.moved")
    env.rename(moved)

    code, refused = _pc("--rollback", result["update_id"], "--yes")

    assert code == 2, refused
    assert refused["action"] == "refused"
    assert str(env) in refused["message"]
    assert world.installed() == NEW
    assert world.revision() == 2
    assert _registered_core(root) == (NEW, "active")

    moved.rename(env)
    code, rolled = _pc("--rollback", result["update_id"], "--yes")

    assert code == 0, rolled
    assert rolled["action"] == "rolled_back"
    assert _registered_core(root) == (OLD, "active")
    assert world.installed() == OLD
    assert world.revision() == 1


def test_a_migrated_rollback_refuses_a_copy_of_core_settings_file_before_anything_stops(world: World) -> None:
    # Core's registration pins the exact file, so db-migrate --manage-service would refuse the copy halfway through.
    root = _real_service(world)
    _sqlite_migration(world)
    code, result = _pc("--yes", "--accept-db-migrate")
    assert code == 0, result
    _copy_in_place(world.config / "core.env")

    code, refused = _pc("--rollback", result["update_id"], "--yes")

    assert code == 2, refused
    assert refused["action"] == "refused"
    assert world.installed() == NEW
    assert world.revision() == 2
    assert _registered_core(root) == (NEW, "active")


def test_an_unmigrated_rollback_only_needs_core_settings_file_to_be_readable(world: World) -> None:
    publish(world, NEW, migration_from=[])
    code, result = _pc("--yes")
    assert code == 0, result
    env = world.config / "core.env"
    saved = env.with_name("core.env.saved")
    env.rename(saved)

    code, refused = _pc("--rollback", result["update_id"], "--yes")

    assert code == 2, refused
    assert refused["action"] == "refused"
    assert world.installed() == NEW
    assert world.read()["core_running"] is True

    # Without a migration Core is registered afresh, so a readable copy (a new inode) is enough.
    shutil.copy2(saved, env)
    env.chmod(0o600)
    code, rolled = _pc("--rollback", result["update_id"], "--yes")

    assert code == 0, rolled
    assert rolled["action"] == "rolled_back"
    assert world.installed() == OLD
    assert f"{OLD}:service install --env-file {env}" in world.service_calls()


def test_rollback_imports_what_it_needs_before_the_old_package_is_put_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sqlite_migration(world)
    code, result = _pc("--yes", "--accept-db-migrate")
    assert code == 0, result
    seen: list[bool] = []
    original = update_module.Tools.install

    def install(self: update_module.Tools, release: str, *, offline: bool = False) -> Any:
        seen.append("powercontext.service.probe" in sys.modules)
        return original(self, release, offline=offline)

    monkeypatch.delitem(sys.modules, "powercontext.service.probe", raising=False)
    monkeypatch.setattr(update_module.Tools, "install", install)

    assert _pc("--rollback", result["update_id"], "--yes")[0] == 0
    assert seen and all(seen)


def test_undoing_an_update_imports_what_it_needs_before_reinstalling(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The new release installs but does not start, so the old one is installed again.
    publish(world, NEW, migration_from=[])
    world.set(start_fail=[NEW])
    seen: list[bool] = []
    original = update_module.Tools.install

    def install(self: update_module.Tools, release: str, *, offline: bool = False) -> Any:
        if release == OLD:
            seen.append("powercontext.service.probe" in sys.modules)
        completed = original(self, release, offline=offline)
        if release == NEW:
            # Anything imported from now on would come from the replaced package.
            sys.modules.pop("powercontext.service.probe", None)
        return completed

    monkeypatch.setattr(update_module.Tools, "install", install)
    monkeypatch.setitem(
        sys.modules, "powercontext.service.probe", importlib.import_module("powercontext.service.probe")
    )

    code, result = _pc("--yes")

    assert code == 1
    assert result["action"] == "rolled_back"
    assert world.installed() == OLD
    assert seen and all(seen)


def test_a_recovery_point_that_no_longer_matches_its_checksum_is_not_restored(world: World) -> None:
    _sqlite_migration(world)
    code, result = _pc("--yes", "--accept-db-migrate")
    assert code == 0
    point = world.data / "powercontext.db.pc-migration-backups" / "rp-1.sqlite3"
    with sqlite3.connect(point) as connection:
        connection.execute("INSERT INTO notes VALUES ('tampered')")
    calls = len(world.service_calls())

    code, rolled = _pc("--rollback", result["update_id"], "--yes")

    assert code == 2
    assert "checksum" in rolled["message"]
    assert len(world.service_calls()) == calls
    assert world.revision() == 2
    assert world.installed() == NEW


def test_a_rerun_rollback_keeps_the_database_it_already_restored(world: World) -> None:
    _sqlite_migration(world)
    code, result = _pc("--yes", "--accept-db-migrate")
    assert code == 0
    update_id = result["update_id"]
    world.set(install_fail=[OLD])

    code, failed = _pc("--rollback", update_id, "--yes")
    assert code == 1
    assert failed["action"] == "rollback_failed"
    assert failed["update"]["database"]["restored"] is True
    assert update_id in _pc("--check")[1]["rollback_available"]
    world.set(install_fail=[])

    code, rolled = _pc("--rollback", update_id, "--yes")

    assert code == 0, rolled
    assert world.revision() == 1
    assert len(list(world.data.glob(f"powercontext.db.pc-update-{update_id}.replaced*"))) == 1


def test_secrets_inside_json_settings_are_masked() -> None:
    redact = update_module.Redactor()
    redact.add_environment({
        "POWERCONTEXT_SERVER_DATABASE": json.dumps({"kind": "oceanbase", "password": "ob-json-secret-42"}),
        "POWERCONTEXT_SERVER_PROVIDERS": json.dumps([{"name": "x", "api_key": "sk-json-key-77"}]),
    })

    assert redact("failed: ob-json-secret-42 / sk-json-key-77") == "failed: *** / ***"


# Regressions


def _journal(world: World, update_id: str) -> dict[str, Any]:
    return json.loads((world.data / "updates" / update_id / "journal.json").read_text())


def test_a_rollback_after_an_sqlite_backup_failure_puts_the_old_release_back(world: World) -> None:
    root = _real_service(world)
    _sqlite_migration(world)
    world.set(backup_fail=True)

    code, result = _pc("--yes", "--accept-db-migrate")

    assert code == 1
    assert result["action"] == "migration_failed"
    assert result["update"]["database"]["recovery_point"] is None
    assert result["update"]["database"]["pre_migration_digest"]
    assert _maintenance_phase(root) == "stopped"
    world.set(backup_fail=False)

    code, rolled = _pc("--rollback", result["update_id"], "--yes")

    assert code == 0, rolled
    assert rolled["action"] == "rolled_back"
    assert world.installed() == OLD
    assert _registered_core(root) == (OLD, "active")
    assert _maintenance_phase(root) is None
    assert world.revision() == 1
    assert world.notes() == ["before"]
    # db-migrate's half-written evidence was set aside with the rest of its records.
    assert not (world.data / "powercontext.db.pc-migration-state" / "maintenance.json").exists()
    assert world.gateway is not None and world.gateway.running is True


@pytest.mark.parametrize("change", ["database", "evidence"])
def test_a_rollback_without_a_recovery_point_is_refused_once_the_database_may_have_changed(
    world: World, change: str
) -> None:
    _real_service(world)
    _sqlite_migration(world)
    world.set(backup_fail=True)
    code, result = _pc("--yes", "--accept-db-migrate")
    assert code == 1
    if change == "database":
        with sqlite3.connect(world.database) as connection:
            connection.execute("INSERT INTO notes VALUES ('written later')")
    else:
        (world.data / "powercontext.db.pc-migration-state" / "maintenance.json").write_text('{"state": "active"}')

    code, refused = _pc("--rollback", result["update_id"], "--yes")

    assert code == 2, refused
    assert "recovery point" in refused["message"]
    assert world.installed() == NEW


def test_extras_that_pc_up_installed_are_kept_through_the_update_and_the_rollback(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed = {components.SEEKDB_EXTRAS, components.KNOWLEDGE_BASE_EXTRAS}
    monkeypatch.setattr(components, "extras_installed", lambda extras: tuple(extras) in installed)
    publish(world, NEW, migration_from=[])
    requirement = "powercontext[cli,knowledge-base,knowledge-base-formats,seekdb,server]"

    code, result = _pc("--yes")

    assert code == 0, result
    uv = world.read()["uv_log"]
    isolated = [entry for entry in uv if entry.startswith("tool run --isolated")]
    assert isolated and all(f"--from {requirement}=={NEW}" in entry for entry in isolated)
    assert any("server db-migrate plan" in entry for entry in isolated)
    assert any(entry.startswith("tool install") and f"{requirement}=={NEW}" in entry for entry in uv)
    assert _journal(world, result["update_id"])["extras"] == [
        "cli",
        "knowledge-base",
        "knowledge-base-formats",
        "seekdb",
        "server",
    ]

    code, rolled = _pc("--rollback", result["update_id"], "--yes")

    assert code == 0, rolled
    assert any(
        entry.startswith("tool install") and f"{requirement}=={OLD}" in entry for entry in world.read()["uv_log"]
    )


def test_a_seekdb_core_and_an_installed_plugin_name_their_extras(world: World) -> None:
    seekdb = world.data / "seekdb"
    seekdb.mkdir()
    (seekdb / "revision").write_text("1")
    _core_settings(world, "POWERCONTEXT_SERVER_DATABASE_KIND=seekdb\n")
    plugin = world.data / "plugins" / "knowledge-base" / "plugin.py"
    plugin.parent.mkdir(parents=True)
    plugin.write_text("")

    code, result = _pc("--check")

    assert code == 0, result
    assert result["install"]["extras"] == ["cli", "knowledge-base", "knowledge-base-formats", "seekdb", "server"]


@pytest.fixture
def without_settings_file(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    """A Core registered without ``--env-file``, run from a directory that holds an unrelated ``.env``."""

    assert world.core is not None and world.core.definition is not None
    world.core.definition = dataclasses.replace(world.core.definition, env_file=None)
    # Registered without a settings file, Core keeps its data in the platform's default directory.
    monkeypatch.setattr(core_paths, "user_data_path", lambda *_args, **_kwargs: world.data)
    elsewhere = tmp_path / "project"
    elsewhere.mkdir()
    (elsewhere / ".env").write_text("POWERCONTEXT_SERVER_DATABASE_KIND=seekdb\n")
    monkeypatch.chdir(elsewhere)
    return world


@pytest.mark.parametrize("migration", [False, True])
def test_a_core_without_a_settings_file_is_updated_and_rolled_back_without_env_file(
    without_settings_file: World, migration: bool
) -> None:
    world = without_settings_file
    if migration:
        _sqlite_migration(world)
    else:
        publish(world, NEW, migration_from=[])

    code, result = _pc("--yes", "--accept-db-migrate")

    assert code == 0, result
    assert world.revision() == (2 if migration else 1)
    code, rolled = _pc("--rollback", result["update_id"], "--yes")

    assert code == 0, rolled
    assert world.installed() == OLD
    assert world.revision() == 1
    log = world.log()
    assert not any("--env-file" in entry for entry in log)
    if migration:
        assert any(entry.startswith(f"{NEW}:server db-migrate apply") for entry in log)
        assert any(entry.startswith(f"{OLD}:server db-migrate verify") for entry in log)
    else:
        assert f"{NEW}:service install" in log
        assert f"{OLD}:service install" in log


def test_a_core_without_a_settings_file_is_put_back_after_a_failed_start(without_settings_file: World) -> None:
    world = without_settings_file
    publish(world, NEW, migration_from=[])
    world.set(start_fail=[NEW])

    code, result = _pc("--yes")

    assert code == 1
    assert result["action"] == "rolled_back"
    assert world.installed() == OLD
    assert f"{OLD}:service install" in world.log()
    assert not any("--env-file" in entry for entry in world.log())


@pytest.mark.parametrize("target", ["file", "read_only"])
def test_an_unusable_snapshot_directory_brings_the_old_services_back(world: World, tmp_path: Path, target: str) -> None:
    publish(world, NEW, migration_from=[])
    place = tmp_path / "snapshots"
    if target == "file":
        place.write_text("not a directory")
    else:
        place.mkdir(mode=0o500)

    try:
        code, result = _pc("--yes", "--snapshot-dir", str(place))
    finally:
        place.chmod(0o700)

    assert code == 1, result
    assert result["action"] == "aborted"
    assert world.installed() == OLD
    assert world.read()["core_running"] is True
    assert world.gateway is not None and world.gateway.running is True
    assert _journal(world, result["update_id"])["status"] == "aborted"


@pytest.mark.parametrize(
    ("failure", "status"), [({"apply_fail": True}, "migration_failed"), ({"start_fail": [NEW]}, "start_failed")]
)
def test_an_unfinished_update_is_reported_even_when_the_new_release_is_already_installed(
    world: World, monkeypatch: pytest.MonkeyPatch, failure: dict[str, Any], status: str
) -> None:
    _sqlite_migration(world)
    world.set(**failure)
    code, result = _pc("--yes", "--accept-db-migrate")
    assert code == 1
    assert result["action"] == status
    # The next pc is the newly installed release, next to a Gateway already on it.
    monkeypatch.setattr(update_module, "version", lambda _name: NEW)

    code, refused = _pc("--yes")

    assert code == 2, refused
    assert refused["action"] == "refused"
    assert refused["update_id"] == result["update_id"]
    assert "pc update --resume" in refused["message"]
    assert f"pc update --rollback {result['update_id']}" in refused["message"]


def test_json_output_stays_valid_when_a_key_is_a_json_literal(world: World) -> None:
    _core_settings(world, "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nOPENAI_API_KEY=true\n")

    code, result = _pc("--check")

    assert code == 0
    assert result["ok"] is True


def test_json_output_hides_a_key_with_quotes_backslashes_and_non_ascii_characters(
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = 's"e\\c密-0123'  # noqa: S105 - a fake key the test looks for.
    redact = update_module.Redactor()
    redact.add_environment({"OPENAI_API_KEY": secret})
    report = update_module.Report("failed", update_module.ExitCode.FAILED, message=f"the API said {secret}")

    with pytest.raises(typer.Exit):
        update_module._emit(report, json_output=True, redact=redact)

    output = capsys.readouterr().out
    assert json.loads(output)["message"] == "the API said ***"
    assert json.loads(output)["ok"] is False
    assert secret not in output
    assert json.dumps(secret)[1:-1] not in output


@pytest.fixture
def observed(world: World) -> str:
    home = str(world.root / "custom-obs")
    assert world.core is not None and world.core.definition is not None
    world.core.definition = dataclasses.replace(world.core.definition, observability_home=home)
    return home


def test_an_update_registers_core_again_with_its_observability_profile(world: World, observed: str) -> None:
    publish(world, NEW, migration_from=[])

    code, result = _pc("--yes")

    assert code == 0, result
    assert f"{NEW}:service install --env-file {world.config / 'core.env'} --observability" in world.log()
    assert world.read()["observability_homes"] == [observed]
    assert _journal(world, result["update_id"])["core_observability_home"] == observed

    code, rolled = _pc("--rollback", result["update_id"], "--yes")

    assert code == 0, rolled
    assert f"{OLD}:service install --env-file {world.config / 'core.env'} --observability" in world.log()
    assert world.read()["observability_homes"] == [observed, observed]


def test_putting_the_old_release_back_keeps_the_observability_profile(world: World, observed: str) -> None:
    publish(world, NEW, migration_from=[])
    world.set(start_fail=[NEW])

    code, result = _pc("--yes")

    assert code == 1
    assert result["action"] == "rolled_back"
    assert f"{OLD}:service install --env-file {world.config / 'core.env'} --observability" in world.log()
    assert world.read()["observability_homes"] == [observed, observed]


def test_a_core_without_observability_is_registered_without_it(world: World) -> None:
    publish(world, NEW, migration_from=[])

    code, result = _pc("--yes")

    assert code == 0, result
    assert not any("--observability" in entry for entry in world.log())
    assert world.read()["observability_homes"] == [None]


# Core's commands see only Core's registered configuration


def test_core_commands_use_the_registered_data_directory_whatever_the_shell_names(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Settings that do not name a directory: Core's service keeps its data in the platform's default one.
    _core_settings(world, "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\n", name_data=False)
    monkeypatch.setattr(core_paths, "user_data_path", lambda *_args, **_kwargs: world.data)
    shell_home = tmp_path / "shell-home"
    shell_home.mkdir()
    shutil.copy2(world.data / "install.json", shell_home / "install.json")
    monkeypatch.setenv("POWERCONTEXT_HOME", str(shell_home))
    _sqlite_migration(world)

    code, result = _pc("--yes", "--accept-db-migrate")

    assert code == 0, result
    # The final check found the migration the registered database needs, and it ran there.
    assert world.revision() == 2
    assert not (shell_home / "powercontext.db").exists()
    assert all(names == [] for names in world.read()["ambient"])


def test_a_core_registered_with_data_its_settings_do_not_name_is_refused_before_anything_stops(
    world: World, tmp_path: Path
) -> None:
    # Registering Core again during the update would move it to the directory its settings name.
    named = tmp_path / "named-data"
    named.mkdir()
    _core_settings(world, f"POWERCONTEXT_HOME={named}\nPOWERCONTEXT_SERVER_DATABASE_KIND=sqlite\n", name_data=False)
    publish(world, NEW, migration_from=[])

    code, check = _pc("--check")

    assert code == 2, check
    assert check["action"] == "blocked"

    code, result = _pc("--yes")

    assert code == 2, result
    assert str(world.data) in result["message"]
    assert str(named) in result["message"]
    assert "powercontext service install" in result["message"]
    assert world.service_calls() == []
    assert world.installed() == OLD
    assert world.read()["core_running"] is True


def test_a_registered_data_directory_reached_through_a_symlink_is_the_one_the_settings_name(
    world: World, tmp_path: Path
) -> None:
    link = tmp_path / "data-link"
    link.symlink_to(world.data, target_is_directory=True)
    assert world.core is not None and world.core.definition is not None
    world.core.definition = dataclasses.replace(world.core.definition, data_dir=str(link))
    publish(world, NEW, migration_from=[])

    code, check = _pc("--check")

    assert code == 0, check
    assert check["blockers"] == []


def test_shell_server_settings_do_not_reach_a_core_registered_without_a_settings_file(
    without_settings_file: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Client examples export this variable; `service install` without a settings file would refuse it.
    world = without_settings_file
    monkeypatch.setenv("POWERCONTEXT_SERVER_URL", CORE_URL)
    publish(world, NEW, migration_from=[])

    code, result = _pc("--yes")

    assert code == 0, result
    code, rolled = _pc("--rollback", result["update_id"], "--yes")

    assert code == 0, rolled
    assert world.installed() == OLD
    log = world.log()
    assert f"{NEW}:service install" in log
    assert f"{OLD}:service install" in log
    assert all(names == [] for names in world.read()["ambient"])


def test_an_update_interrupted_while_going_back_is_finished_only_by_rollback(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish(world, NEW, migration_from=[])
    world.set(start_fail=[NEW])
    start_services = update_module._start_services

    def interrupted(context: Any) -> bool:
        raise RuntimeError("interrupted")

    monkeypatch.setattr(update_module, "_start_services", interrupted)
    CliRunner().invoke(app, ["update", "--yes", "--json"])
    monkeypatch.setattr(update_module, "_start_services", start_services)
    # The old programs are back, but nothing has started them yet.
    assert world.installed() == OLD
    [record] = update_journal.unfinished_records()

    code, refused = _pc("--resume", "--yes")

    assert code == 2, refused
    assert f"pc update --rollback {record.update_id}" in refused["message"]
    assert world.installed() == OLD

    code, rolled = _pc("--rollback", record.update_id, "--yes")

    assert code == 0, rolled
    assert rolled["action"] == "rolled_back"
    assert world.installed() == OLD
    assert world.read()["core_running"] is True
