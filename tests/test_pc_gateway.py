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

"""``pc gateway`` against a fake service manager, real private files and real loopback listeners."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import powercontext.service.adapters as service_adapters
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from powercontext.cli.pc import gateway as gateway_module
from powercontext.cli.pc import paths, profiles
from powercontext.cli.pc.app import app
from powercontext.env_file import parse_environment
from powercontext.server.configuration import server_settings_context
from powercontext.service.controller import ServiceController, ServiceRollbackError
from powercontext.service.environment import (
    environment_identity_is_current,
    read_protected_file,
    write_protected_file,
)
from powercontext.service.model import (
    DEFINITION_VERSION,
    OWNERSHIP_MARKER,
    ManagerOwnershipState,
    ManagerRegistration,
    ManagerState,
    NativeRegistration,
    RegistrationState,
    ServiceDefinition,
    ServiceError,
    SupportState,
)

KEY = "sk-upstream-SECRET-0123456789"
BASE = "https://api.example.com/v1"
GENERATION = "POWERCONTEXT_SERVER_INFERENCE_GENERATION_"
EMBEDDING_LINES = (
    "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL=openai:text-embedding-3-small\n"
    "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BASE_URL=https://embed.example.com/v1\n"
    "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION=1536\n"
    "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID=retained-profile\n"
)


def _unused_endpoint() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


@dataclass
class FakeServiceManager:
    """A native service manager that reports one registration; mutations go through a patched ``configure``."""

    lock_path: Path
    registration: RegistrationState = RegistrationState.NOT_INSTALLED
    definition: ServiceDefinition | None = None
    manager: ManagerState = ManagerState.ACTIVE

    artifact_path = Path("/fake/powercontext")

    def support(self) -> tuple[SupportState, str]:
        return SupportState.SUPPORTED, "fake manager available"

    def platform_support(self) -> tuple[SupportState, str]:
        return SupportState.SUPPORTED, "fake platform available"

    def inspect(self) -> NativeRegistration:
        return NativeRegistration(self.registration, self.definition, None, None)

    def loaded_registration(self) -> ManagerRegistration:
        return ManagerRegistration(ManagerOwnershipState.OWNED, definition=self.definition)

    def manager_state(self) -> ManagerState:
        return self.manager

    def log_location(self, definition: ServiceDefinition | None) -> str | None:
        return None

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"pc gateway must change the service only through configure, not {name}")  # noqa: TRY003


@dataclass
class ConfigureCalls:
    calls: list[dict[str, Any]] = field(default_factory=list)
    error: Exception | None = None
    switched: FakeServiceManager | None = None


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("POWERCONTEXT_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    for name in ("PC_GATEWAY_TARGET_BINDING", "PC_GATEWAY_UPSTREAM_PROXY", "MY_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(gateway_module, "_interactive", lambda: False)
    monkeypatch.setattr(gateway_module, "_typed_in_terminal", lambda: False)
    return tmp_path


@pytest.fixture
def manager(env: Path, monkeypatch: pytest.MonkeyPatch) -> FakeServiceManager:
    fake = FakeServiceManager(lock_path=env / "service" / ".powercontext.lock")
    monkeypatch.setattr(service_adapters, "native_service_adapter", lambda: fake)
    return fake


@pytest.fixture
def configure(monkeypatch: pytest.MonkeyPatch) -> ConfigureCalls:
    recorded = ConfigureCalls()

    def fake_configure(_controller: ServiceController, **arguments: Any) -> None:
        recorded.calls.append(arguments)
        if recorded.switched is not None and recorded.switched.definition is not None:
            # The registration already names the new revision when the start fails.
            identity = read_protected_file(arguments["env_file"]).identity
            recorded.switched.definition = replace(recorded.switched.definition, env_file=identity)
        if recorded.error is not None:
            raise recorded.error

    monkeypatch.setattr(ServiceController, "configure", fake_configure)
    return recorded


def _register(
    fake: FakeServiceManager,
    env: Path,
    *,
    env_content: str | None = None,
    isolated_runtime: bool = False,
    python: str = sys.executable,
    running: bool = True,
) -> Path | None:
    env_file = None
    identity = None
    if env_content is not None:
        env_file = env / "registered" / "server.env"
        identity = write_protected_file(env_file, env_content.encode())
    fake.registration = RegistrationState.INSTALLED
    fake.manager = ManagerState.ACTIVE if running else ManagerState.INACTIVE
    fake.definition = ServiceDefinition(
        ownership=OWNERSHIP_MARKER,
        definition_version=DEFINITION_VERSION,
        package_version=version("powercontext"),
        python_executable=python,
        endpoint=_unused_endpoint(),
        data_dir=str(env / "data"),
        env_file=identity,
        isolated_runtime=isolated_runtime,
    )
    return env_file


def _invoke(*arguments: str, stdin: str | None = None) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["gateway", *arguments], input=stdin)
    return result.exit_code, result.output


def _json(*arguments: str, stdin: str | None = None) -> tuple[int, dict[str, Any]]:
    code, output = _invoke(*arguments, "--json", stdin=stdin)
    return code, json.loads(output)


def _state(env: Path) -> dict[str, Any]:
    return json.loads((env / "config" / "state.json").read_text())


def _active(env: Path, kind: str) -> Path:
    return env / "config" / "revisions" / _state(env)[kind]


def _values(path: Path) -> dict[str, str]:
    return parse_environment(read_protected_file(path).content.decode())


def _revisions(env: Path, kind: str) -> list[Path]:
    return sorted((env / "config" / "revisions").glob(f"{kind}-*.env"))


def _core_manifest(environment: Mapping[str, str]) -> dict[str, Any]:
    """The Processing declaration Core would store for these settings."""

    with server_settings_context(environment=environment) as settings:
        return canonical_processing_manifest(
            BuiltinConfig(
                code=settings.code,
                runtime=settings.runtime,
                database=settings.database,
                inference=settings.inference,
                handoff_report=settings.handoff_report,
                external_skills=settings.external_skills,
                system_prompts=settings.system_prompts,
            )
        )


def _shared_settings(model: str) -> dict[str, str]:
    return {
        f"{GENERATION}MODEL": f"openai-chat:{model}",
        f"{GENERATION}BASE_URL": BASE,
        f"{GENERATION}HEADERS": json.dumps({"Authorization": f"Bearer {KEY}"}, separators=(",", ":")),
    }


def _initialized_database(env: Path, manifest: Mapping[str, Any]) -> None:
    path = env / "data" / "powercontext.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE pc_artifact_processing_schema (singleton INTEGER, config_manifest TEXT)")
        connection.execute("INSERT INTO pc_artifact_processing_schema VALUES (1, ?)", (json.dumps(manifest),))
    connection.close()


def test_saves_the_gateway_upstream_in_a_private_immutable_revision(env: Path, manager: FakeServiceManager) -> None:
    code, report = _json(
        "--base-url", f"{BASE}/chat/completions/", "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY
    )

    assert code == 0
    revision = _active(env, "gateway")
    assert report["gateway"]["env_file"] == str(revision)
    assert report["gateway"]["chat_url"] == f"{BASE}/chat/completions"
    assert _values(revision) == {
        "PC_GATEWAY_UPSTREAM_URL_CHAT": f"{BASE}/chat/completions",
        "PC_GATEWAY_UPSTREAM_URL_RESPONSES": f"{BASE}/responses",
        "PC_GATEWAY_UPSTREAM_API_KEY": KEY,
    }
    assert stat.S_IMODE(revision.stat().st_mode) == 0o600
    assert stat.S_IMODE((env / "config" / "state.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((env / "config").stat().st_mode) == 0o700
    assert stat.S_IMODE(revision.parent.stat().st_mode) == 0o700
    # `pc status` follows the active revision.
    status = json.loads(CliRunner().invoke(app, ["status", "--json"]).output)
    assert status["paths"]["gateway_env"] == str(revision)
    assert status["gateway"]["configured"] is True


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pass@api.example.com/v1",
        "https://api.example.com/v1?key=abc",
        "https://api.example.com/v1#frag",
        "ftp://api.example.com/v1",
        "api.example.com/v1",
    ],
)
def test_unusable_base_urls_are_refused_before_anything_is_written(env: Path, url: str) -> None:
    code, output = _invoke("--base-url", url, "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY)

    assert code == 2
    assert "user:pass" not in output
    assert not (env / "config").exists()


def test_anthropic_upstream_is_refused_with_exit_two(env: Path) -> None:
    code, output = _invoke(
        "--base-url", "https://api.anthropic.com/v1", "--api-key", "-", "--no-share-with-core", stdin=KEY
    )

    assert code == 2
    assert "only supports OpenAI-compatible Chat Completions / Responses upstreams" in output
    assert not (env / "config").exists()


def test_without_a_terminal_the_sharing_choice_must_be_explicit(env: Path, manager: FakeServiceManager) -> None:
    code, output = _invoke("--base-url", BASE, "--api-key", "-", "--no-check", stdin=KEY)

    assert code == 2
    assert "missing --share-with-core/--no-share-with-core" in output
    assert "example: " in output
    assert not (env / "config").exists()


def test_sharing_requires_a_model(env: Path, manager: FakeServiceManager) -> None:
    code, output = _invoke("--base-url", BASE, "--api-key", "-", "--share-with-core", "--no-check", stdin=KEY)

    assert code == 2
    assert "--model" in output
    assert not (env / "config").exists()


@pytest.mark.parametrize("json_output", [False, True])
def test_a_plain_apikey_is_accepted_but_never_shown(
    env: Path, manager: FakeServiceManager, monkeypatch: pytest.MonkeyPatch, json_output: bool
) -> None:
    monkeypatch.setattr(gateway_module, "_typed_in_terminal", lambda: True)
    arguments = ["--base-url", BASE, "--api-key", KEY, "--share-with-core", "--model", "m1", "--no-check"]

    code, output = _invoke(*arguments, *(["--json"] if json_output else []))

    assert code == 0
    assert KEY not in output
    assert "shell history" in output
    assert _values(_active(env, "gateway"))["PC_GATEWAY_UPSTREAM_API_KEY"] == KEY


def test_apikey_env_reads_the_named_variable(
    env: Path, manager: FakeServiceManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, output = _invoke("--base-url", BASE, "--api-key-env", "MY_API_KEY", "--no-share-with-core", "--no-check")
    assert code == 2
    assert "MY_API_KEY is not set" in output

    monkeypatch.setenv("MY_API_KEY", KEY)
    code, output = _invoke("--base-url", BASE, "--api-key-env", "MY_API_KEY", "--no-share-with-core", "--no-check")

    assert code == 0
    assert KEY not in output
    assert _values(_active(env, "gateway"))["PC_GATEWAY_UPSTREAM_API_KEY"] == KEY


def test_user_lines_survive_and_managed_names_are_never_duplicated(env: Path, manager: FakeServiceManager) -> None:
    legacy = env / "config" / "gateway.env"
    write_protected_file(
        legacy,
        b"# my notes\nPC_GATEWAY_CORE_BASE=http://127.0.0.1:9000\nPC_GATEWAY_UPSTREAM_API_KEY=old-key\n",
    )

    code, _output = _invoke("--base-url", BASE, "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY)
    assert code == 0
    first = _active(env, "gateway")
    code, _output = _invoke(
        "--base-url", "https://other.example.com/v1", "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY
    )
    assert code == 0

    content = read_protected_file(_active(env, "gateway")).content.decode()
    values = parse_environment(content)
    assert content.startswith("# my notes\nPC_GATEWAY_CORE_BASE=http://127.0.0.1:9000\n")
    assert values["PC_GATEWAY_UPSTREAM_API_KEY"] == KEY
    assert values["PC_GATEWAY_UPSTREAM_URL_CHAT"] == "https://other.example.com/v1/chat/completions"
    assert content.count("PC_GATEWAY_UPSTREAM_API_KEY=") == 1
    assert content.count("# >>> pc managed >>>") == 1
    assert "PC_GATEWAY_TARGET_BINDING" not in content
    assert "PC_GATEWAY_UPSTREAM_PROFILE" not in content
    # Earlier revisions and the original file stay as they were.
    assert legacy.read_bytes().endswith(b"old-key\n")
    assert _values(first)["PC_GATEWAY_UPSTREAM_URL_CHAT"] == f"{BASE}/chat/completions"


def test_only_the_newest_three_previous_revisions_are_kept(env: Path, manager: FakeServiceManager) -> None:
    for index in range(6):
        code, _output = _invoke(
            "--base-url", BASE, "--api-key", "-", "--no-share-with-core", "--no-check", stdin=f"{KEY}-{index}"
        )
        assert code == 0

    revisions = _revisions(env, "gateway")
    assert len(revisions) == 4
    assert _active(env, "gateway") in revisions
    assert not any(f"{KEY}-0" in path.read_text() for path in revisions)


def test_a_non_loopback_listener_gets_a_generated_access_key_that_is_never_shown(
    env: Path, manager: FakeServiceManager
) -> None:
    code, output = _invoke(
        "--base-url",
        BASE,
        "--api-key",
        "-",
        "--no-share-with-core",
        "--no-check",
        "--listen",
        "0.0.0.0:8787",
        stdin=KEY,
    )

    assert code == 0
    access_key = _values(_active(env, "gateway"))["PC_GATEWAY_API_KEY"]
    assert len(access_key) >= 43
    assert access_key not in output
    assert "PC_GATEWAY_API_KEY was generated" in output

    _invoke("--base-url", BASE, "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY)
    assert _values(_active(env, "gateway"))["PC_GATEWAY_API_KEY"] == access_key


def test_a_loopback_listener_gets_no_access_key(env: Path, manager: FakeServiceManager) -> None:
    code, _output = _invoke(
        "--base-url",
        BASE,
        "--api-key",
        "-",
        "--no-share-with-core",
        "--no-check",
        "--listen",
        "127.0.0.1:9787",
        stdin=KEY,
    )

    assert code == 0
    values = _values(_active(env, "gateway"))
    assert values["PC_GATEWAY_LISTEN"] == "127.0.0.1:9787"
    assert "PC_GATEWAY_API_KEY" not in values


@pytest.mark.parametrize("listen", ["localhost:8787", "127.0.0.1:8787?extra", "127.0.0.1:8787#x", "[::1:8787"])
def test_listen_must_be_an_ip_address_and_port(env: Path, listen: str) -> None:
    code, output = _invoke(
        "--base-url",
        BASE,
        "--api-key",
        "-",
        "--no-share-with-core",
        "--no-check",
        "--listen",
        listen,
        stdin=KEY,
    )

    assert code == 2
    assert "IP address and port" in output
    assert _revisions(env, "gateway") == []


def test_sharing_writes_only_the_generation_settings_to_a_separate_core_profile(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    write_protected_file(env / "config" / "core.env", f"# core notes\n{EMBEDDING_LINES}".encode())

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "qwen-plus", "--no-check", stdin=KEY
    )

    assert code == 0
    core = _active(env, "core")
    assert report["core"] == {
        "shared": True,
        "outcome": "updated",
        "env_file": str(core),
        "model": "openai-chat:qwen-plus",
        "service": "not_registered",
        "detail": report["core"]["detail"],
    }
    values = _values(core)
    assert values[f"{GENERATION}MODEL"] == "openai-chat:qwen-plus"
    assert values[f"{GENERATION}BASE_URL"] == BASE
    assert json.loads(values[f"{GENERATION}HEADERS"]) == {"Authorization": f"Bearer {KEY}"}
    assert parse_environment(EMBEDDING_LINES).items() <= values.items()
    assert not any("RERANK" in name for name in values)
    assert read_protected_file(core).content.decode().startswith(f"# core notes\n{EMBEDDING_LINES}")
    assert stat.S_IMODE(core.stat().st_mode) == 0o600
    # Each process only sees its own settings.
    assert not any(name.startswith("PC_GATEWAY_") for name in values)
    assert not any(name.startswith("POWERCONTEXT_") for name in _values(_active(env, "gateway")))
    assert configure.calls == []


def test_not_sharing_leaves_core_untouched(env: Path, manager: FakeServiceManager, configure: ConfigureCalls) -> None:
    _register(manager, env, env_content=EMBEDDING_LINES)

    code, report = _json("--base-url", BASE, "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY)

    assert code == 0
    assert report["core"]["outcome"] == "not_shared"
    assert _revisions(env, "core") == []
    assert configure.calls == []


@pytest.mark.parametrize(
    "registration",
    [
        {"isolated_runtime": True},
        {"python": "/Users/me/Library/Application Support/PowerContextManaged/programs/1.0/bin/python"},
    ],
)
def test_a_desktop_managed_core_is_never_changed(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls, registration: Mapping[str, Any]
) -> None:
    registered = _register(manager, env, env_content=EMBEDDING_LINES, **registration)

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--restart", "--no-check", stdin=KEY
    )

    assert code == 1
    assert report["ok"] is False
    assert report["core"]["outcome"] == "refused_desktop"
    assert "Desktop" in report["core"]["detail"]
    assert _revisions(env, "core") == []
    assert configure.calls == []
    assert registered is not None
    assert registered.read_text() == EMBEDDING_LINES
    # The Gateway settings are still saved, marked as not shared.
    assert _values(_active(env, "gateway"))["PC_GATEWAY_UPSTREAM_API_KEY"] == KEY
    assert "# pc-shared-with-core=false" in _active(env, "gateway").read_text()


def test_a_running_cli_core_switches_to_the_new_revision_with_rollback(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    registered = _register(manager, env, env_content=f"# server\n{EMBEDDING_LINES}")

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--restart", "--no-check", stdin=KEY
    )

    assert code == 0
    core = _active(env, "core")
    assert configure.calls == [
        {"env_file": core, "start_on_login": True, "restart": True, "rollback_on_start_failure": True}
    ]
    assert report["core"]["outcome"] == "updated"
    assert report["core"]["service"] == "restarted"
    # The registered file is never rewritten in place; the new revision builds on it.
    assert registered is not None
    assert registered.read_text() == f"# server\n{EMBEDDING_LINES}"
    assert read_protected_file(core).content.decode().startswith(f"# server\n{EMBEDDING_LINES}")
    # The user's own file stops applying, and the output says so.
    assert any(str(registered) in notice and "no longer apply" in notice for notice in report["notices"])


def test_a_running_cli_core_is_left_alone_without_restart(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    _register(manager, env, env_content=EMBEDDING_LINES)

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--no-check", stdin=KEY
    )

    assert code == 0
    assert configure.calls == []
    assert report["core"]["service"] == "pending_restart"
    assert "--restart" in report["core"]["detail"]

    # Running again with the saved key and --restart applies the same revision.
    code, report = _json("--share-with-core", "--model", "m1", "--restart", "--no-check")
    assert code == 0
    assert report["core"]["service"] == "restarted"
    assert [call["env_file"] for call in configure.calls] == [_active(env, "core")]


def test_a_stopped_cli_core_is_switched_without_starting_it(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    _register(manager, env, env_content=EMBEDDING_LINES, running=False)

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--restart", "--no-check", stdin=KEY
    )

    assert code == 0
    assert configure.calls[0]["restart"] is False
    assert configure.calls[0]["rollback_on_start_failure"] is True
    assert report["core"]["service"] == "switched"


def test_a_failed_start_is_rolled_back_and_the_previous_revision_stays_active(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    _register(manager, env, env_content=EMBEDDING_LINES)
    configure.error = ServiceRollbackError(f"the service failed readiness: Bearer {KEY}", restored=True)

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--restart", "--no-check", stdin=KEY
    )

    assert code == 1
    assert report["core"]["outcome"] == "rolled_back"
    assert "core" not in _state(env)
    assert KEY not in json.dumps(report)


def test_a_service_error_is_reported_without_the_key(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    _register(manager, env, env_content=EMBEDDING_LINES)
    configure.error = ServiceError("another PowerContext service operation is still running")

    code, output = _invoke(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--restart", "--no-check", stdin=KEY
    )

    assert code == 1
    assert "still running" in output
    assert KEY not in output


def test_a_database_initialized_without_models_stops_the_core_change(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    _initialized_database(env, _core_manifest({}))

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--no-check", stdin=KEY
    )

    assert code == 1
    assert report["core"]["outcome"] == "migration_required"
    assert "powercontext server processing-migrate" in report["core"]["detail"]
    assert _revisions(env, "core") == []
    assert _values(_active(env, "gateway"))["PC_GATEWAY_UPSTREAM_API_KEY"] == KEY


def test_a_database_url_with_connection_options_is_still_checked(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    database = env / "data" / "powercontext.db"
    _register(manager, env, env_content=f"POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{database}?timeout=30\n")
    _initialized_database(env, _core_manifest({}))

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--no-check", stdin=KEY
    )

    assert code == 1
    assert report["core"]["outcome"] == "migration_required"
    assert _revisions(env, "core") == []
    assert configure.calls == []


def test_a_sqlite_uri_filename_is_reported_as_not_checked(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    database = env / "data" / "powercontext.db"
    _register(
        manager,
        env,
        env_content=f"POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{database.as_uri()}?uri=true\n",
        running=False,
    )
    _initialized_database(env, _core_manifest({}))

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--no-check", stdin=KEY
    )

    assert code == 0
    assert report["core"]["outcome"] == "updated"
    assert any("SQLite URI filename" in notice for notice in report["notices"])


def test_a_database_initialized_with_another_provider_stops_the_core_change(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    # gemini-cli declares experience, memory and profile; openai-chat declares more, so Core would refuse to start.
    stored = _core_manifest({f"{GENERATION}MODEL": "gemini-cli:gemini-2.5-pro"})
    assert stored["capabilities"]
    _initialized_database(env, stored)

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--no-check", stdin=KEY
    )

    assert code == 1
    assert report["core"]["outcome"] == "migration_required"
    assert "processing-migrate" in report["core"]["detail"]
    assert _revisions(env, "core") == []
    assert configure.calls == []


def test_a_database_with_the_same_processing_declaration_accepts_the_change(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    stored = _core_manifest(_shared_settings("m1"))
    # Core ignores the automatic bindings when it compares declarations at startup.
    stored["legacy_automatic_bindings"] = ["another-binding"]
    _initialized_database(env, stored)

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--no-check", stdin=KEY
    )

    assert code == 0
    assert report["core"]["outcome"] == "updated"


def test_generation_options_left_from_another_provider_are_pointed_out(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    write_protected_file(
        env / "config" / "core.env",
        f"{GENERATION}MODEL=gemini-cli:gemini-2.5-pro\n{GENERATION}MODEL_SETTINGS='{{\"temperature\":0.2}}'\n".encode(),
    )

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--no-check", stdin=KEY
    )

    assert code == 0
    assert any(
        f"{GENERATION}MODEL_SETTINGS was kept from the previous gemini-cli model" in notice
        for notice in report["notices"]
    )
    assert _values(_active(env, "core"))[f"{GENERATION}MODEL_SETTINGS"] == '{"temperature":0.2}'


@pytest.mark.parametrize("name", ["POWERCONTEXT_SERVER_INFERENCE", "powercontext_server_inference"])
def test_core_settings_with_inference_as_json_are_not_shared_into(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls, name: str
) -> None:
    # The Server merges this JSON with the flat Generation settings, so its headers would reach the new API.
    inference = json.dumps({"generation_model": "anthropic:claude", "generation_headers": {"x-api-key": "OLD-SECRET"}})
    content = f"{EMBEDDING_LINES}{name}='{inference}'\n"
    registered = _register(manager, env, env_content=content)

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--restart", "--no-check", stdin=KEY
    )

    assert code == 1
    assert report["ok"] is False
    assert report["core"]["outcome"] == "refused_conflict"
    assert report["core"]["env_file"] is None
    assert f"{GENERATION}*" in report["core"]["detail"]
    assert _revisions(env, "core") == []
    assert configure.calls == []
    assert registered is not None
    assert registered.read_text() == content
    assert "OLD-SECRET" not in json.dumps(report)


def test_json_output_keeps_a_stable_shape(env: Path, manager: FakeServiceManager) -> None:
    code, report = _json("--base-url", BASE, "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY)

    assert code == 0
    assert set(report) == {"schema_version", "ok", "gateway", "check", "core", "notices"}
    assert set(report["gateway"]) == {
        "upstream",
        "chat_url",
        "responses_url",
        "env_file",
        "changed",
        "listen",
        "access_key_generated",
    }
    assert set(report["check"]) == {"status", "model_count", "detail"}
    assert set(report["core"]) == {"shared", "outcome", "env_file", "model", "service", "detail"}
    assert report["schema_version"] == 1
    assert report["gateway"]["upstream"] == "https://api.example.com"


@pytest.mark.parametrize("key", ["ok", "true", "null", "1"])
def test_json_output_stays_valid_when_the_key_matches_a_field_name_or_literal(
    env: Path, manager: FakeServiceManager, key: str
) -> None:
    code, output = _invoke(
        "--base-url", BASE, "--api-key", "-", "--no-share-with-core", "--no-check", "--json", stdin=key
    )

    assert code == 0
    report = json.loads(output)
    assert set(report) == {"schema_version", "ok", "gateway", "check", "core", "notices"}
    assert report["schema_version"] == 1
    assert report["ok"] is True
    assert report["gateway"]["listen"] is None

    def strings(value: object) -> Iterator[str]:
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from strings(item)

    assert all(key not in text for text in strings(report))


def test_errors_in_json_mode_are_json(env: Path) -> None:
    code, report = _json("--base-url", "https://api.anthropic.com", "--api-key", "-", "--no-share-with-core", stdin=KEY)

    assert code == 2
    assert report["ok"] is False
    assert "Anthropic" in report["error"]


def test_a_saved_key_is_reused_only_for_the_same_api(env: Path, manager: FakeServiceManager) -> None:
    _invoke("--base-url", BASE, "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY)

    code, _output = _invoke("--no-share-with-core", "--no-check")
    assert code == 0

    code, output = _invoke("--base-url", "https://elsewhere.example.com/v1", "--no-share-with-core", "--no-check")
    assert code == 2
    assert "missing --api-key" in output


class _ModelsHandler(BaseHTTPRequestHandler):
    status = 200
    location: str | None = None
    accept: str | None = None
    truncate = False
    seen: list[str | None]

    def do_GET(self) -> None:
        self.seen.append(self.headers.get("Authorization"))
        if self.accept is not None and self.headers.get("Authorization") != f"Bearer {self.accept}":
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.location is not None:
            self.send_response(302)
            self.send_header("Location", self.location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps({"data": [{"id": "m-a"}, {"id": "m-b"}]}).encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        # A truncated answer announces more bytes than it sends before the connection closes.
        self.send_header("Content-Length", str(len(body) + (100 if self.truncate else 0)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - BaseHTTPRequestHandler signature.
        pass


@pytest.fixture
def upstream() -> Iterator[Any]:
    servers: list[ThreadingHTTPServer] = []

    def start(
        *, status: int = 200, location: str | None = None, accept: str | None = None, truncate: bool = False
    ) -> tuple[str, list[str | None]]:
        seen: list[str | None] = []
        handler = type(
            "Handler",
            (_ModelsHandler,),
            {"status": status, "location": location, "accept": accept, "truncate": truncate, "seen": seen},
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}/v1", seen

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_the_check_lists_models_with_the_key(
    env: Path, manager: FakeServiceManager, upstream: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PC_GATEWAY_UPSTREAM_PROXY", "direct")
    base, seen = upstream()

    code, report = _json("--base-url", base, "--api-key", "-", "--no-share-with-core", stdin=KEY)

    assert code == 0
    assert report["check"] == {"status": "ok", "model_count": 2, "detail": None}
    assert seen == [f"Bearer {KEY}"]


def test_a_failed_check_does_not_block_saving(
    env: Path, manager: FakeServiceManager, upstream: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PC_GATEWAY_UPSTREAM_PROXY", "direct")
    base, _seen = upstream(status=503)

    code, report = _json("--base-url", base, "--api-key", "-", "--no-share-with-core", stdin=KEY)

    assert code == 0
    assert report["check"]["status"] == "failed"
    assert "HTTP 503" in report["check"]["detail"]
    assert _values(_active(env, "gateway"))["PC_GATEWAY_UPSTREAM_API_KEY"] == KEY


def test_a_truncated_model_list_is_a_failed_check_that_does_not_block_saving(
    env: Path, manager: FakeServiceManager, upstream: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PC_GATEWAY_UPSTREAM_PROXY", "direct")
    base, _seen = upstream(truncate=True)

    code, report = _json("--base-url", base, "--api-key", "-", "--no-share-with-core", stdin=KEY)

    assert code == 0
    assert report["check"]["status"] == "failed"
    assert "IncompleteRead" in report["check"]["detail"]
    assert _values(_active(env, "gateway"))["PC_GATEWAY_UPSTREAM_API_KEY"] == KEY


@pytest.mark.parametrize("status", [401, 403])
def test_a_rejected_key_is_not_saved_without_a_terminal(
    env: Path, manager: FakeServiceManager, upstream: Any, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    monkeypatch.setenv("PC_GATEWAY_UPSTREAM_PROXY", "direct")
    base, _seen = upstream(status=status)

    code, output = _invoke("--base-url", base, "--api-key", "-", "--share-with-core", "--model", "m-a", stdin=KEY)

    assert code == 1
    assert "rejected the key" in output
    assert "--no-check" in output
    assert KEY not in output
    assert not (env / "config" / "revisions").exists()


def test_a_rejected_key_is_asked_again_in_a_terminal(
    env: Path, manager: FakeServiceManager, upstream: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PC_GATEWAY_UPSTREAM_PROXY", "direct")
    monkeypatch.setattr(gateway_module, "_interactive", lambda: True)
    base, seen = upstream(accept=KEY)

    code, output = _invoke(stdin=f"{base}\nsk-wrong-key\ny\n{KEY}\nn\n\n")

    assert code == 0
    assert seen == ["Bearer sk-wrong-key", f"Bearer {KEY}"]
    assert "Enter it again?" in output
    assert "sk-wrong-key" not in output
    assert _values(_active(env, "gateway"))["PC_GATEWAY_UPSTREAM_API_KEY"] == KEY


def test_a_model_the_api_does_not_list_is_pointed_out(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls, upstream: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PC_GATEWAY_UPSTREAM_PROXY", "direct")
    base, _seen = upstream()

    code, report = _json("--base-url", base, "--api-key", "-", "--no-share-with-core", "--model", "gpt-nope", stdin=KEY)

    assert code == 0
    assert any("did not list a model named gpt-nope" in notice for notice in report["notices"])


def test_the_check_never_follows_a_redirect_with_the_key(
    env: Path, manager: FakeServiceManager, upstream: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PC_GATEWAY_UPSTREAM_PROXY", "direct")
    elsewhere, elsewhere_seen = upstream()
    base, _seen = upstream(location=f"{elsewhere}/models")

    code, report = _json("--base-url", base, "--api-key", "-", "--no-share-with-core", stdin=KEY)

    assert code == 0
    assert report["check"]["status"] == "failed"
    assert elsewhere_seen == []


def test_interactive_setup_hides_the_key_and_asks_once_about_core(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway_module, "_interactive", lambda: True)

    code, output = _invoke("--no-check", stdin=f"{BASE}\n{KEY}\ny\nqwen-plus\n")

    assert code == 0
    assert KEY not in output
    assert "Also let PowerContext Core use this AI API" in output
    assert _values(_active(env, "core"))[f"{GENERATION}MODEL"] == "openai-chat:qwen-plus"
    # The Gateway's binding modes stay hidden; "OpenAI-compatible" only names the API style.
    for word in ("binding", "required", "upstream_profile"):
        assert word not in output.lower()


def test_interactive_setup_does_not_offer_sharing_with_a_desktop_core(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway_module, "_interactive", lambda: True)
    _register(manager, env, env_content=EMBEDDING_LINES, isolated_runtime=True)

    code, output = _invoke("--no-check", stdin=f"{BASE}\n{KEY}\n\n")

    assert code == 0
    assert "managed by PowerContext Desktop" in output
    assert "Also let PowerContext Core" not in output
    assert _revisions(env, "core") == []


def test_a_rollback_after_a_deferred_switch_points_back_to_the_running_revision(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    _register(manager, env, env_content=EMBEDDING_LINES, running=False)
    _invoke("--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--no-check", stdin=KEY)
    running_revision = configure.calls[-1]["env_file"]
    # Core now runs the first revision; the next change is deferred, then applied and rolled back.
    assert manager.definition is not None
    manager.definition = replace(manager.definition, env_file=read_protected_file(running_revision).identity)
    manager.manager = ManagerState.ACTIVE
    _invoke("--share-with-core", "--model", "m2", "--no-restart", "--no-check")
    assert _active(env, "core") != running_revision
    configure.error = ServiceRollbackError("the service failed readiness", restored=True)

    code, report = _json("--share-with-core", "--model", "m2", "--restart", "--no-check")

    assert code == 1
    assert report["core"]["outcome"] == "rolled_back"
    assert _active(env, "core") == running_revision


def test_per_endpoint_keys_are_removed_when_the_api_changes(env: Path, manager: FakeServiceManager) -> None:
    old_chat, old_responses = "sk-old-chat-SECRET", "sk-old-responses-SECRET"
    write_protected_file(
        env / "config" / "gateway.env",
        (
            f"PC_GATEWAY_UPSTREAM_URL_CHAT={BASE}/chat/completions\n"
            f"PC_GATEWAY_UPSTREAM_API_KEY_CHAT={old_chat}\n"
            f"PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES={old_responses}\n"
        ).encode(),
    )

    code, output = _invoke(
        "--base-url", "https://other.example.com/v1", "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY
    )

    assert code == 0
    values = _values(_active(env, "gateway"))
    assert "PC_GATEWAY_UPSTREAM_API_KEY_CHAT" not in values
    assert "PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES" not in values
    assert values["PC_GATEWAY_UPSTREAM_API_KEY"] == KEY
    assert "removed PC_GATEWAY_UPSTREAM_API_KEY_CHAT" in output
    assert "removed PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES" in output
    assert old_chat not in output
    assert old_responses not in output


def test_a_per_endpoint_key_for_another_api_is_removed_when_both_endpoints_move_to_one_api(
    env: Path, manager: FakeServiceManager
) -> None:
    # Chat already points at the new API, but the Responses key was set for another provider.
    write_protected_file(
        env / "config" / "gateway.env",
        (
            b"PC_GATEWAY_UPSTREAM_URL_CHAT=https://a.example/v1/chat/completions\n"
            b"PC_GATEWAY_UPSTREAM_API_KEY=KEY_A_SHARED\n"
            b"PC_GATEWAY_UPSTREAM_URL_RESPONSES=https://b.example/v1/responses\n"
            b"PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES=KEY_B_ONLY\n"
        ),
    )

    code, report = _json(
        "--base-url", "https://a.example/v1", "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY
    )

    assert code == 0
    values = _values(_active(env, "gateway"))
    assert values["PC_GATEWAY_UPSTREAM_URL_RESPONSES"] == "https://a.example/v1/responses"
    assert "PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES" not in values
    assert "KEY_B_ONLY" not in read_protected_file(_active(env, "gateway")).content.decode()
    assert any("removed PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES" in notice for notice in report["notices"])
    assert "KEY_B_ONLY" not in json.dumps(report)


def test_per_endpoint_keys_stay_for_the_same_api(env: Path, manager: FakeServiceManager) -> None:
    write_protected_file(
        env / "config" / "gateway.env",
        f"PC_GATEWAY_UPSTREAM_URL_CHAT={BASE}/chat/completions\nPC_GATEWAY_UPSTREAM_API_KEY_CHAT=sk-chat\n".encode(),
    )

    code, report = _json("--base-url", BASE, "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY)

    assert code == 0
    assert _values(_active(env, "gateway"))["PC_GATEWAY_UPSTREAM_API_KEY_CHAT"] == "sk-chat"
    assert any("overrides the key saved here" in notice for notice in report["notices"])


def test_a_core_without_a_previous_env_file_reports_a_failed_start_truthfully(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    # Without an earlier environment file the controller cannot roll back, so Core stays on the new revision.
    _register(manager, env)
    configure.switched = manager
    configure.error = ServiceError("the service failed readiness")

    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--restart", "--no-check", stdin=KEY
    )

    assert code == 1
    assert report["core"]["outcome"] == "failed"
    assert report["core"]["service"] == "switched"
    assert "did not start" in report["core"]["detail"]
    assert report["core"]["env_file"] == str(_active(env, "core"))


def test_an_unexpected_error_after_saving_the_gateway_exits_one(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    _register(manager, env, env_content=EMBEDDING_LINES)
    configure.error = RuntimeError(f"Bearer {KEY}")

    code, output = _invoke(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--restart", "--no-check", stdin=KEY
    )

    assert code == 1
    assert "the Gateway settings were already saved" in output
    assert KEY not in output
    assert _values(_active(env, "gateway"))["PC_GATEWAY_UPSTREAM_API_KEY"] == KEY


def test_an_unsafe_existing_file_exits_two_without_writing(env: Path, manager: FakeServiceManager) -> None:
    legacy = env / "config" / "gateway.env"
    write_protected_file(legacy, b"PC_GATEWAY_UPSTREAM_API_KEY=old\n")
    legacy.chmod(0o644)

    code, output = _invoke("--base-url", BASE, "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY)

    assert code == 2
    assert "chmod 600" in output
    assert not (env / "config" / "revisions").exists()


def _gateway_metadata(env: Path) -> str:
    return read_protected_file(_active(env, "gateway")).content.decode()


def test_missing_options_are_reported_together_with_an_example(env: Path, manager: FakeServiceManager) -> None:
    code, output = _invoke()

    assert code == 2
    assert "missing --base-url, --api-key and --share-with-core/--no-share-with-core" in output
    assert "example: printf '%s' \"$KEY\" | pc gateway --base-url" in output
    assert not (env / "config").exists()


def test_interactive_setup_asks_again_after_an_unusable_url(
    env: Path, manager: FakeServiceManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway_module, "_interactive", lambda: True)

    code, output = _invoke("--no-check", stdin=f"api.example.com\nhttps://api.anthropic.com/v1\n{BASE}\n{KEY}\nn\n\n")

    assert code == 0
    assert output.count("try again") == 2
    assert "Anthropic" in output
    assert _values(_active(env, "gateway"))["PC_GATEWAY_UPSTREAM_URL_CHAT"] == f"{BASE}/chat/completions"


def test_interactive_setup_records_a_default_model_without_sharing(
    env: Path, manager: FakeServiceManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway_module, "_interactive", lambda: True)

    code, _output = _invoke("--no-check", stdin=f"{BASE}\n{KEY}\nn\ngpt-test\n")

    assert code == 0
    assert "# pc-default-model=gpt-test" in _gateway_metadata(env)
    assert _revisions(env, "core") == []


def test_the_recorded_default_model_survives_and_is_reused(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    _invoke(
        "--base-url", BASE, "--api-key", "-", "--no-share-with-core", "--model", "gpt-test", "--no-check", stdin=KEY
    )

    code, _output = _invoke("--no-share-with-core", "--no-check", "--listen", "127.0.0.1:18799")
    assert code == 0
    assert "# pc-default-model=gpt-test" in _gateway_metadata(env)

    code, report = _json("--share-with-core", "--no-check")
    assert code == 0
    assert report["core"]["model"] == "openai-chat:gpt-test"
    assert "# pc-shared-with-core=true" in _gateway_metadata(env)


def test_the_default_model_is_recorded_when_every_setting_is_rewritten_in_place(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    # A gateway.env written before pc existed: every setting outside the managed block.
    write_protected_file(
        env / "config" / "gateway.env",
        (
            f"PC_GATEWAY_UPSTREAM_URL_CHAT={BASE}/chat/completions\n"
            f"PC_GATEWAY_UPSTREAM_URL_RESPONSES={BASE}/responses\n"
            f"PC_GATEWAY_UPSTREAM_API_KEY={KEY}\n"
        ).encode(),
    )

    code, _output = _invoke("--no-share-with-core", "--model", "m1", "--no-check")
    assert code == 0
    assert "# pc-default-model=m1" in _gateway_metadata(env)

    code, report = _json("--share-with-core", "--no-check")
    assert code == 0
    assert report["core"]["model"] == "openai-chat:m1"


def test_newer_core_settings_saved_while_waiting_to_restart_are_not_undone(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(manager, env, env_content=EMBEDDING_LINES)
    monkeypatch.setattr(gateway_module, "_interactive", lambda: True)
    monkeypatch.setenv("MY_API_KEY", KEY)
    newer: list[Path] = []

    def confirm(text: str, **_options: object) -> bool:
        assert text.startswith("Restart Core now")
        # Another pc saves and activates newer Core settings while this one waits for an answer.
        newer.append(profiles.commit("core", f"{EMBEDDING_LINES}# newer\n"))
        return True

    monkeypatch.setattr(gateway_module.typer, "confirm", confirm)

    code, output = _invoke(
        "--base-url", BASE, "--api-key-env", "MY_API_KEY", "--share-with-core", "--model", "m1", "--no-check"
    )

    assert code == 1
    assert "newer Core settings" in output
    assert configure.calls == []
    assert _active(env, "core") == newer[0]


def test_listen_on_cores_own_address_is_refused(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    _register(manager, env, env_content=EMBEDDING_LINES)
    assert manager.definition is not None
    core_port = manager.definition.endpoint.rsplit(":", 1)[1]

    code, output = _invoke(
        "--base-url",
        BASE,
        "--api-key",
        "-",
        "--no-share-with-core",
        "--no-check",
        "--listen",
        f"127.0.0.1:{core_port}",
        stdin=KEY,
    )

    assert code == 2
    assert "Core's own address" in output
    assert not (env / "config" / "revisions").exists()


def test_listen_on_a_port_another_program_uses_is_warned_about(
    env: Path, manager: FakeServiceManager, upstream: Any
) -> None:
    other, _seen = upstream()
    port = other.rsplit(":", 1)[1].split("/", 1)[0]

    code, report = _json(
        "--base-url",
        BASE,
        "--api-key",
        "-",
        "--no-share-with-core",
        "--no-check",
        "--listen",
        f"127.0.0.1:{port}",
        stdin=KEY,
    )

    assert code == 0
    assert any("another program already listens" in notice for notice in report["notices"])


def _damaged_active_gateway(env: Path) -> Path:
    revision = env / "config" / "revisions" / "gateway-ffffffffffffffff.env"
    write_protected_file(revision, b"PC_GATEWAY_UPSTREAM_API_KEY=sk-damaged-SECRET\nPC_GATEWAY_LISTEN='127.0.0.1:1\n")
    write_protected_file(env / "config" / "state.json", b'{"gateway": "gateway-ffffffffffffffff.env", "version": 1}')
    return revision


def test_a_damaged_profile_is_rebuilt_when_every_option_is_given(env: Path, manager: FakeServiceManager) -> None:
    _damaged_active_gateway(env)

    code, report = _json("--base-url", BASE, "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY)

    assert code == 0
    assert any("could not be read" in notice and "rebuilt" in notice for notice in report["notices"])
    assert _values(_active(env, "gateway"))["PC_GATEWAY_UPSTREAM_API_KEY"] == KEY


def test_a_damaged_profile_without_every_option_explains_both_ways_out(env: Path, manager: FakeServiceManager) -> None:
    damaged = _damaged_active_gateway(env)

    code, output = _invoke("--no-share-with-core", "--no-check", "--listen", "127.0.0.1:18798")

    assert code == 2
    assert "--base-url" in output
    assert "--api-key -" in output
    assert f"repair {damaged}" in output
    assert "sk-damaged-SECRET" not in output


def test_a_run_never_undoes_settings_another_run_saved_while_it_checked_the_api(
    env: Path, manager: FakeServiceManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    _invoke(
        "--base-url", BASE, "--api-key", "-", "--model", "m-old", "--no-share-with-core", "--no-check", stdin="OLDKEY"
    )
    rotated: list[int] = []

    def check_while_another_run_rotates_the_key(*_arguments: object) -> gateway_module.CheckResult:
        code, _output = _invoke(
            "--api-key", "-", "--model", "m-new", "--no-share-with-core", "--no-check", stdin="NEWKEY"
        )
        rotated.append(code)
        return gateway_module.CheckResult("ok", models=("m-old", "m-new"))

    monkeypatch.setattr(gateway_module, "_check_upstream", check_while_another_run_rotates_the_key)
    code, output = _invoke("--listen", "127.0.0.1:18799", "--no-share-with-core")

    assert rotated == [0]
    assert code == 2
    assert "changed by another pc command" in output
    assert "OLDKEY" not in output
    active = _active(env, "gateway")
    values = _values(active)
    assert values["PC_GATEWAY_UPSTREAM_API_KEY"] == "NEWKEY"
    assert "PC_GATEWAY_LISTEN" not in values
    assert "# pc-default-model=m-new" in read_protected_file(active).content.decode()


def test_a_core_change_saved_by_another_run_meanwhile_is_kept_and_reported(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    _invoke("--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m-old", "--no-check", stdin=KEY)
    commit = gateway_module.profiles.commit
    interleaved: list[int] = []

    def commit_then_let_another_run_change_core(kind: str, content: str, **arguments: Any) -> Path:
        revision = commit(kind, content, **arguments)
        if kind == "gateway" and not interleaved:
            interleaved.append(-1)
            code, _output = _invoke("--share-with-core", "--model", "m-other", "--no-check")
            interleaved[0] = code
        return revision

    monkeypatch.setattr(gateway_module.profiles, "commit", commit_then_let_another_run_change_core)
    code, report = _json("--share-with-core", "--model", "m-new", "--no-check")

    assert interleaved == [0]
    assert code == 1
    assert report["core"]["outcome"] == "failed"
    assert "changed by another pc command" in report["core"]["detail"]
    assert _values(_active(env, "core"))[f"{GENERATION}MODEL"] == "openai-chat:m-other"


def test_concurrent_runs_never_lose_the_active_revision(env: Path) -> None:
    # Separate processes race on publish, activate and prune; the active revision must survive every time, and a run
    # that read settings another run has replaced since saves nothing rather than undoing that run.
    environment = {
        **os.environ,
        "POWERCONTEXT_CONFIG_DIR": str(env / "config"),
        "POWERCONTEXT_HOME": str(env / "data"),
        "PC_TEST_KEY": KEY,
    }
    listens = [f"127.0.0.1:{18700 + index}" for index in range(8)]
    processes = [
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "powercontext.cli.pc",
                "gateway",
                "--base-url",
                BASE,
                "--api-key-env",
                "PC_TEST_KEY",
                "--no-share-with-core",
                "--no-check",
                "--listen",
                listen,
            ],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for listen in listens
    ]
    outputs = [process.communicate(timeout=300)[0] for process in processes]

    codes = [process.returncode for process in processes]
    assert set(codes) <= {0, 2}, outputs
    assert 0 in codes, outputs
    assert all("changed by another pc command" in output for code, output in zip(codes, outputs, strict=True) if code)
    saved = {listen for listen, code in zip(listens, codes, strict=True) if code == 0}
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("POWERCONTEXT_CONFIG_DIR", str(env / "config"))
        active = paths.active_revision("gateway")
    assert active is not None
    assert _values(active)["PC_GATEWAY_LISTEN"] in saved
    assert len(_revisions(env, "gateway")) <= 4


def test_saving_identical_settings_again_leaves_the_revision_untouched(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    # A registered service pins its env file's identity, modification time included.
    arguments = ("--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m1", "--no-check")
    _invoke(*arguments, stdin=KEY)
    gateway, core = _active(env, "gateway"), _active(env, "core")
    before = {path: path.stat().st_mtime_ns for path in (gateway, core)}
    pinned = read_protected_file(core).identity

    _invoke("--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "m2", "--no-check", stdin=KEY)
    assert _active(env, "core") != core
    time.sleep(0.05)
    code, _output = _invoke(*arguments, stdin=KEY)

    assert code == 0
    assert (_active(env, "gateway"), _active(env, "core")) == (gateway, core)
    assert {path: path.stat().st_mtime_ns for path in (gateway, core)} == before
    assert environment_identity_is_current(pinned)


def test_settings_for_a_core_that_is_not_set_up_point_to_pc_up(
    env: Path, manager: FakeServiceManager, configure: ConfigureCalls
) -> None:
    code, report = _json(
        "--base-url", BASE, "--api-key", "-", "--share-with-core", "--model", "qwen-plus", "--no-check", stdin=KEY
    )

    assert code == 0
    assert report["core"]["detail"] == "Core is not set up yet; run `pc up` to start it with these settings"
    assert "powercontext service install" not in json.dumps(report)


def test_changing_settings_under_a_registered_gateway_service_asks_for_pc_up(
    env: Path, manager: FakeServiceManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from powercontext.cli.pc import gateway_service

    registered = env / "config" / "revisions" / "gateway-0000000000000000.env"
    monkeypatch.setattr(gateway_service, "registered_env_file", lambda *_args: registered)

    code, report = _json("--base-url", BASE, "--api-key", "-", "--no-share-with-core", "--no-check", stdin=KEY)

    assert code == 0
    assert "Gateway settings changed; run `pc up` to apply them to the running Gateway service" in report["notices"]
