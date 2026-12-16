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

"""``pc link --write`` changes only what ``pc unlink`` can undo exactly, and ``pc unlink`` touches nothing else.

Fake ``codex``, ``claude`` and ``agy`` executables on a temporary PATH keep an MCP registry the way the real CLIs
do and record the arguments of every call. Like the real ones, ``codex`` and ``claude`` keep a separate registry for
each ``CODEX_HOME`` and ``CLAUDE_CONFIG_DIR``.
"""

from __future__ import annotations

import hashlib
import json
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import powercontext.service.adapters as service_adapters
from powercontext.cli.pc.app import app
from powercontext.service.model import NativeRegistration, RegistrationState

DEFAULT_MCP = "http://127.0.0.1:8000/mcp/"
MCP_AGENTS = ("codex", "claude-code", "antigravity")
CLI_NAMES = {"codex": "codex", "claude-code": "claude", "antigravity": "agy"}
SECRETS = ("sk-upstream-secret-0001", "gw-api-key-secret-0002", "core-token-secret-0003", "header-secret-0004")

# One script plays all three CLIs; it dispatches on its own file name. The registries live in $FAKE_AGENT_STATE.
# A registry value of ``stdio:<command>`` stands for a stdio server, which has a command and no URL.
# Codex treats CODEX_HOME=~/.codex like an unset CODEX_HOME and fails when CODEX_HOME is missing; Claude Code keeps
# its user settings elsewhere whenever CLAUDE_CONFIG_DIR is set.
FAKE_CLI = """\
import hashlib, json, os, sys
from pathlib import Path

cli = Path(sys.argv[0]).name
arguments = sys.argv[1:]
state = Path(os.environ["FAKE_AGENT_STATE"])
with (state / "calls.jsonl").open("a") as log:
    log.write(json.dumps([cli, *arguments]) + "\\n")
root = None
if cli == "codex" and os.environ.get("CODEX_HOME"):
    root = Path(os.environ["CODEX_HOME"]).resolve()
    if not root.is_dir():
        print(f"CODEX_HOME points to {root}, but that path does not exist", file=sys.stderr)
        sys.exit(1)
    root = None if root == (Path.home() / ".codex").resolve() else root
elif cli == "claude" and os.environ.get("CLAUDE_CONFIG_DIR"):
    root = Path(os.environ["CLAUDE_CONFIG_DIR"]).resolve()
suffix = "" if root is None else "-" + hashlib.sha256(str(root).encode()).hexdigest()[:12]
registry_path = state / f"{cli}{suffix}.json"
registry = json.loads(registry_path.read_text()) if registry_path.exists() else {}
if os.environ.get("FAKE_AGENT_FAIL") == cli:
    print("something broke", file=sys.stderr)
    sys.exit(3)

def save():
    registry_path.write_text(json.dumps(registry))

if arguments[:1] != ["mcp"]:
    sys.exit(2)
command, rest = arguments[1], arguments[2:]
if command == "add":
    if cli == "codex":
        registry[rest[0]] = rest[rest.index("--url") + 1]
    else:
        name, url = rest[-2], rest[-1]
        if cli == "claude" and name in registry:
            print(f"MCP server {name} already exists in user config", file=sys.stderr)
            sys.exit(1)
        registry[name] = url
    save()
elif command == "remove":
    name = rest[-1]
    if name not in registry:
        print(f"MCP server {name} not found", file=sys.stderr)
        sys.exit(1)
    del registry[name]
    save()
elif command == "list" and cli == "codex":
    print(json.dumps([{"name": name, "transport": {"type": "stdio", "command": url[6:], "args": []}
                       if url.startswith("stdio:") else {"type": "streamable_http", "url": url}}
                      for name, url in registry.items()]))
elif command == "list" and cli == "agy":
    if not registry:
        print("No MCP servers configured.")
    else:
        print("NAME          TYPE  STATUS   COMMAND/URL")
        for name, url in registry.items():
            kind, target = ("stdio", url[6:]) if url.startswith("stdio:") else ("http", url)
            print(f"{name:<13} {kind:<5} enabled  {target}")
elif command == "get" and cli == "claude":
    name = rest[-1]
    if name not in registry:
        print(f'No MCP server named "{name}". Configured servers: ' + ", ".join(registry))
        sys.exit(1)
    if registry[name].startswith("stdio:"):
        print(f"{name}:\\n  Scope: User config\\n  Type: stdio\\n  Command: {registry[name][6:]}\\n  Args: ")
    else:
        print(f"{name}:\\n  Scope: User config\\n  Type: http\\n  URL: {registry[name]}")
        print("  Headers:\\n    Authorization: Bearer header-secret-0004")
else:
    sys.exit(2)
"""


