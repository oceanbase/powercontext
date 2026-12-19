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

"""``pc link`` prints standard settings from this machine's real addresses and never writes or leaks anything."""

from __future__ import annotations

import hashlib
import json
import re
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import powercontext.service.adapters as service_adapters
from powercontext.cli.pc import endpoints
from powercontext.cli.pc.app import app
from powercontext.service.model import (
    DEFINITION_VERSION,
    OWNERSHIP_MARKER,
    NativeRegistration,
    RegistrationState,
    ServiceDefinition,
)

DEFAULT_MODELS = "http://127.0.0.1:8787/gateway/v1"
NOT_SET_UP = "# Not set up yet: run 'pc gateway', then 'pc up'; the settings below will work after that."
GATEWAY_KEY = "gw-api-key-secret-0002"
LEGACY_CODEX_ENV = "POWERCONTEXT_CODEX_PROMPT_RECALL=false POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false"
AGENTS = ("codex", "claude-code", "antigravity", "generic")
SECRETS = (
    "sk-upstream-secret-0001",
    GATEWAY_KEY,
    "core-token-secret-0003",
    "core-env-secret-0004",
    "shell-openai-secret-0005",
)


@dataclass
class FakeServiceManager:
    """Reports one Core registration; any other call would mean `pc link` touched the service."""

    registration: RegistrationState = RegistrationState.NOT_INSTALLED
    definition: ServiceDefinition | None = None

    def inspect(self) -> NativeRegistration:
        return NativeRegistration(self.registration, self.definition, None, None)

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"pc link must not call {name}")  # noqa: TRY003

    def register(self, endpoint: str) -> None:
        self.registration = RegistrationState.INSTALLED
        self.definition = ServiceDefinition(
            ownership=OWNERSHIP_MARKER,
            definition_version=DEFINITION_VERSION,
            package_version=version("powercontext"),
            python_executable=sys.executable,
            endpoint=endpoint,
            data_dir="/fake/data",
        )