@dataclass
class Machine:
    root: Path
    home: Path
    config: Path
    bin: Path
    state: Path

    @property
    def ledger(self) -> Path:
        return self.config / "links.json"

    @property
    def profile(self) -> Path:
        return self.home / ".codex" / "powercontext-gateway.config.toml"

    def install(self, *agents: str) -> None:
        for agent in agents:
            executable = self.bin / CLI_NAMES[agent]
            executable.write_text(f"#!{sys.executable}\n{FAKE_CLI}")
            executable.chmod(0o755)

    def _registry_path(self, agent: str, root: Path | None) -> Path:
        suffix = "" if root is None else "-" + hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:12]
        return self.state / f"{CLI_NAMES[agent]}{suffix}.json"

    def registry(self, agent: str, root: Path | None = None) -> dict[str, str]:
        """The MCP servers of the default configuration, or of the one that ``CODEX_HOME`` etc. point to."""

        path = self._registry_path(agent, root)
        return json.loads(path.read_text()) if path.exists() else {}

    def register(self, agent: str, name: str, url: str, root: Path | None = None) -> None:
        self._registry_path(agent, root).write_text(json.dumps({**self.registry(agent, root), name: url}))

    def calls(self, agent: str | None = None, command: str | None = None) -> list[list[str]]:
        path = self.state / "calls.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        calls = [json.loads(line) for line in lines]
        return [
            call
            for call in calls
            if (agent is None or call[0] == CLI_NAMES[agent]) and (command is None or call[2:3] == [command])
        ]

    def records(self) -> list[dict[str, Any]]:
        return json.loads(self.ledger.read_text())["links"]

    def legacy_plugin(self, agent: str) -> Path:
        plugin = {
            "codex": self.home / ".codex" / "plugins" / "cache" / "market" / "powercontext",
            "claude-code": self.home / ".claude" / "plugins" / "cache" / "market" / "powercontext",
            "antigravity": self.home / ".gemini" / "config" / "plugins" / "powercontext",
        }[agent]
        plugin.mkdir(parents=True)
        return plugin


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    root = tmp_path.resolve()
    home, config, bin_dir, state = root / "home", root / "config", root / "bin", root / "state"
    for directory in (home, bin_dir, state):
        directory.mkdir()
    monkeypatch.setattr(
        service_adapters,
        "native_service_adapter",
        lambda: type(
            "Manager",
            (),
            {"inspect": lambda _self: NativeRegistration(RegistrationState.NOT_INSTALLED, None, None, None)},
        )(),
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("POWERCONTEXT_CONFIG_DIR", str(config))
    monkeypatch.setenv("POWERCONTEXT_HOME", str(root / "data"))
    monkeypatch.setenv("FAKE_AGENT_STATE", str(state))
    for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "POWERCONTEXT_CLIENT_API_TOKEN", "FAKE_AGENT_FAIL"):
        monkeypatch.delenv(name, raising=False)
    return Machine(root=root, home=home, config=config, bin=bin_dir, state=state)


def _pc(*arguments: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, list(arguments))
    return result.exit_code, result.output


def _write(agent: str, *extra: str) -> tuple[int, str]:
    model = ("--model", "qwen-plus") if agent == "codex" else ()
    return _pc("link", agent, "--write", *model, *extra)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_codex_write_creates_its_own_profile_adds_mcp_and_records_both(machine: Machine) -> None:
    machine.install("codex")

    code, output = _write("codex")

    assert code == 0, output
    profile = machine.profile.read_text()
    assert 'model = "qwen-plus"' in profile
    assert 'base_url = "http://127.0.0.1:8787/gateway/v1"' in profile
    assert 'env_key = "PC_GATEWAY_KEY"' in profile
    assert machine.calls("codex", "add") == [["codex", "mcp", "add", "powercontext", "--url", DEFAULT_MCP]]
    assert machine.registry("codex") == {"powercontext": DEFAULT_MCP}
    assert "PC_GATEWAY_KEY=local codex --profile powercontext-gateway" in output
    assert "pc unlink codex" in output
    # The ledger is private and holds exactly the two things pc created.
    assert stat.S_IMODE(machine.ledger.stat().st_mode) == 0o600
    records = {record["kind"]: record for record in machine.records()}
    assert records["file"]["path"] == str(machine.profile)
    assert records["file"]["sha256"] == _sha256(machine.profile)
    assert records["mcp-cli"] | {"created_at": None} == {
        "agent": "codex",
        "kind": "mcp-cli",
        "name": "powercontext",
        "cli": "codex",
        "url": DEFAULT_MCP,
        "path": None,
        "sha256": None,
        "created_at": None,
        # The default directory is recorded by its actual path, too.
        "config_root": str(machine.home / ".codex"),
    }
    # Nothing else in the Codex home: no config.toml edit, no hooks, no plugin copy.
    assert sorted(path.name for path in (machine.home / ".codex").iterdir()) == [machine.profile.name]


def test_repeated_write_changes_nothing(machine: Machine) -> None:
    machine.install("codex")
    assert _write("codex")[0] == 0
    before = (machine.profile.read_bytes(), machine.ledger.read_bytes())

    code, output = _write("codex")

    assert code == 0, output
    assert "unchanged" in output
    assert len(machine.calls("codex", "add")) == 1
    assert (machine.profile.read_bytes(), machine.ledger.read_bytes()) == before


@pytest.mark.parametrize("agent", MCP_AGENTS)
def test_mcp_server_that_pc_did_not_add_is_never_replaced(machine: Machine, agent: str) -> None:
    machine.install(agent)
    machine.register(agent, "powercontext", "http://10.0.0.5:9000/mcp/")

    code, output = _write(agent)

    assert code == 0, output
    assert "skipped" in output
    assert "did not add" in output
    assert machine.calls(agent, "add") == []
    assert machine.registry(agent) == {"powercontext": "http://10.0.0.5:9000/mcp/"}
    # Undoing must not remove the user's own server either.
    assert _pc("unlink", agent)[0] == 0
    assert machine.calls(agent, "remove") == []
    assert machine.registry(agent) == {"powercontext": "http://10.0.0.5:9000/mcp/"}


@pytest.mark.parametrize("agent", MCP_AGENTS)
def test_legacy_plugin_already_provides_mcp(machine: Machine, agent: str) -> None:
    machine.install(agent)
    plugin = machine.legacy_plugin(agent)

    code, output = _write(agent)

    assert code == 0, output
    assert str(plugin) in output
    assert machine.calls(agent, "add") == []
    assert machine.calls(agent, "list") == machine.calls(agent, "get") == []
    if agent == "codex":
        # The profile is still useful; the launch command turns off the plugin's own prompt recall.
        assert machine.profile.is_file()
        assert "POWERCONTEXT_CODEX_PROMPT_RECALL=false" in output


def test_profile_that_pc_did_not_write_is_refused_and_nothing_changes(machine: Machine) -> None:
    machine.install("codex")
    machine.profile.parent.mkdir(parents=True)
    machine.profile.write_text('model = "mine"\n')

    code, output = _write("codex")

    assert code == 1
    assert "refused" in output
    assert str(machine.profile) in output
    assert "Nothing was changed" in output
    assert f"mv {machine.profile} {machine.profile}.bak && pc link codex --write --model qwen-plus" in output
    assert machine.profile.read_text() == 'model = "mine"\n'
    assert machine.calls("codex", "add") == []
    assert not machine.ledger.exists()