@dataclass
class Machine:
    root: Path
    home: Path
    config: Path
    bin: Path
    manager: FakeServiceManager
    # Core's default address in these tests: a free loopback port, so a Core on the developer machine never answers.
    core: str

    @property
    def mcp(self) -> str:
        return f"{self.core}/mcp/"

    def gateway_env(self, content: str) -> None:
        self.config.mkdir(parents=True, exist_ok=True)
        (self.config / "gateway.env").write_text(content)

    def install_cli(self, name: str) -> None:
        executable = self.bin / name
        executable.write_text("#!/bin/sh\nexit 1\n")
        executable.chmod(0o755)

    def install_script(self, name: str, body: str) -> None:
        executable = self.bin / name
        executable.write_text(f"#!/bin/sh\n{body}\n")
        executable.chmod(0o755)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _LiveCore(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = json.dumps({"status": "ok"}).encode()
        self.send_response(200 if self.path == "/health/live" else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-PowerContext-Request-ID", "0123456789abcdef")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - BaseHTTPRequestHandler signature.
        pass


@pytest.fixture
def live_core() -> Iterator[str]:
    """A loopback listener that answers Core's liveness check."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), _LiveCore)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    home, config, bin_dir = tmp_path / "home", tmp_path / "config", tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    fake = FakeServiceManager()
    monkeypatch.setattr(service_adapters, "native_service_adapter", lambda: fake)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("POWERCONTEXT_CONFIG_DIR", str(config))
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "OPENAI_BASE_URL", "PC_GATEWAY_KEY"):
        monkeypatch.delenv(name, raising=False)
    core = f"http://127.0.0.1:{_free_port()}"
    monkeypatch.setattr(endpoints, "DEFAULT_CORE_ENDPOINT", core)
    return Machine(root=tmp_path, home=home, config=config, bin=bin_dir, manager=fake, core=core)


def _run(*arguments: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["link", *arguments])
    return result.exit_code, result.output


def _json(*arguments: str) -> dict[str, Any]:
    code, output = _run(*arguments, "--json")
    assert code == 0, output
    return json.loads(output)


def _unfilled(output: str) -> list[str]:
    """Template placeholders left in rendered text; ``$(...)`` is a shell substitution, not a placeholder."""

    return re.findall(r"\$\{?[A-Za-z_]\w*", output)


def _commands(output: str) -> list[str]:
    """Lines meant to be copied: everything that is not a comment or blank."""

    return [line for line in output.splitlines() if line and not line.startswith("#")]


def test_codex_prints_a_separate_gateway_profile_and_mcp_command(machine: Machine) -> None:
    code, output = _run("codex")

    assert code == 0
    profile = machine.home / ".codex" / "powercontext-gateway.config.toml"
    assert f"Save this profile as {profile}" in output
    assert 'model_provider = "powercontext-gateway"' in output
    assert f'base_url = "{DEFAULT_MODELS}"' in output
    assert 'wire_api = "responses"' in output
    assert 'env_key = "PC_GATEWAY_KEY"' in output
    assert "Responses API" in output
    commands = _commands(output)
    assert "PC_GATEWAY_KEY=local codex --profile powercontext-gateway" in commands
    assert f"codex mcp add powercontext --url {machine.mcp}" in commands
    assert "POWERCONTEXT_CODEX_PROMPT_RECALL" not in output


def test_codex_profile_uses_the_requested_model(machine: Machine) -> None:
    _, output = _run("codex", "--model", "qwen-plus")

    assert 'model = "qwen-plus"' in output
    assert "<model>" not in output
    assert _json("codex", "--model", "qwen-plus")["agents"]["codex"]["model"] == "qwen-plus"


def test_codex_home_moves_the_profile(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(machine.root / "codex-home"))

    _, output = _run("codex")

    assert str(machine.root / "codex-home" / "powercontext-gateway.config.toml") in output


def test_claude_code_connects_through_mcp_only(machine: Machine) -> None:
    code, output = _run("claude-code")

    assert code == 0
    assert "Anthropic Messages API" in output
    assert "does not provide" in output
    assert _commands(output) == [f"claude mcp add --transport http --scope user powercontext {machine.mcp}"]
    assert "OPENAI_BASE_URL" not in output
    assert _json("claude-code")["agents"]["claude-code"]["model_traffic"] == "none"


def test_antigravity_connects_through_mcp_only(machine: Machine) -> None:
    code, output = _run("antigravity")

    assert code == 0
    assert "MCP only" in output
    assert _commands(output) == [f"agy mcp add powercontext {machine.mcp}"]


def test_generic_prints_standard_variables_and_mcp_json(machine: Machine) -> None:
    code, output = _run("generic")

    assert code == 0
    commands = _commands(output)
    assert commands[:2] == [f"export OPENAI_BASE_URL={DEFAULT_MODELS}", "export OPENAI_API_KEY=local"]
    assert json.loads(commands[2]) == {"mcpServers": {"powercontext": {"type": "http", "url": machine.mcp}}}
    # Exporting the base URL globally would also redirect Core's own model calls.
    assert "only in the shell that starts the agent" in output
    assert "Do not put OPENAI_BASE_URL in a global shell profile" in output


def test_without_an_agent_lists_detected_clis_and_the_generic_settings(machine: Machine) -> None:
    machine.install_cli("codex")

    code, output = _run()

    assert code == 0
    rows = {line.split()[1]: line for line in output.splitlines() if line.startswith("#   ") and "found" in line}
    assert set(rows) == {"codex", "claude-code", "antigravity"}
    assert " found " in rows["codex"]
    assert "not found" in rows["claude-code"]
    assert "not found" in rows["antigravity"]
    assert f"export OPENAI_BASE_URL={DEFAULT_MODELS}" in _commands(output)
    report = _json()
    assert report["agent"] is None
    assert report["agents"]["codex"]["installed"] is True
    assert report["agents"]["claude-code"]["installed"] is False
    assert report["agents"]["generic"]["installed"] is None


def test_json_report_keeps_a_stable_shape(machine: Machine) -> None:
    report = _json("codex")

    assert set(report) == {"schema_version", "agent", "gateway", "mcp", "agents", "notices"}
    assert report["schema_version"] == 1
    assert report["agent"] == "codex"
    assert report["gateway"] == {
        "configured": False,
        "endpoint": "http://127.0.0.1:8787",
        "endpoint_source": "default",
        "base_url": DEFAULT_MODELS,
        "protocols": ["chat", "responses"],
        "api_key_required": False,
        "api_key": "local",
        "api_key_command": None,
    }
    assert report["mcp"] == {
        "name": "powercontext",
        "url": machine.mcp,
        "transport": "http",
        "core_endpoint": machine.core,
        "endpoint_source": "default",
    }
    assert set(report["agents"]) == set(AGENTS)
    common = {"cli", "installed", "model_traffic", "mcp_command", "legacy_plugin"}
    assert all(common <= set(entry) for entry in report["agents"].values())
    assert report["agents"]["codex"]["mcp_command"] == ["codex", "mcp", "add", "powercontext", "--url", machine.mcp]
    assert report["agents"]["generic"]["environment"] == {"OPENAI_BASE_URL": DEFAULT_MODELS, "OPENAI_API_KEY": "local"}


@pytest.mark.parametrize("agent", [*AGENTS, None])
def test_addresses_follow_the_core_registration_and_gateway_listen(machine: Machine, agent: str | None) -> None:
    machine.manager.register("http://127.0.0.1:17429")
    machine.gateway_env("PC_GATEWAY_LISTEN=0.0.0.0:9787\n")
    arguments = () if agent is None else (agent,)

    _, text = _run(*arguments)
    _, prompt = _run(*arguments, "--prompt")
    report = _json(*arguments)

    models, mcp = "http://127.0.0.1:9787/gateway/v1", "http://127.0.0.1:17429/mcp/"
    for output in (text, prompt):
        assert mcp in output
        assert machine.core not in output
        assert "127.0.0.1:8787" not in output
    if agent not in {"claude-code", "antigravity"}:
        assert models in text
    assert models in prompt
    assert report["gateway"]["base_url"] == models
    assert report["gateway"]["endpoint_source"] == "gateway.env"
    assert report["mcp"]["url"] == mcp
    assert report["mcp"]["endpoint_source"] == "registration"
    assert report["notices"] == []


def test_legacy_codex_plugin_turns_off_its_prompt_hooks_and_skips_a_second_mcp(machine: Machine) -> None:
    plugin = machine.home / ".codex" / "plugins" / "cache" / "powercontext-local" / "powercontext"
    plugin.mkdir(parents=True)

    _, output = _run("codex")

    commands = _commands(output)
    assert f"{LEGACY_CODEX_ENV} PC_GATEWAY_KEY=local codex --profile powercontext-gateway" in commands
    assert not any(command.startswith("codex mcp add") for command in commands)
    assert str(plugin) in output
    entry = _json("codex")["agents"]["codex"]
    assert entry["legacy_plugin"] == str(plugin)
    assert entry["environment"]["POWERCONTEXT_CODEX_PROMPT_RECALL"] == "false"
    assert entry["environment"]["POWERCONTEXT_CODEX_CAPTURE_PROMPTS"] == "false"


@pytest.mark.parametrize(
    ("agent", "plugin"),
    [
        ("antigravity", Path(".gemini/config/plugins/powercontext")),
        ("claude-code", Path(".claude/plugins/cache/powercontext-local/powercontext")),
    ],
)
def test_legacy_mcp_only_plugin_warns_against_registering_twice(machine: Machine, agent: str, plugin: Path) -> None:
    (machine.home / plugin).mkdir(parents=True)

    _, output = _run(agent)

    assert str(machine.home / plugin) in output
    assert "already registers the `powercontext` MCP server" in output
    assert _commands(output) == []
    assert _json(agent)["agents"][agent]["legacy_plugin"] == str(machine.home / plugin)


@pytest.mark.parametrize("agent", [*AGENTS, None])
def test_prompt_is_filled_with_real_addresses_and_rules(machine: Machine, agent: str | None) -> None:
    code, output = _run(*(() if agent is None else (agent,)), "--prompt")

    assert code == 0
    assert _unfilled(output.replace("$CODEX_HOME", "")) == []
    assert DEFAULT_MODELS in output
    assert machine.mcp in output
    assert "Do not read, print, or copy any key or credential file" in output
    assert "Do not install hooks, plugins, or extensions" in output
    for check in ("search_memory", "remember_memory", "pc status"):
        assert check in output
    assert len(output.splitlines()) <= 40


def test_prompt_explains_mcp_only_for_claude_code(machine: Machine) -> None:
    _, output = _run("claude-code", "--prompt")

    assert "Anthropic Messages API" in output
    assert f"claude mcp add --transport http --scope user powercontext {machine.mcp}" in output


def test_skill_prints_a_powercontext_connect_skill(machine: Machine) -> None:
    code, output = _run("--skill")

    assert code == 0
    frontmatter = output.split("---\n")[1]
    assert "name: powercontext-connect\n" in frontmatter
    assert "description: " in frontmatter
    # The legacy plugins install a skill with another name; this one must not replace it.
    assert "powercontext-project-context" not in output
    assert "pc link --json" in output
    assert machine.mcp in output
    assert _unfilled(output) == []


@pytest.mark.parametrize(
    "arguments",
    [
        ("--prompt", "--json"),
        ("--skill", "--json"),
        ("--prompt", "--skill"),
        ("codex", "--skill"),
        ("codex", "--model", " "),
        # --model only fills the Codex profile; anywhere else it would be silently ignored.
        ("--model", "m"),
        ("claude-code", "--model", "m"),
        ("generic", "--model", "m"),
        ("codex", "--prompt", "--model", "m"),
        ("--skill", "--model", "m"),
        ("--print-key", "codex"),
        ("--print-key", "--json"),
    ],
)
def test_conflicting_options_are_usage_errors(machine: Machine, arguments: tuple[str, ...]) -> None:
    code, _ = _run(*arguments)

    assert code == 2


def test_no_output_contains_a_key(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    machine.gateway_env(
        "PC_GATEWAY_LISTEN=127.0.0.1:8787\n"
        f"PC_GATEWAY_UPSTREAM_API_KEY={SECRETS[0]}\n"
        f"PC_GATEWAY_API_KEY={SECRETS[1]}\n"
        f"PC_GATEWAY_CORE_TOKEN={SECRETS[2]}\n"
    )
    (machine.config / "core.env").write_text(f"POWERCONTEXT_SERVER_AUTH_TOKEN={SECRETS[3]}\n")
    monkeypatch.setenv("OPENAI_API_KEY", SECRETS[4])
    monkeypatch.setenv("PC_GATEWAY_API_KEY", SECRETS[1])

    outputs = [
        _run(*agent, *option)[1]
        for agent in [(), *((name,) for name in AGENTS)]
        for option in [(), ("--prompt",), ("--json",)]
    ]
    outputs.append(_run("--skill")[1])

    for output in outputs:
        for secret in SECRETS:
            assert secret not in output
    # With a Gateway key, agents fetch it with `pc link --print-key` when they start.
    report = _json("codex")
    assert report["gateway"]["api_key_required"] is True
    assert report["gateway"]["api_key"] is None
    assert report["gateway"]["api_key_command"] == ["pc", "link", "--print-key"]
    assert report["agents"]["codex"]["environment"]["PC_GATEWAY_KEY"] is None
    assert report["agents"]["generic"]["environment"]["OPENAI_API_KEY"] is None
    launch = report["agents"]["codex"]["launch_command"]
    assert launch == 'PC_GATEWAY_KEY="$(pc link --print-key)" codex --profile powercontext-gateway'
    for output in outputs:
        assert "<gateway-api-key>" not in output


def test_unreadable_gateway_env_is_reported_without_its_content(machine: Machine) -> None:
    machine.config.mkdir()
    (machine.config / "gateway.env").write_bytes(b"PC_GATEWAY_API_KEY=" + SECRETS[1].encode() + b"\xff\n")

    code, output = _run("generic")

    assert code == 0
    assert SECRETS[1] not in output
    assert "were ignored" in output
    assert f"export OPENAI_BASE_URL={DEFAULT_MODELS}" in _commands(output)


def _snapshot(root: Path) -> dict[str, tuple[int, str]]:
    return {
        str(path.relative_to(root)): (path.stat().st_mode, hashlib.sha256(path.read_bytes()).hexdigest())
        if path.is_file()
        else (path.stat().st_mode, "")
        for path in sorted(root.rglob("*"))
    }


def test_link_writes_nothing(machine: Machine) -> None:
    machine.install_cli("codex")
    machine.install_cli("claude")
    machine.install_cli("agy")
    machine.gateway_env("PC_GATEWAY_LISTEN=127.0.0.1:8787\n")
    (machine.home / ".gemini" / "config" / "plugins" / "powercontext").mkdir(parents=True)
    before = _snapshot(machine.root)

    for agent in [(), *((name,) for name in AGENTS)]:
        for option in [(), ("--prompt",), ("--json",)]:
            assert _run(*agent, *option)[0] == 0
    assert _run("codex", "--model", "m")[0] == 0
    assert _run("--json", "--model", "m")[0] == 0
    assert _run("--skill")[0] == 0

    assert _snapshot(machine.root) == before


def _paste(machine: Machine, lines: list[str], then: str) -> str:
    """Run pasted lines in a POSIX shell whose PATH has only this machine's fake programs."""

    script = "\n".join([*lines, then])
    result = subprocess.run(
        ["/bin/sh", "-c", script], capture_output=True, text=True, check=True, env={"PATH": str(machine.bin)}
    )
    return result.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="pastes the commands into a POSIX shell")
def test_generic_variables_are_exported_so_the_agent_sees_them(machine: Machine) -> None:
    _, output = _run("generic")

    assignments = [line for line in _commands(output) if "=" in line and not line.startswith("{")]
    assert assignments
    assert all(line.startswith("export ") for line in assignments)
    machine.install_script("env", 'exec /usr/bin/env "$@"')
    seen = _paste(machine, assignments, "env")
    assert f"OPENAI_BASE_URL={DEFAULT_MODELS}" in seen.splitlines()
    assert "OPENAI_API_KEY=local" in seen.splitlines()


def test_print_key_prints_only_the_gateway_access_key(machine: Machine) -> None:
    machine.gateway_env(f"PC_GATEWAY_API_KEY={GATEWAY_KEY}\nPC_GATEWAY_UPSTREAM_API_KEY={SECRETS[0]}\n")

    result = CliRunner().invoke(app, ["link", "--print-key"])

    assert result.exit_code == 0
    assert result.stdout == f"{GATEWAY_KEY}\n"


@pytest.mark.parametrize("content", [None, "PC_GATEWAY_LISTEN=127.0.0.1:8787\n", "PC_GATEWAY_API_KEY=\n"])
def test_print_key_fails_when_the_gateway_has_no_access_key(machine: Machine, content: str | None) -> None:
    if content is not None:
        machine.gateway_env(content)

    result = CliRunner().invoke(app, ["link", "--print-key"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "PC_GATEWAY_API_KEY is not set" in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="pastes the commands into a POSIX shell")
def test_commands_with_a_gateway_key_paste_without_placeholders(machine: Machine) -> None:
    machine.gateway_env(f"PC_GATEWAY_API_KEY={GATEWAY_KEY}\n")
    # Stand-ins for the installed `pc` and `codex`: the key reaches Codex only through `pc link --print-key`.
    machine.install_script("pc", f'[ "$*" = "link --print-key" ] && echo {GATEWAY_KEY}')
    machine.install_script("codex", 'echo "key=$PC_GATEWAY_KEY args=$*"')
    machine.install_script("env", 'exec /usr/bin/env "$@"')

    _, codex_text = _run("codex")
    _, generic_text = _run("generic")
    launch = _json("codex")["agents"]["codex"]["launch_command"]

    assert "<" not in launch
    assert ">" not in launch
    assert launch in _commands(codex_text)
    assert _paste(machine, [launch], "").strip() == f"key={GATEWAY_KEY} args=--profile powercontext-gateway"
    exports = [line for line in _commands(generic_text) if line.startswith("export ")]
    assert 'export OPENAI_API_KEY="$(pc link --print-key)"' in exports
    assert f"OPENAI_API_KEY={GATEWAY_KEY}" in _paste(machine, exports, "env").splitlines()
    for output in (codex_text, generic_text, _run()[1], _run("--prompt")[1], _run("--skill")[1]):
        assert GATEWAY_KEY not in output
        assert "<gateway-api-key>" not in output
    assert '"$(pc link --print-key)"' in _run("--prompt")[1]


@pytest.mark.parametrize("agent", [None, "codex", "generic"])
def test_empty_machine_says_what_to_run_first(machine: Machine, agent: str | None) -> None:
    _, output = _run(*(() if agent is None else (agent,)))

    assert output.splitlines()[0] == NOT_SET_UP


def test_configured_gateway_drops_the_not_set_up_line(machine: Machine) -> None:
    machine.gateway_env("PC_GATEWAY_LISTEN=127.0.0.1:8787\n")

    _, output = _run("codex")

    assert NOT_SET_UP not in output
    assert f"Core is not running at its default address {machine.core}" in output


def test_running_core_is_not_reported_as_missing(
    machine: Machine, live_core: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Core started outside any service registration still answers on its default address.
    monkeypatch.setattr(endpoints, "DEFAULT_CORE_ENDPOINT", live_core)

    _, output = _run("codex")
    report = _json()

    assert NOT_SET_UP not in output
    assert "Core is not" not in output
    assert f"{live_core}/mcp/" in output
    assert all("Core" not in notice for notice in report["notices"])