def test_profile_saved_by_hand_from_the_printed_settings_is_adopted(machine: Machine) -> None:
    # Following `pc link codex`, the user saved the printed profile themselves before trying --write.
    machine.install("codex")
    code, output = _pc("link", "codex", "--model", "qwen-plus", "--json")
    assert code == 0, output
    machine.profile.parent.mkdir(parents=True)
    machine.profile.write_text(json.loads(output)["agents"]["codex"]["profile"] + "\n")
    saved = machine.profile.read_bytes()

    code, output = _write("codex")

    assert code == 0, output
    assert "unchanged" in output
    assert machine.profile.read_bytes() == saved
    assert machine.calls("codex", "add") == [["codex", "mcp", "add", "powercontext", "--url", DEFAULT_MCP]]
    file_record = next(record for record in machine.records() if record["kind"] == "file")
    assert file_record["sha256"] == _sha256(machine.profile)
    # Adopted as pc's own, so unlink removes it like a file pc created.
    assert _pc("unlink", "codex")[0] == 0
    assert not machine.profile.exists()


def test_profile_edited_after_write_is_kept_by_write_and_unlink(machine: Machine) -> None:
    machine.install("codex")
    assert _write("codex")[0] == 0
    edited = machine.profile.read_text() + 'model_reasoning_effort = "high"\n'
    machine.profile.write_text(edited)

    code, output = _pc("link", "codex", "--write", "--model", "qwen-max")
    assert code == 1
    assert "refused" in output
    assert machine.profile.read_text() == edited

    code, output = _pc("unlink", "codex")
    assert code == 0, output
    assert f"kept      {machine.profile}" in output
    assert machine.profile.read_text() == edited
    # The MCP server pc added is still removed; the edited file is now the user's and leaves the ledger.
    assert machine.calls("codex", "remove") == [["codex", "mcp", "remove", "powercontext"]]
    assert machine.records() == []


@pytest.mark.parametrize("agent", MCP_AGENTS)
def test_unlink_removes_exactly_what_was_written_and_repeats_safely(machine: Machine, agent: str) -> None:
    machine.install(agent)
    machine.register(agent, "other-server", "http://example.test/mcp/")
    assert _write(agent)[0] == 0

    code, output = _pc("unlink", agent)

    assert code == 0, output
    assert "removed" in output
    remove = {
        "codex": ["codex", "mcp", "remove", "powercontext"],
        "claude-code": ["claude", "mcp", "remove", "--scope", "user", "powercontext"],
        "antigravity": ["agy", "mcp", "remove", "powercontext"],
    }[agent]
    assert machine.calls(agent, "remove") == [remove]
    assert machine.registry(agent) == {"other-server": "http://example.test/mcp/"}
    assert not machine.profile.exists()
    assert machine.records() == []

    code, output = _pc("unlink", agent)
    assert code == 0, output
    assert "nothing to undo" in output
    assert len(machine.calls(agent, "remove")) == 1


def test_unlink_leaves_a_server_that_was_replaced_and_other_agents_alone(machine: Machine) -> None:
    machine.install("codex", "claude-code")
    assert _write("codex")[0] == 0
    assert _write("claude-code")[0] == 0
    machine.register("codex", "powercontext", "http://10.0.0.5:9000/mcp/")
    machine.profile.unlink()

    code, output = _pc("unlink", "codex")

    assert code == 0, output
    assert "now points to http://10.0.0.5:9000/mcp/" in output
    assert "already removed" in output
    assert machine.calls("codex", "remove") == []
    assert machine.registry("codex") == {"powercontext": "http://10.0.0.5:9000/mcp/"}
    assert [record["agent"] for record in machine.records()] == ["claude-code"]
    assert machine.registry("claude-code") == {"powercontext": DEFAULT_MCP}


@pytest.mark.parametrize("agent", MCP_AGENTS)
def test_unlink_leaves_a_server_that_was_replaced_by_a_stdio_server(machine: Machine, agent: str) -> None:
    machine.install(agent)
    assert _write(agent)[0] == 0
    machine.register(agent, "powercontext", "stdio:/usr/local/bin/my-memory")

    code, output = _pc("unlink", agent)

    assert code == 0, output
    assert "kept" in output
    assert "None" not in output
    assert machine.calls(agent, "remove") == []
    assert machine.registry(agent) == {"powercontext": "stdio:/usr/local/bin/my-memory"}
    assert all(record["kind"] != "mcp-cli" for record in machine.records())


def _config_dirs(machine: Machine) -> tuple[Path, Path]:
    first, second = machine.root / "agent-a", machine.root / "agent-b"
    first.mkdir()
    second.mkdir()
    return first, second


@pytest.mark.parametrize(("agent", "variable"), [("codex", "CODEX_HOME"), ("claude-code", "CLAUDE_CONFIG_DIR")])
def test_unlink_undoes_the_configuration_it_wrote_to_not_the_one_this_shell_selects(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, agent: str, variable: str
) -> None:
    first, second = _config_dirs(machine)
    machine.install(agent)
    monkeypatch.setenv(variable, str(first))
    assert _write(agent)[0] == 0
    # The user added the same server by hand to another configuration of the same agent.
    machine.register(agent, "powercontext", DEFAULT_MCP, root=second)
    monkeypatch.setenv(variable, str(second))

    code, output = _pc("unlink", agent)

    assert code == 0, output
    assert machine.registry(agent, root=second) == {"powercontext": DEFAULT_MCP}
    assert machine.registry(agent, root=first) == {}
    assert f"removed   MCP server `powercontext` ({CLI_NAMES[agent]} in {first})" in output
    assert not (first / "powercontext-gateway.config.toml").exists()
    assert machine.records() == []


def test_writes_to_two_codex_homes_are_recorded_and_undone_separately(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _config_dirs(machine)
    machine.install("codex")
    monkeypatch.setenv("CODEX_HOME", str(first))
    assert _write("codex")[0] == 0
    monkeypatch.setenv("CODEX_HOME", str(second))
    assert _write("codex")[0] == 0

    mcp = [record for record in machine.records() if record["kind"] == "mcp-cli"]
    assert len(mcp) == 2
    assert sorted(record["config_root"] for record in mcp) == [str(first), str(second)]
    assert (
        machine.registry("codex", root=first) == machine.registry("codex", root=second) == {"powercontext": DEFAULT_MCP}
    )
    # Writing again in either home finds its own record instead of a server pc did not add.
    code, output = _write("codex")
    assert code == 0, output
    assert "already added by pc" in output

    monkeypatch.delenv("CODEX_HOME")
    machine.register("codex", "powercontext", DEFAULT_MCP)
    code, output = _pc("unlink", "codex")

    assert code == 0, output
    assert output.count("removed") == 4
    assert machine.registry("codex", root=first) == machine.registry("codex", root=second) == {}
    assert machine.registry("codex") == {"powercontext": DEFAULT_MCP}
    assert not list(first.iterdir())
    assert not list(second.iterdir())
    assert machine.records() == []


def test_ledger_without_config_root_or_with_unknown_fields_is_still_read(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _ = _config_dirs(machine)
    machine.install("codex")
    machine.config.mkdir(mode=0o700)
    legacy = {"agent": "codex", "kind": "mcp-cli", "created_at": "2026-01-01T00:00:00+00:00"}
    links = [
        {**legacy, "name": "powercontext", "cli": "codex", "url": DEFAULT_MCP, "path": None, "sha256": None},
        {
            **legacy,
            "name": "powercontext",
            "cli": "codex",
            "url": DEFAULT_MCP,
            "config_root": str(first),
            "instance": {"added_by": "a later pc"},
            "note": 7,
        },
    ]
    machine.ledger.write_text(json.dumps({"schema_version": 1, "links": links}))
    machine.ledger.chmod(0o600)
    machine.register("codex", "powercontext", DEFAULT_MCP)
    machine.register("codex", "powercontext", DEFAULT_MCP, root=first)

    code, output = _pc("unlink")
    assert code == 0, output
    assert f"MCP server `powercontext` (codex in {first})" in output
    code, output = _pc("unlink", "--json")
    assert code == 0, output
    assert [link["config_root"] for link in json.loads(output)["links"]] == [None, str(first)]

    # A record without config_root is undone where this shell points Codex, as before.
    code, output = _pc("unlink", "codex")
    assert code == 0, output
    assert machine.registry("codex") == machine.registry("codex", root=first) == {}
    assert machine.records() == []


def test_failed_remove_keeps_the_record_for_a_later_retry(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    machine.install("antigravity")
    assert _write("antigravity")[0] == 0
    monkeypatch.setenv("FAKE_AGENT_FAIL", "agy")

    code, output = _pc("unlink", "antigravity")
    assert code == 1
    assert "failed" in output
    assert len(machine.records()) == 1

    monkeypatch.delenv("FAKE_AGENT_FAIL")
    assert _pc("unlink", "antigravity")[0] == 0
    assert machine.registry("antigravity") == {}
    assert machine.records() == []


def test_skill_output_is_written_recorded_and_undone(machine: Machine) -> None:
    target = machine.root / "skills"
    skill = target / "powercontext-connect" / "SKILL.md"

    code, output = _pc("link", "--skill", "--output", str(target))

    assert code == 0, output
    assert skill.read_text() == _pc("link", "--skill")[1]
    assert machine.records()[0] | {"created_at": None} == {
        "agent": "skill",
        "kind": "file",
        "path": str(skill),
        "sha256": _sha256(skill),
        "name": None,
        "cli": None,
        "url": None,
        "created_at": None,
        "config_root": None,
    }
    assert "pc unlink --skill" in output
    assert _pc("link", "--skill", "--output", str(target))[0] == 0

    code, output = _pc("unlink", "--skill")
    assert code == 0, output
    assert not skill.exists()
    assert not skill.parent.exists()
    assert target.is_dir()
    assert _pc("unlink", "--skill")[0] == 0


def test_skill_output_does_not_overwrite_a_file_pc_did_not_write(machine: Machine) -> None:
    skill = machine.root / "skills" / "powercontext-connect" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("my own skill\n")

    code, output = _pc("link", "--skill", "--output", str(machine.root / "skills"))

    assert code == 1
    assert "refused" in output
    assert skill.read_text() == "my own skill\n"
    assert not machine.ledger.exists()


def test_json_reports_and_no_secret_reaches_output_files_or_agent_arguments(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine.install(*MCP_AGENTS)
    machine.config.mkdir(mode=0o700)
    (machine.config / "core.env").write_text(
        f"POWERCONTEXT_SERVER_ACCESS_MODE=enforced\nPOWERCONTEXT_SERVER_AUTH_TOKEN={SECRETS[2]}\n"
    )
    (machine.config / "gateway.env").write_text(
        f"PC_GATEWAY_UPSTREAM_API_KEY={SECRETS[0]}\nPC_GATEWAY_API_KEY={SECRETS[1]}\n"
    )
    monkeypatch.setenv("POWERCONTEXT_CLIENT_API_TOKEN", SECRETS[2])
    machine.register("claude-code", "other-server", "http://example.test/mcp/")

    code, output = _write("codex", "--json")
    assert code == 0, output
    report = json.loads(output)
    assert report["ok"] is True
    assert {change["result"] for change in report["changes"]} == {"created", "added"}
    # Codex reads the token from the variable at run time; only the variable's name is passed and stored.
    assert machine.calls("codex", "add") == [
        [
            "codex",
            "mcp",
            "add",
            "powercontext",
            "--url",
            DEFAULT_MCP,
            "--bearer-token-env-var",
            "POWERCONTEXT_CLIENT_API_TOKEN",
        ]
    ]
    outputs = [output]

    # Claude Code and Antigravity could only store the token as a plain-text header, so pc refuses to write it.
    for agent in ("claude-code", "antigravity"):
        code, output = _write(agent, "--json")
        assert code == 1
        report = json.loads(output)
        assert report["ok"] is False
        assert report["changes"][0]["result"] == "refused"
        assert "$POWERCONTEXT_CLIENT_API_TOKEN" in report["changes"][0]["detail"]
        assert machine.calls(agent, "add") == []
        outputs.append(output)

    code, output = _write("codex", "--bearer-token-env", "MY_CORE_TOKEN", "--json")
    outputs.append(output)
    code, output = _pc("unlink", "--json")
    assert json.loads(output)["links"]
    outputs.append(output)
    code, output = _pc("unlink", "codex", "--json")
    assert code == 0
    assert {change["result"] for change in json.loads(output)["changes"]} == {"removed"}
    outputs.append(output)

    for text in outputs:
        for secret in SECRETS:
            assert secret not in text
    calls = (machine.state / "calls.jsonl").read_text()
    for secret in SECRETS:
        assert secret not in calls
    for path in [machine.ledger, *(machine.home.rglob("*"))]:
        if path.is_file():
            for secret in SECRETS:
                assert secret not in path.read_text()


def test_missing_agent_cli_or_damaged_ledger_changes_nothing(machine: Machine) -> None:
    code, output = _write("claude-code")
    assert code == 1
    assert "not found on PATH" in output
    assert not machine.config.exists()

    machine.install("codex")
    machine.config.mkdir(mode=0o700)
    machine.ledger.write_text("{not json")
    machine.ledger.chmod(0o600)
    code, output = _write("codex")
    assert code == 1
    assert machine.calls("codex") == []
    assert not machine.profile.exists()
    assert machine.ledger.read_text() == "{not json"
    assert _pc("unlink", "codex")[0] == 1


def test_ledger_behind_a_symbolic_link_is_not_followed(machine: Machine) -> None:
    machine.install("antigravity")
    machine.config.mkdir(mode=0o700)
    elsewhere = machine.root / "elsewhere.json"
    elsewhere.write_text('{"schema_version": 1, "links": []}\n')
    machine.ledger.symlink_to(elsewhere)

    code, _ = _write("antigravity")

    assert code == 1
    assert machine.calls("antigravity", "add") == []
    assert elsewhere.read_text() == '{"schema_version": 1, "links": []}\n'


def test_unlink_without_agent_lists_what_pc_wrote(machine: Machine) -> None:
    assert _pc("unlink") == (0, "# pc link has not written anything on this machine.\n")
    machine.install("codex")
    assert _write("codex")[0] == 0

    code, output = _pc("unlink")

    assert code == 0
    assert str(machine.profile) in output
    assert f"MCP server `powercontext` (codex in {machine.home / '.codex'})" in output
    assert machine.profile.exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ("link", "--write"),
        ("link", "generic", "--write"),
        ("link", "codex", "--write"),
        ("link", "codex", "--write", "--model", "m", "--prompt"),
        ("link", "--output", "dir"),
        ("link", "--skill", "--write"),
        ("link", "claude-code", "--bearer-token-env", "TOKEN"),
        ("link", "claude-code", "--write", "--bearer-token-env", "not a name"),
        ("unlink", "codex", "--skill"),
        ("unlink", "generic"),
    ],
)
def test_incomplete_or_conflicting_write_options_are_usage_errors(machine: Machine, arguments: tuple[str, ...]) -> None:
    machine.install(*MCP_AGENTS)

    code, _ = _pc(*arguments)

    assert code == 2
    assert machine.calls() == []
    assert not machine.config.exists()
