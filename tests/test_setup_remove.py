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

"""`powercontext setup <agent> --remove` undoes setup for one agent and keeps everything else."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

import pytest
from click.utils import strip_ansi
from typer.testing import CliRunner

from powercontext.cli import git_source
from powercontext.cli.app import create_cli
from powercontext.cli.installation import setup as install_plugin
from powercontext.cli.system import SetupError, doctor_app, setup_app
from tests.test_cli_workbuddy import _write_plugin as write_workbuddy_plugin
from tests.test_cli_zcode import _checkout as write_zcode_checkout
from tests.test_opencode_cli import _patch_opencode_runtime
from tests.test_opencode_cli import _write_plugin as write_opencode_plugin
from tests.test_pi_cli import _write_pi_package

REPOSITORY = Path(__file__).parents[1]


def _remove(*agents: str) -> tuple[int, dict[str, Any]]:
    result = CliRunner().invoke(create_cli([setup_app]), ["setup", *agents, "--remove", "--json"])
    return result.exit_code, json.loads(result.output)


def _doctor(agent: str) -> dict[str, Any]:
    result = CliRunner().invoke(create_cli([doctor_app]), ["doctor", agent, "--json"])
    return json.loads(result.output)["hosts"][agent]


def _saved_hosts(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))["hosts"]


@pytest.fixture
def client_config(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "clients.json"
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(path))
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    # Removal reads every agent's registrations before it deletes a checkout; keep those reads off the real home.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    # Removal deletes each host's stored credential; keep those paths off the real home too.
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(tmp_path / "opencode"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    # A saved DSH record without a home belongs to the default ~/.dsh; tests use that home under tmp_path.
    # Windows resolves the home from USERPROFILE and ignores HOME.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr("powercontext.cli.antigravity.antigravity_home", lambda: tmp_path / "antigravity")
    # Removal consults OpenCode whenever its CLI is on PATH; tests that use OpenCode fake the CLI themselves.
    monkeypatch.setattr("powercontext.cli.opencode.which", lambda _name: None)
    monkeypatch.chdir(tmp_path)
    return path


def _dsh_profiles(monkeypatch, home: Path, links: dict[str, dict[str, Path]], *, saved: str = "web") -> None:
    """Write DSH profiles that link packages to ``links`` and fake the DSH CLI that unregisters them."""
    from powercontext.cli import dsh, dsh_runtime
    from powercontext.client.transport_policy import client_config_file

    monkeypatch.setenv("DSH_HOME", str(home))
    for profile, packages in links.items():
        (home / "profiles" / profile).mkdir(parents=True)
        manifest = {"dependencies": {name: f"link:{path}" for name, path in packages.items()}}
        (home / "profiles" / profile / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
    path = client_config_file()
    config: dict[str, Any] = (
        json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"version": 1, "hosts": {}}
    )
    config["hosts"]["dsh"] = {"profile": saved}
    path.write_text(json.dumps(config), encoding="utf-8")

    def fake_dsh(*arguments: str, executable: str | None = None) -> str:
        match arguments:
            case ("plugin", "--profile", profile, "remove", name):
                manifest = json.loads((home / "profiles" / profile / "package.json").read_text(encoding="utf-8"))
                del manifest["dependencies"][name]
                (home / "profiles" / profile / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
            case _:
                raise AssertionError(arguments)
        return ""

    monkeypatch.setattr(dsh, "_run_dsh", fake_dsh)
    monkeypatch.setattr(dsh, "dsh_executable", lambda: "/usr/bin/dsh")
    monkeypatch.setattr(
        dsh_runtime,
        "resolve_dsh_target",
        lambda profile, _command: dsh_runtime.DshTarget(profile, "/usr/bin/dsh" if profile == "desktop" else None),
    )


def _install_opencode_from_github(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """Set OpenCode up from a GitHub source, which leaves a managed checkout behind its TUI entry."""
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setattr(git_source, "clone_github_source", lambda _source, _ref, target: write_opencode_plugin(target))
    _patch_opencode_runtime(tmp_path, monkeypatch, tmp_path / "unused", config)
    result = install_plugin("opencode", source="oceanbase/powercontext", ref="master")
    checkout = git_source.linked_checkout(Path(result["plugin_path"]))
    assert checkout is not None
    return config, checkout


def test_workbuddy_remove_undoes_setup_and_keeps_user_configuration(
    tmp_path: Path, monkeypatch, client_config: Path, server_checks
) -> None:
    from powercontext.cli.authorization import credential_path

    home = tmp_path / "workbuddy"
    monkeypatch.setenv("WORKBUDDY_HOME", str(home))
    monkeypatch.setenv("POWERCONTEXT_WORKBUDDY_AUTHORIZATION", "test-token")
    checkout = tmp_path / "checkout"
    write_workbuddy_plugin(checkout)
    home.mkdir()
    user_hook = {"hooks": [{"type": "command", "command": "echo mine"}]}
    (home / "settings.json").write_text(
        json.dumps({"theme": "dark", "hooks": {"UserPromptSubmit": [user_hook]}}), encoding="utf-8"
    )
    (home / "mcp.json").write_text(json.dumps({"mcpServers": {"other": {"url": "http://other"}}}), encoding="utf-8")
    (home / "hooks").mkdir()
    (home / "hooks" / "mine.py").write_text("# mine\n", encoding="utf-8")
    setup = CliRunner().invoke(create_cli([setup_app]), ["setup", "workbuddy", "--source", str(checkout)])
    assert setup.exit_code == 0, setup.output
    assert credential_path("workbuddy").is_file()
    assert "workbuddy" in _saved_hosts(client_config)

    code, payload = _remove("workbuddy")

    assert code == 0
    row = payload["hosts"]["workbuddy"]
    assert payload["ok"] is True
    assert (row["status"], row["removal"], row["ok"]) == ("ok", "removed", True)
    assert str(credential_path("workbuddy")) in row["result"]["removed"]
    settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert settings == {"theme": "dark", "hooks": {"UserPromptSubmit": [user_hook]}}
    assert json.loads((home / "mcp.json").read_text(encoding="utf-8")) == {
        "mcpServers": {"other": {"url": "http://other"}}
    }
    assert sorted(path.name for path in (home / "hooks").iterdir()) == ["mine.py"]
    assert not (home / "skills" / "powercontext-project-context").exists()
    assert not credential_path("workbuddy").exists()
    assert "workbuddy" not in _saved_hosts(client_config)
    assert {name: check["status"] for name, check in _doctor("workbuddy")["checks"].items()} == {
        "hooks": "failed",
        "settings": "failed",
        "mcp": "failed",
        "skill": "failed",
    }

    code, payload = _remove("workbuddy")

    assert code == 0
    assert payload["hosts"]["workbuddy"]["removal"] == "not_set_up"
    assert payload["hosts"]["workbuddy"]["host_registration"] == "checked"
    assert payload["hosts"]["workbuddy"]["result"] == {"removed": [], "notes": []}


@pytest.mark.parametrize(
    "hooks",
    [
        None,
        {"Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}]},
        {
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo mine"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}],
        },
    ],
    ids=["no-hooks", "other-event", "other-group"],
)
def test_workbuddy_remove_drops_the_containers_that_setup_created(
    hooks: dict[str, Any] | None, tmp_path: Path, monkeypatch, client_config: Path, server_checks
) -> None:
    home = tmp_path / "workbuddy"
    monkeypatch.setenv("WORKBUDDY_HOME", str(home))
    monkeypatch.setenv("POWERCONTEXT_WORKBUDDY_AUTHORIZATION", "test-token")
    checkout = tmp_path / "checkout"
    write_workbuddy_plugin(checkout)
    home.mkdir()
    initial = {"theme": "dark"} | ({"hooks": hooks} if hooks is not None else {})
    (home / "settings.json").write_text(json.dumps(initial), encoding="utf-8")
    setup = CliRunner().invoke(create_cli([setup_app]), ["setup", "workbuddy", "--source", str(checkout)])
    assert setup.exit_code == 0, setup.output

    code, payload = _remove("workbuddy")

    assert code == 0
    assert payload["hosts"]["workbuddy"]["removal"] == "removed"
    assert json.loads((home / "settings.json").read_text(encoding="utf-8")) == initial
    # Setup created mcp.json; removal never deletes a file, so it stays without the server mapping.
    assert json.loads((home / "mcp.json").read_text(encoding="utf-8")) == {}


def test_workbuddy_remove_keeps_same_named_hook_files_without_powercontext_setup(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    home = tmp_path / "workbuddy"
    monkeypatch.setenv("WORKBUDDY_HOME", str(home))
    (home / "hooks").mkdir(parents=True)
    (home / "hooks" / "prepared_context.py").write_text("# someone else's hook\n", encoding="utf-8")

    code, payload = _remove("workbuddy")

    assert code == 0
    assert payload["hosts"]["workbuddy"]["removal"] == "not_set_up"
    assert (home / "hooks" / "prepared_context.py").read_text(encoding="utf-8") == "# someone else's hook\n"


def test_pi_remove_unregisters_the_owned_package(
    tmp_path: Path, monkeypatch, client_config: Path, server_checks
) -> None:
    import powercontext.cli.pi as pi_cli
    from powercontext.cli.authorization import credential_path

    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    monkeypatch.setenv("POWERCONTEXT_PI_AUTHORIZATION", "test-token")
    monkeypatch.setattr(pi_cli, "which", lambda _name: "/usr/bin/pi")
    unrelated = tmp_path / "other-package"
    registered = {str(unrelated): unrelated}

    def fake_pi(command: str, *values: str) -> str:
        if command == "list":
            return "User packages:\n" + "".join(f"  {source}\n    {path}\n" for source, path in registered.items())
        if command == "install":
            registered[values[0]] = Path(values[0])
        elif command == "remove":
            registered.pop(values[0])  # Pi rejects removing an unknown source.
        return ""

    monkeypatch.setattr(pi_cli, "_run_pi", fake_pi)
    package = _write_pi_package(tmp_path / "checkout")
    setup = CliRunner().invoke(create_cli([setup_app]), ["setup", "pi", "--source", str(package)])
    assert setup.exit_code == 0, setup.output
    destination = tmp_path / "data" / "plugins" / "pi"
    assert str(destination) in registered

    for removal in ("removed", "not_set_up"):
        code, payload = _remove("pi")
        assert code == 0
        assert payload["hosts"]["pi"]["removal"] == removal

    assert registered == {str(unrelated): unrelated}
    assert not destination.exists()
    assert not credential_path("pi").exists()
    assert _doctor("pi")["checks"]["package"]["status"] == "failed"


def test_pi_remove_finds_a_registration_whose_package_directory_is_gone(
    tmp_path: Path, monkeypatch, client_config: Path, server_checks
) -> None:
    import os

    import powercontext.cli.pi as pi_cli

    agent = tmp_path / "pi" / "agent"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))
    monkeypatch.setenv("POWERCONTEXT_PI_AUTHORIZATION", "test-token")
    on_path = {"pi": True}
    monkeypatch.setattr(pi_cli, "which", lambda _name: "/usr/bin/pi" if on_path["pi"] else None)
    sources: list[str] = []

    def fake_pi(command: str, *values: str) -> str:
        # Pi stores a local package relative to its agent directory and resolves it only while the directory exists.
        if command == "list":
            lines = [
                f"  {source}\n" + (f"    {(agent / source).resolve()}\n" if (agent / source).is_dir() else "")
                for source in sources
            ]
            return "User packages:\n" + "".join(lines) if sources else "No packages installed.\n"
        target = Path(values[0]).resolve()
        if command == "install":
            sources.append(os.path.relpath(target, agent))
        elif command == "remove":
            matches = [source for source in sources if (agent / source).resolve() == target]
            if not matches:
                raise SetupError("not_installed")
            sources.remove(matches[0])
        return ""

    monkeypatch.setattr(pi_cli, "_run_pi", fake_pi)
    package = _write_pi_package(tmp_path / "checkout")
    setup = CliRunner().invoke(create_cli([setup_app]), ["setup", "pi", "--source", str(package)])
    assert setup.exit_code == 0, setup.output
    on_path["pi"] = False
    code, payload = _remove("pi")
    assert (code, payload["hosts"]["pi"]["host_registration"]) == (0, "not_checked")
    assert len(sources) == 1  # Pi still lists PowerContext's package, now without a directory.
    on_path["pi"] = True

    code, payload = _remove("pi")

    assert code == 0
    row = payload["hosts"]["pi"]
    assert (row["removal"], row["host_registration"]) == ("removed", "checked")
    assert sources == []
    code, payload = _remove("pi")
    assert (payload["hosts"]["pi"]["removal"], payload["hosts"]["pi"]["host_registration"]) == ("not_set_up", "checked")


def test_kimi_remove_keeps_other_registrations(tmp_path: Path, monkeypatch, client_config: Path, server_checks) -> None:
    from powercontext.cli import kimi_code

    home = tmp_path / "kimi"
    monkeypatch.setenv("KIMI_CODE_HOME", str(home))
    monkeypatch.delenv("POWERCONTEXT_KIMI_TOKEN", raising=False)
    monkeypatch.setattr(kimi_code, "kimi_executable", lambda: "kimi")
    registry = home / "plugins" / "installed.json"
    registry.parent.mkdir(parents=True)
    other = {"id": "other", "root": str(tmp_path / "other"), "enabled": True}
    registry.write_text(json.dumps({"version": 1, "plugins": [other]}), encoding="utf-8")
    install_plugin("kimi-code", source=str(REPOSITORY), scope_id="scope-1")

    for removal in ("removed", "not_set_up"):
        code, payload = _remove("kimi-code")
        assert code == 0
        assert payload["hosts"]["kimi-code"]["removal"] == removal

    assert json.loads(registry.read_text(encoding="utf-8"))["plugins"] == [other]
    assert not (home / "plugins" / "managed" / "powercontext").exists()
    assert "kimi-code" not in _saved_hosts(client_config)
    assert _doctor("kimi-code")["checks"]["plugin"]["detail"] == "not installed"


def test_antigravity_remove_undoes_setup_and_keeps_other_plugins(
    tmp_path: Path, monkeypatch, client_config: Path, server_checks
) -> None:
    import os

    from powercontext.cli import antigravity
    from powercontext.cli.authorization import credential_path

    home = tmp_path / "home" / ".gemini" / "config"
    monkeypatch.setattr(antigravity, "antigravity_home", lambda: home)
    monkeypatch.setattr(antigravity, "antigravity_executable", lambda: "agy")
    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION", "test-token")
    other_plugin = home / "plugins" / "other-plugin"
    other_plugin.mkdir(parents=True)
    (other_plugin / "plugin.json").write_text('{"name": "other"}\n', encoding="utf-8")
    (home / "config.json").write_text(json.dumps({"theme": "dark"}), encoding="utf-8")

    setup = CliRunner().invoke(create_cli([setup_app]), ["setup", "antigravity", "--source", str(REPOSITORY)])
    assert setup.exit_code == 0, setup.output
    assert antigravity.antigravity_plugin_dir().is_dir()
    assert credential_path("antigravity").is_file()
    assert "antigravity" in _saved_hosts(client_config)

    for removal in ("removed", "not_set_up"):
        code, payload = _remove("antigravity")
        assert code == 0
        assert payload["hosts"]["antigravity"]["removal"] == removal

    assert not antigravity.antigravity_plugin_dir().exists()
    assert not credential_path("antigravity").exists()
    assert "antigravity" not in _saved_hosts(client_config)
    assert (other_plugin / "plugin.json").is_file()
    assert json.loads((home / "config.json").read_text(encoding="utf-8")) == {"theme": "dark"}
    assert _doctor("antigravity")["checks"]["plugin"]["status"] == "failed"

    # Leftover credential + saved connection after `agy plugin uninstall` (or alongside a dev symlink) still clean up.
    _save_connection(client_config, "antigravity")
    dev_target = tmp_path / "dev-plugin"
    dev_target.mkdir()
    (dev_target / "antigravity_host.py").write_text("# dev\n", encoding="utf-8")
    has_symlink = False
    try:
        antigravity.antigravity_plugin_dir().symlink_to(dev_target, target_is_directory=True)
        has_symlink = True
    except OSError:
        if os.name != "nt":
            raise
    code, payload = _remove("antigravity")
    assert code == 0
    assert payload["hosts"]["antigravity"]["removal"] == "removed"
    assert not credential_path("antigravity").exists()
    assert _saved_hosts(client_config) == {"zcode": {}}
    if has_symlink:
        assert antigravity.antigravity_plugin_dir().is_symlink()
        assert (dev_target / "antigravity_host.py").is_file()


def test_zcode_remove_keeps_other_plugin_directories(
    tmp_path: Path, monkeypatch, client_config: Path, server_checks
) -> None:
    from powercontext.cli import zcode

    config_path = tmp_path / "home" / ".zcode" / "cli" / "config.json"
    monkeypatch.setattr(zcode, "zcode_config_file", lambda: config_path)
    monkeypatch.setattr(zcode, "zcode_executable", lambda: "zcode")
    config_path.parent.mkdir(parents=True)
    config_path.write_text(json.dumps({"model": "glm", "plugins": {"dirs": ["/other/plugin"]}}), encoding="utf-8")
    checkout = tmp_path / "checkout"
    write_zcode_checkout(checkout)
    install_plugin("zcode", source=str(checkout), ref="unused")

    for removal in ("removed", "not_set_up"):
        code, payload = _remove("zcode")
        assert code == 0
        assert payload["hosts"]["zcode"]["removal"] == removal

    assert json.loads(config_path.read_text(encoding="utf-8")) == {
        "model": "glm",
        "plugins": {"dirs": ["/other/plugin"], "enabled": True},
    }
    assert not zcode.zcode_plugin_dir().exists()
    assert _doctor("zcode")["checks"]["plugin"]["detail"] == "not registered"


@pytest.mark.parametrize("initial", [None, {"model": "glm"}], ids=["no-config", "no-plugins-table"])
def test_zcode_remove_drops_the_plugins_table_that_setup_created(
    initial: dict[str, Any] | None, tmp_path: Path, monkeypatch, client_config: Path, server_checks
) -> None:
    from powercontext.cli import zcode

    config_path = tmp_path / "home" / ".zcode" / "cli" / "config.json"
    monkeypatch.setattr(zcode, "zcode_config_file", lambda: config_path)
    monkeypatch.setattr(zcode, "zcode_executable", lambda: "zcode")
    config_path.parent.mkdir(parents=True)
    if initial is not None:
        config_path.write_text(json.dumps(initial), encoding="utf-8")
    checkout = tmp_path / "checkout"
    write_zcode_checkout(checkout)
    install_plugin("zcode", source=str(checkout), ref="unused")
    assert json.loads(config_path.read_text(encoding="utf-8"))["plugins"]["enabled"] is True

    code, payload = _remove("zcode")

    assert code == 0
    assert payload["hosts"]["zcode"]["removal"] == "removed"
    assert json.loads(config_path.read_text(encoding="utf-8")) == (initial or {})


@pytest.mark.parametrize(
    ("initial", "expected", "comments"),
    [
        (None, {"$schema": "https://opencode.ai/tui.json"}, []),
        ('{"theme": "dark"}\n', {"theme": "dark"}, []),
        (
            '// keep this comment\n{\n  "plugin": [], // mine\n  "theme": "dark",\n}\n',
            {"theme": "dark"},
            ["// keep this comment", "// mine"],
        ),
        # A comment that names "plugin" between the key and its array is part of the removed member.
        (
            '// keep this comment\n{"plugin": /* "plugin" entries */ [], "theme": "dark"}\n',
            {"theme": "dark"},
            ["// keep this comment"],
        ),
        (
            '// keep this comment\n{\n  "plugin": // "plugin" entries\n    [],\n  "theme": "dark"\n}\n',
            {"theme": "dark"},
            ["// keep this comment"],
        ),
        # Deleting a last member right after a comment can't be done safely, so the emptied array stays.
        (
            '{\n  "theme": "dark", // mine\n  // plugins\n  "plugin": []\n}\n',
            {"theme": "dark", "plugin": []},
            ["// mine", "// plugins"],
        ),
    ],
    ids=[
        "no-config",
        "no-plugin-key",
        "commented",
        "block-comment-in-member",
        "line-comment-in-member",
        "comment-before-last-member",
    ],
)
def test_opencode_remove_drops_the_plugin_array_that_it_empties(
    initial: str | None,
    expected: dict[str, Any],
    comments: list[str],
    tmp_path: Path,
    monkeypatch,
    client_config: Path,
) -> None:
    import powercontext.cli.opencode as opencode_cli

    config = tmp_path / "config"
    config.mkdir()
    if initial is not None:
        (config / "tui.jsonc").write_text(initial, encoding="utf-8")
    monkeypatch.setattr(git_source, "clone_github_source", lambda _source, _ref, target: write_opencode_plugin(target))
    _patch_opencode_runtime(tmp_path, monkeypatch, tmp_path / "unused", config)
    install_plugin("opencode", source="oceanbase/powercontext", ref="master")
    tui = next(path for path in (config / "tui.json", config / "tui.jsonc") if path.is_file())

    code, payload = _remove("opencode")

    assert code == 0
    assert payload["hosts"]["opencode"]["removal"] == "removed"
    text = tui.read_text(encoding="utf-8")
    assert json.loads(opencode_cli._strip_jsonc(text)) == expected
    assert all(comment in text for comment in comments)


def test_opencode_remove_refuses_an_edit_that_would_lose_comments(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    import powercontext.cli.opencode as opencode_cli

    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setattr(git_source, "clone_github_source", lambda _source, _ref, target: write_opencode_plugin(target))
    _patch_opencode_runtime(tmp_path, monkeypatch, tmp_path / "unused", config)
    install_plugin("opencode", source="oceanbase/powercontext", ref="master")
    tui = next(path for path in (config / "tui.json", config / "tui.jsonc") if path.is_file())
    entries = json.loads(opencode_cli._strip_jsonc(tui.read_text(encoding="utf-8")))["plugin"]
    # An escaped key name is valid JSONC that the in-place edits don't recognize.
    text = f'// keep this comment\n{{"\\u0070lugin": {json.dumps(entries)}}}\n'
    tui.write_text(text, encoding="utf-8")

    code, payload = _remove("opencode")

    assert code == 1
    row = payload["hosts"]["opencode"]
    assert row["status"] == "failed"
    assert "without losing its comments" in row["error"]
    assert tui.read_text(encoding="utf-8") == text
    assert (config / "plugins" / "powercontext-opencode.js").is_file()


def test_opencode_remove_keeps_user_tui_entries_and_deletes_its_checkout(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    import powercontext.cli.opencode as opencode_cli

    config = tmp_path / "config"
    (config / "plugins").mkdir(parents=True)
    (config / "plugins" / "mine.js").write_text("export default {}\n", encoding="utf-8")
    (config / "tui.jsonc").write_text(
        '// keep this comment\n{\n  "plugin": ["@mem9/opencode"], // trailing comment\n}\n', encoding="utf-8"
    )
    monkeypatch.setattr(git_source, "clone_github_source", lambda _source, _ref, target: write_opencode_plugin(target))
    _patch_opencode_runtime(tmp_path, monkeypatch, tmp_path / "unused", config)
    result = install_plugin("opencode", source="oceanbase/powercontext", ref="master")
    checkout = git_source.linked_checkout(Path(result["plugin_path"]))
    assert checkout is not None
    assert checkout.is_dir()

    for removal in ("removed", "not_set_up"):
        code, payload = _remove("opencode")
        assert code == 0
        assert payload["hosts"]["opencode"]["removal"] == removal

    text = (config / "tui.jsonc").read_text(encoding="utf-8")
    assert "// keep this comment" in text
    assert "// trailing comment" in text
    assert json.loads(opencode_cli._strip_jsonc(text))["plugin"] == ["@mem9/opencode"]
    assert sorted(path.name for path in (config / "plugins").iterdir()) == ["mine.js"]
    assert not (config / "skills" / "powercontext-project-context").exists()
    assert not checkout.exists()
    assert "opencode" not in _saved_hosts(client_config)


def _migrate_to_opencode_2(config: Path) -> str:
    """Copy the tui.json plugin entries into cli.json, as OpenCode 2's first start does."""
    import powercontext.cli.opencode as opencode_cli

    entries = json.loads(opencode_cli._strip_jsonc((config / "tui.json").read_text(encoding="utf-8")))["plugin"]
    text = f'{{\n  // migrated by OpenCode\n  "plugins": {json.dumps(["@mem9/opencode", *entries])},\n}}\n'
    (config / "cli.json").write_text(text, encoding="utf-8")
    return text


def test_opencode_2_setup_and_removal_leave_no_checkout_or_tui_entry(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    import powercontext.cli.opencode as opencode_cli

    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setattr(git_source, "clone_github_source", lambda _source, _ref, target: write_opencode_plugin(target))
    _patch_opencode_runtime(tmp_path, monkeypatch, tmp_path / "unused", config, "1.19.6")
    first = install_plugin("opencode", source="oceanbase/powercontext", ref="master")
    old_checkout = git_source.linked_checkout(Path(first["plugin_path"]))
    assert old_checkout is not None
    assert old_checkout.is_dir()
    _migrate_to_opencode_2(config)

    _patch_opencode_runtime(tmp_path, monkeypatch, tmp_path / "unused", config, "2.4.1")
    install_plugin("opencode", source="oceanbase/powercontext", ref="master")

    # The copies in the plugin directory are all OpenCode 2 loads, so no checkout stays behind.
    assert not old_checkout.exists()
    assert list((tmp_path / "data" / "checkouts").iterdir()) == []
    assert (config / "plugins" / "powercontext-opencode" / "tui.js").is_file()
    assert json.loads(opencode_cli._strip_jsonc((config / "cli.json").read_text(encoding="utf-8"))) == {
        "plugins": ["@mem9/opencode"]
    }
    assert "plugin" not in json.loads((config / "tui.json").read_text(encoding="utf-8"))

    code, payload = _remove("opencode")

    assert code == 0
    assert payload["hosts"]["opencode"]["removal"] == "removed"
    assert list((config / "plugins").iterdir()) == []
    assert not (config / "skills" / "powercontext-project-context").exists()
    assert "// migrated by OpenCode" in (config / "cli.json").read_text(encoding="utf-8")
    assert "opencode" not in _saved_hosts(client_config)


def test_opencode_2_setup_reports_a_checkout_it_keeps_for_another_agent(
    tmp_path: Path, monkeypatch, client_config: Path, server_checks
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setattr(git_source, "clone_github_source", lambda _source, _ref, target: write_opencode_plugin(target))
    _patch_opencode_runtime(tmp_path, monkeypatch, tmp_path / "unused", config, "1.19.6")
    first = install_plugin("opencode", source="oceanbase/powercontext", ref="master")
    checkout = git_source.linked_checkout(Path(first["plugin_path"]))
    assert checkout is not None
    # DSH was set up with --source pointing into OpenCode 1's checkout.
    plugin = checkout / "integrations" / "dsh" / "plugins" / "powercontext"
    plugin.mkdir(parents=True)
    _dsh_profiles(monkeypatch, tmp_path / "dsh", {"web": {"powercontext-dsh": plugin}})
    _patch_opencode_runtime(tmp_path, monkeypatch, tmp_path / "unused", config, "2.4.1")

    result = CliRunner().invoke(
        create_cli([setup_app]), ["setup", "opencode", "--source", "oceanbase/powercontext", "--ref", "master"]
    )

    assert result.exit_code == 0, result.output
    assert plugin.is_dir()
    assert (
        f"  note: Kept the source checkout {checkout} because it is still linked from DSH profile web."
        in result.output.splitlines()
    )


def test_opencode_removal_after_an_upgrade_to_opencode_2_drops_migrated_entries(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    import powercontext.cli.opencode as opencode_cli

    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setattr(git_source, "clone_github_source", lambda _source, _ref, target: write_opencode_plugin(target))
    _patch_opencode_runtime(tmp_path, monkeypatch, tmp_path / "unused", config, "1.19.6")
    result = install_plugin("opencode", source="oceanbase/powercontext", ref="master")
    checkout = git_source.linked_checkout(Path(result["plugin_path"]))
    assert checkout is not None
    _migrate_to_opencode_2(config)
    _patch_opencode_runtime(tmp_path, monkeypatch, tmp_path / "unused", config, "2.4.1")

    code, payload = _remove("opencode")

    assert code == 0
    assert payload["hosts"]["opencode"]["removal"] == "removed"
    removed = payload["hosts"]["opencode"]["result"]["removed"]
    assert f"{config / 'tui.json'} plugin" in removed
    assert f"{config / 'cli.json'} plugins" in removed
    assert not (config / "plugins" / "powercontext-opencode.js").exists()
    text = (config / "cli.json").read_text(encoding="utf-8")
    assert "// migrated by OpenCode" in text
    assert json.loads(opencode_cli._strip_jsonc(text)) == {"plugins": ["@mem9/opencode"]}
    assert not checkout.exists()


def _setup_opencode(checkout: Path):
    return CliRunner().invoke(create_cli([setup_app]), ["setup", "opencode", "--source", str(checkout)])


def test_opencode_2_setup_refuses_a_plugin_directory_beside_an_opencode_1_installation(
    tmp_path: Path, monkeypatch, client_config: Path, installed_agent_checks
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    checkout = tmp_path / "checkout"
    plugin = write_opencode_plugin(checkout)
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "1.19.6")
    assert _setup_opencode(checkout).exit_code == 0
    # The OpenCode 1 installation never created this directory, although its manifest sits beside it.
    directory = config / "plugins" / "powercontext-opencode"
    directory.mkdir()
    (directory / "custom-settings.json").write_text('{"mine": true}\n', encoding="utf-8")
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "2.4.1")

    result = _setup_opencode(checkout)

    assert result.exit_code == 1
    assert f"OpenCode plugin path {directory} already exists and is not owned by PowerContext" in (
        " ".join(result.output.split())
    )
    assert sorted(path.name for path in directory.iterdir()) == ["custom-settings.json"]
    assert (directory / "custom-settings.json").read_text(encoding="utf-8") == '{"mine": true}\n'
    assert (config / "plugins" / "powercontext-opencode.js").is_file()


def test_opencode_1_setup_and_removal_keep_a_plugin_directory_they_did_not_create(
    tmp_path: Path, monkeypatch, client_config: Path, installed_agent_checks
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    checkout = tmp_path / "checkout"
    plugin = write_opencode_plugin(checkout)
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "1.19.6")
    assert _setup_opencode(checkout).exit_code == 0
    directory = config / "plugins" / "powercontext-opencode"
    directory.mkdir()
    (directory / "index.js").write_text("mine\n", encoding="utf-8")

    result = _setup_opencode(checkout)

    assert result.exit_code == 0, result.output
    assert (directory / "index.js").read_text(encoding="utf-8") == "mine\n"

    code, payload = _remove("opencode")

    assert code == 0
    assert payload["hosts"]["opencode"]["removal"] == "removed"
    assert not (config / "plugins" / "powercontext-opencode.js").exists()
    assert not (config / "plugins" / ".powercontext-opencode.json").exists()
    assert (directory / "index.js").read_text(encoding="utf-8") == "mine\n"


def test_opencode_2_setup_and_removal_keep_user_files_in_the_plugin_directory(
    tmp_path: Path, monkeypatch, client_config: Path, installed_agent_checks
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    checkout = tmp_path / "checkout"
    plugin = write_opencode_plugin(checkout)
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "2.4.1")
    assert _setup_opencode(checkout).exit_code == 0
    directory = config / "plugins" / "powercontext-opencode"
    (directory / "custom-settings.json").write_text('{"mine": true}\n', encoding="utf-8")
    (plugin / "lib" / "index.js").write_text("export default {server, setup}\n", encoding="utf-8")

    result = _setup_opencode(checkout)

    assert result.exit_code == 0, result.output
    assert sorted(path.name for path in directory.iterdir()) == ["custom-settings.json", "index.js", "tui.js"]
    assert (directory / "index.js").read_text(encoding="utf-8") == "export default {server, setup}\n"

    code, payload = _remove("opencode")

    assert code == 0
    row = payload["hosts"]["opencode"]
    assert row["removal"] == "removed"
    assert sorted(path.name for path in directory.iterdir()) == ["custom-settings.json"]
    assert row["result"]["notes"] == [
        f"Kept {directory} because it holds files that PowerContext did not install: custom-settings.json."
    ]


def test_opencode_2_setup_and_removal_follow_the_files_an_earlier_release_recorded(
    tmp_path: Path, monkeypatch, client_config: Path, installed_agent_checks
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    checkout = tmp_path / "checkout"
    plugin = write_opencode_plugin(checkout)
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "2.4.1")
    assert _setup_opencode(checkout).exit_code == 0
    # An earlier release installed index.js and a helper, and recorded both; the user then added a file.
    directory = config / "plugins" / "powercontext-opencode"
    manifest_path = config / "plugins" / ".powercontext-opencode.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_path.write_text(json.dumps({**manifest, "plugin_directory": ["index.js", "helper.js"]}), encoding="utf-8")
    (directory / "tui.js").unlink()
    (directory / "helper.js").write_text("earlier release\n", encoding="utf-8")
    (directory / "custom-settings.json").write_text('{"mine": true}\n', encoding="utf-8")

    result = _setup_opencode(checkout)

    assert result.exit_code == 0, result.output
    assert sorted(path.name for path in directory.iterdir()) == ["custom-settings.json", "index.js", "tui.js"]
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["plugin_directory"] == ["index.js", "tui.js"]

    manifest_path.write_text(json.dumps({**manifest, "plugin_directory": ["index.js"]}), encoding="utf-8")
    refused = _setup_opencode(checkout)

    # The current release installs tui.js, which that release did not record, so the file is the user's.
    assert refused.exit_code == 1
    assert f"OpenCode plugin directory {directory} holds tui.js, which PowerContext did not install" in (
        " ".join(refused.output.split())
    )
    assert (directory / "tui.js").is_file()

    code, payload = _remove("opencode")

    assert code == 0
    assert sorted(path.name for path in directory.iterdir()) == ["custom-settings.json", "tui.js"]
    assert payload["hosts"]["opencode"]["result"]["notes"] == [
        f"Kept {directory} because it holds files that PowerContext did not install: custom-settings.json, tui.js."
    ]


def test_opencode_2_setup_and_removal_leave_a_plugin_directory_whose_files_were_not_recorded(
    tmp_path: Path, monkeypatch, client_config: Path, installed_agent_checks
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    checkout = tmp_path / "checkout"
    plugin = write_opencode_plugin(checkout)
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "2.4.1")
    assert _setup_opencode(checkout).exit_code == 0
    # A manifest beside the directory that does not record the directory's files.
    directory = config / "plugins" / "powercontext-opencode"
    manifest_path = config / "plugins" / ".powercontext-opencode.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del manifest["plugin_directory"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    refused = _setup_opencode(checkout)

    assert refused.exit_code == 1
    assert (
        f"OpenCode plugin path {directory} already exists and is not owned by PowerContext. "
        "Move or delete it, then run setup again."
    ) in " ".join(refused.output.split())
    assert sorted(path.name for path in directory.iterdir()) == ["index.js", "tui.js"]

    code, payload = _remove("opencode")

    assert code == 0
    assert payload["hosts"]["opencode"]["removal"] == "removed"
    assert sorted(path.name for path in directory.iterdir()) == ["index.js", "tui.js"]

    shutil.rmtree(directory)
    result = _setup_opencode(checkout)

    assert result.exit_code == 0, result.output
    assert sorted(path.name for path in directory.iterdir()) == ["index.js", "tui.js"]


class _FakeClaude:
    """Model the plugin state that the Claude Code CLI keeps, failing like it does on missing entries."""

    def __init__(self, cache: Path) -> None:
        self.cache = cache
        self.marketplaces: list[dict[str, Any]] = []
        self.plugins: list[dict[str, Any]] = []

    def __call__(self, *arguments: str) -> CompletedProcess[str]:  # noqa: C901 - one branch per modeled command.
        command = list(arguments)
        output = command[-1] == "--json"
        if output:
            command.pop()
        result: object = None
        match command:
            case ["plugin", "marketplace", "list"]:
                result = self.marketplaces
            case ["plugin", "list"]:
                result = self.plugins
            case ["plugin", "marketplace", "add", location, "--scope", "user"]:
                self.marketplaces.append({"name": "powercontext", "source": "directory", "path": location})
            case ["plugin", "marketplace", "update", _]:
                pass
            case ["plugin", "install" | "update", plugin_id, "--scope", "user"]:
                self.plugins = [item for item in self.plugins if item["id"] != plugin_id] + [
                    {
                        "id": plugin_id,
                        "version": "1.0.0",
                        "scope": "user",
                        "enabled": True,
                        "installPath": str(self.cache),
                    }
                ]
            case ["plugin", "uninstall", plugin_id, "--scope", "user"]:
                if not any(item["id"] == plugin_id for item in self.plugins):
                    raise SetupError("not_installed")
                self.plugins = [item for item in self.plugins if item["id"] != plugin_id]
            case ["plugin", "marketplace", "remove", name]:
                if not any(item["name"] == name for item in self.marketplaces):
                    raise SetupError("marketplace_not_found")
                self.marketplaces = [item for item in self.marketplaces if item["name"] != name]
            case _:
                raise AssertionError(command)
        return CompletedProcess(command, 0, json.dumps(result) if output else "", "")


@pytest.mark.parametrize(
    ("user_statusline", "uninstall_drops_options"),
    [(False, False), (True, False), (False, True)],
    ids=["plain", "user-statusline", "uninstall-drops-options"],
)
def test_claude_code_remove_keeps_user_settings(
    tmp_path: Path,
    monkeypatch,
    client_config: Path,
    server_checks,
    user_statusline: bool,
    uninstall_drops_options: bool,
) -> None:
    from powercontext.cli import system
    from powercontext.cli.authorization import credential_path

    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_AUTHORIZATION", "test-token")
    fake = _FakeClaude(tmp_path / "powercontext" / "plugins" / "claude-code")
    monkeypatch.setattr(system, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(system, "_run_claude", fake)
    if uninstall_drops_options:  # As Claude Code does, leaving the mapping that setup created empty.

        def uninstall(*arguments: str) -> CompletedProcess[str]:
            if arguments[:2] == ("plugin", "uninstall"):
                settings = json.loads((claude_home / "settings.json").read_text(encoding="utf-8"))
                del settings["pluginConfigs"][arguments[2]]
                (claude_home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
            return fake(*arguments)

        monkeypatch.setattr(system, "_run_claude", uninstall)
    claude_home.mkdir()
    statusline = {"type": "command", "command": "my-status"}
    initial = {"permissions": {"allow": ["Bash(ls)"]}} | ({"statusLine": statusline} if user_statusline else {})
    (claude_home / "settings.json").write_text(json.dumps(initial), encoding="utf-8")
    setup = CliRunner().invoke(create_cli([setup_app]), ["setup", "claude-code", "--source", str(REPOSITORY)])
    assert setup.exit_code == 0, setup.output

    for removal in ("removed", "not_set_up"):
        code, payload = _remove("claude-code")
        assert code == 0
        assert payload["hosts"]["claude-code"]["removal"] == removal

    assert (fake.plugins, fake.marketplaces) == ([], [])
    settings = json.loads((claude_home / "settings.json").read_text(encoding="utf-8"))
    assert settings == initial
    assert not credential_path("claude-code").exists()
    assert _doctor("claude-code")["checks"]["plugin"]["detail"] == "PowerContext plugin is not installed"


def test_claude_code_remove_keeps_marketplace_registered_in_another_project(
    tmp_path: Path, monkeypatch, client_config: Path, server_checks
) -> None:
    from powercontext.cli import system

    claude_home = tmp_path / "claude"
    registry_file = claude_home / "plugins" / "installed_plugins.json"
    registry_file.parent.mkdir(parents=True)
    registry_file.write_text(
        json.dumps({
            "version": 2,
            "plugins": {
                "powercontext@powercontext": [
                    {"scope": "project", "projectPath": str(tmp_path / "other-project"), "version": "1.0.0"}
                ]
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_AUTHORIZATION", "test-token")
    fake = _FakeClaude(tmp_path / "powercontext" / "plugins" / "claude-code")
    monkeypatch.setattr(system, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(system, "_run_claude", fake)
    (claude_home / "settings.json").write_text(json.dumps({}), encoding="utf-8")

    setup = CliRunner().invoke(create_cli([setup_app]), ["setup", "claude-code", "--source", str(REPOSITORY)])
    assert setup.exit_code == 0, setup.output

    code, payload = _remove("claude-code")
    assert code == 0
    assert payload["hosts"]["claude-code"]["removal"] == "removed"
    assert fake.plugins == []
    assert len(fake.marketplaces) == 1
    assert fake.marketplaces[0]["name"] == "powercontext"


def test_codex_remove_keeps_a_marketplace_that_offers_other_plugins(
    tmp_path: Path, monkeypatch, client_config: Path, server_checks
) -> None:
    from powercontext.cli import system
    from powercontext.cli.authorization import credential_path, write_stored_authorization

    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    shared = tmp_path / "shared-marketplace"
    (shared / ".agents" / "plugins").mkdir(parents=True)
    (shared / ".agents" / "plugins" / "marketplace.json").write_text(
        json.dumps({"name": "team", "plugins": [{"name": "powercontext"}, {"name": "linter"}]}), encoding="utf-8"
    )
    marketplaces = [{"name": "powercontext", "root": str(REPOSITORY)}, {"name": "team", "root": str(shared)}]
    installed = [
        {"name": "powercontext", "marketplaceName": "powercontext", "installed": True, "enabled": True},
        {"name": "powercontext", "marketplaceName": "team", "installed": True, "enabled": True},
    ]

    def fake_codex(*arguments: str) -> dict[str, Any]:
        match arguments:
            case ("plugin", "list"):
                return {"installed": list(installed), "available": []}
            case ("plugin", "remove", selector):
                installed[:] = [item for item in installed if f"{item['name']}@{item['marketplaceName']}" != selector]
            case ("plugin", "marketplace", "list"):
                return {"marketplaces": list(marketplaces)}
            case ("plugin", "marketplace", "remove", name):
                if not any(item["name"] == name for item in marketplaces):
                    raise SetupError("marketplace_not_configured")
                marketplaces[:] = [item for item in marketplaces if item["name"] != name]
            case _:
                raise AssertionError(arguments)
        return {}

    monkeypatch.setattr(system, "_codex_path_executable", lambda: "/usr/bin/codex")
    monkeypatch.setattr(system, "_run_codex_json", fake_codex)
    client_config.write_text(
        json.dumps({"version": 1, "hosts": {"codex": {"server_url": "http://127.0.0.1:8000"}, "pi": {}}}),
        encoding="utf-8",
    )
    write_stored_authorization(credential_path("codex"), server_url="http://127.0.0.1:8000", value="test-token")

    for removal in ("removed", "not_set_up"):
        code, payload = _remove("codex")
        assert code == 0
        assert payload["hosts"]["codex"]["removal"] == removal

    assert installed == []
    assert marketplaces == [{"name": "team", "root": str(shared)}]
    assert not credential_path("codex").exists()
    assert _saved_hosts(client_config) == {"pi": {}}
    assert _doctor("codex")["checks"]["plugin"]["detail"] == "PowerContext plugin is not installed"


def _register_dsh(profile: Path, *packages: str) -> None:
    profile.mkdir(parents=True, exist_ok=True)
    manifest = {"name": f"dsh-profile-{profile.name}", "dsh": {"profile": {"bundles": ["@deepseek-ai/dsh-base"]}}}
    manifest["dependencies"] = {name: f"link:/packages/{name}" for name in packages}
    manifest["dsh"]["profile"]["bundles"] += list(packages)
    (profile / "package.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_dsh_remove_keeps_shared_state_while_another_profile_uses_it(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    from powercontext.cli import dsh, dsh_runtime
    from powercontext.cli.authorization import credential_path, write_stored_authorization

    home = tmp_path / ".dsh"
    monkeypatch.setenv("DSH_HOME", str(home))
    web, desktop = home / "profiles" / "web", home / "profiles" / "desktop"
    _register_dsh(web, "powercontext-dsh", "powercontext-dsh-pet")
    _register_dsh(desktop, "powercontext-dsh")
    (web / "cordis.patch.yml").write_text("user: patch\n", encoding="utf-8")
    pet_state = web / ".powercontext-dsh-pet" / "bindings.json"
    pet_state.parent.mkdir()
    pet_state.write_text("{}", encoding="utf-8")
    skill = home / "skills" / "powercontext-project-context"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "<!-- POWERCONTEXT-GUIDANCE:START -->\nguidance\n<!-- POWERCONTEXT-GUIDANCE:END -->\n", encoding="utf-8"
    )
    client_config.write_text(json.dumps({"version": 1, "hosts": {"dsh": {"profile": "web"}}}), encoding="utf-8")
    write_stored_authorization(credential_path("dsh"), server_url="http://127.0.0.1:8000", value="test-token")
    removed_packages = []

    def fake_dsh(*arguments: str, executable: str | None = None) -> str:
        assert executable == "/usr/bin/dsh"
        match arguments:
            case ("plugin", "--profile", profile, "remove", name):
                manifest = json.loads((home / "profiles" / profile / "package.json").read_text(encoding="utf-8"))
                del manifest["dependencies"][name]  # pnpm fails for a package that is not a dependency.
                (home / "profiles" / profile / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
                removed_packages.append((profile, name))
            case _:
                raise AssertionError(arguments)
        return ""

    monkeypatch.setattr(dsh, "_run_dsh", fake_dsh)
    monkeypatch.setattr(dsh, "dsh_executable", lambda: "/usr/bin/dsh")
    # Desktop removal needs the Desktop-installed command, which this machine does not have.
    monkeypatch.setattr(
        dsh_runtime,
        "resolve_dsh_target",
        lambda profile, _command: dsh_runtime.DshTarget(profile, "/usr/bin/dsh" if profile == "desktop" else None),
    )

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", "dsh", "--remove"])

    assert result.exit_code == 0, result.output
    assert "dsh: ok (removed)" in result.output
    assert "note: PowerContext is still registered in DSH profile desktop" in result.output
    assert "`powercontext setup dsh --remove --profile desktop`" in result.output
    assert removed_packages == [("web", "powercontext-dsh-pet"), ("web", "powercontext-dsh")]
    assert (web / "cordis.patch.yml").read_text(encoding="utf-8") == "user: patch\n"
    assert pet_state.is_file()
    assert skill.is_dir()
    assert credential_path("dsh").is_file()
    assert "dsh" in _saved_hosts(client_config)

    code, payload = _remove("dsh")

    assert code == 0
    assert payload["hosts"]["dsh"]["removal"] == "not_set_up"
    assert payload["hosts"]["dsh"]["result"]["remaining_profiles"] == ["desktop"]

    code, payload = _remove("dsh", "--profile", "desktop")

    assert code == 0
    assert payload["hosts"]["dsh"]["removal"] == "removed"
    assert "remaining_profiles" not in payload["hosts"]["dsh"]["result"]
    assert removed_packages[2:] == [("desktop", "powercontext-dsh")]
    assert not skill.exists()
    assert not credential_path("dsh").exists()
    assert "dsh" not in _saved_hosts(client_config)


def _save_connection(client_config: Path, host: str) -> None:
    from powercontext.cli.authorization import credential_path, write_stored_authorization

    client_config.write_text(
        json.dumps({"version": 1, "hosts": {host: {"server_url": "http://127.0.0.1:8000"}, "zcode": {}}}),
        encoding="utf-8",
    )
    write_stored_authorization(credential_path(host), server_url="http://127.0.0.1:8000", value="test-token")


def _unavailable(*arguments: object, **_options: object) -> Any:
    raise AssertionError(arguments)  # The host CLI is not on PATH, so nothing may run it.


@pytest.mark.parametrize(("agent", "cli"), [("codex", "Codex"), ("claude-code", "Claude Code"), ("pi", "Pi")])
def test_remove_forgets_the_connection_when_the_host_cli_is_gone(
    tmp_path: Path, monkeypatch, client_config: Path, agent: str, cli: str
) -> None:
    import powercontext.cli.pi as pi_cli
    from powercontext.cli import system
    from powercontext.cli.authorization import credential_path

    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    monkeypatch.setattr(system, "_codex_path_executable", lambda: None)
    monkeypatch.setattr(system, "which", lambda _name: None)
    monkeypatch.setattr(pi_cli, "which", lambda _name: None)
    for module, name in ((system, "_run_codex_json"), (system, "_run_claude"), (pi_cli, "_run_pi")):
        monkeypatch.setattr(module, name, _unavailable)
    package = tmp_path / "data" / "plugins" / "pi"
    package.mkdir(parents=True)
    (package / ".powercontext-owned").write_text("", encoding="utf-8")
    _save_connection(client_config, agent)

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", agent, "--remove"])

    assert result.exit_code == 0, result.output
    assert f"{agent}: ok (removed; host registration not checked)" in result.output
    assert f"note: {cli} CLI is not on PATH" in result.output
    assert not credential_path(agent).exists()
    assert _saved_hosts(client_config) == {"zcode": {}}
    assert package.exists() is (agent != "pi")

    code, payload = _remove(agent)

    assert code == 0
    row = payload["hosts"][agent]
    assert (row["removal"], row["host_registration"]) == ("not_set_up", "not_checked")
    assert row["result"]["notes"][0].startswith(f"{cli} CLI is not on PATH")


def test_opencode_remove_without_its_cli_forgets_the_connection(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    import powercontext.cli.opencode as opencode_cli
    from powercontext.cli.authorization import credential_path, write_stored_authorization

    config, checkout = _install_opencode_from_github(tmp_path, monkeypatch)
    write_stored_authorization(credential_path("opencode"), server_url="http://127.0.0.1:8000", value="test-token")
    run_opencode = opencode_cli._run_opencode

    def missing(*_arguments: str, **_options: object) -> str:
        raise SetupError("OpenCode CLI is not installed or is not on PATH.")  # noqa: TRY003

    monkeypatch.setattr(opencode_cli, "_run_opencode", missing)

    code, payload = _remove("opencode")

    assert code == 0
    row = payload["hosts"]["opencode"]
    assert (row["removal"], row["host_registration"]) == ("removed", "not_checked")
    assert row["result"]["notes"][0].startswith(
        "Cannot locate OpenCode's configuration directory (OpenCode CLI is not installed or is not on PATH)"
    )
    assert not credential_path("opencode").exists()
    assert "opencode" not in _saved_hosts(client_config)
    assert (config / "plugins" / "powercontext-opencode.js").is_file()
    assert checkout.is_dir()

    monkeypatch.setattr(opencode_cli, "_run_opencode", run_opencode)
    code, payload = _remove("opencode")

    assert code == 0
    assert payload["hosts"]["opencode"]["removal"] == "removed"
    assert not (config / "plugins" / "powercontext-opencode.js").exists()
    assert not checkout.exists()


@pytest.mark.parametrize("value", ["Bearer test-token", "Bearer my-own-token"], ids=["setup-value", "user-value"])
def test_codex_remove_clears_the_desktop_value_without_client_settings(
    value: str, tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    # Windows only: setup copies the token into the user environment for Codex Desktop. Model that environment here.
    from powercontext.cli import authorization as authorization_cli
    from powercontext.cli import system
    from powercontext.cli.authorization import credential_path, write_stored_authorization

    name = "POWERCONTEXT_CODEX_AUTHORIZATION"
    environment = {name: value}

    def clear(expected: str) -> bool:
        if environment.get(name) != authorization_cli.normalize_authorization(expected):
            return False
        del environment[name]
        return True

    monkeypatch.setattr(authorization_cli, "read_codex_desktop_authorization", lambda: environment.get(name))
    monkeypatch.setattr(authorization_cli, "clear_codex_desktop_authorization", clear)
    monkeypatch.setattr(system, "_codex_path_executable", lambda: None)
    write_stored_authorization(credential_path("codex"), server_url="http://127.0.0.1:8000", value="test-token")

    code, payload = _remove("codex")

    assert code == 0
    result = payload["hosts"]["codex"]["result"]
    assert not credential_path("codex").exists()
    if value == "Bearer test-token":
        assert environment == {}
        assert f"Windows user environment {name}" in result["removed"]
    else:
        assert environment == {name: value}
        assert any(
            note.startswith(f"The Windows user environment value {name} can't be matched") for note in result["notes"]
        )


def test_remove_keeps_the_credential_while_the_client_settings_are_invalid(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    import powercontext.cli.pi as pi_cli
    from powercontext.cli.authorization import credential_path

    monkeypatch.setattr(pi_cli, "which", lambda _name: None)
    _save_connection(client_config, "pi")
    client_config.write_text(json.dumps({"version": 2, "hosts": {"pi": {}}}), encoding="utf-8")

    code, payload = _remove("pi")

    assert code == 1
    assert payload["hosts"]["pi"]["status"] == "failed"
    assert credential_path("pi").is_file()


def test_claude_code_remove_without_its_cli_keeps_plugin_options(
    tmp_path: Path, monkeypatch, client_config: Path, server_checks
) -> None:
    from powercontext.cli import system

    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_AUTHORIZATION", "test-token")
    monkeypatch.setattr(system, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(system, "_run_claude", _FakeClaude(tmp_path / "powercontext" / "plugins" / "claude-code"))
    setup = CliRunner().invoke(create_cli([setup_app]), ["setup", "claude-code", "--source", str(REPOSITORY)])
    assert setup.exit_code == 0, setup.output
    options = json.loads((claude_home / "settings.json").read_text(encoding="utf-8"))["pluginConfigs"]
    monkeypatch.setattr(system, "which", lambda _name: None)
    monkeypatch.setattr(system, "_run_claude", _unavailable)

    code, payload = _remove("claude-code")

    assert code == 0
    assert payload["hosts"]["claude-code"]["host_registration"] == "not_checked"
    settings = json.loads((claude_home / "settings.json").read_text(encoding="utf-8"))
    assert "statusLine" not in settings
    assert settings["pluginConfigs"] == options


def test_dsh_remove_keeps_a_checkout_that_another_profile_links_into(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    # Web was set up from a GitHub source; Desktop was then set up with --source pointing into Web's checkout.
    checkout = tmp_path / "data" / "checkouts" / "0123abcd"
    plugin = checkout / "integrations" / "dsh" / "plugins" / "powercontext"
    plugin.mkdir(parents=True)
    _dsh_profiles(
        monkeypatch,
        tmp_path / ".dsh",
        {
            "web": {"powercontext-dsh": plugin, "powercontext-dsh-pet": plugin.parent / "dsh-pet"},
            "desktop": {"powercontext-dsh": plugin},
        },
    )

    code, payload = _remove("dsh")

    assert code == 0
    row = payload["hosts"]["dsh"]
    assert (row["removal"], row["host_registration"]) == ("removed", "checked")
    assert row["result"]["remaining_profiles"] == ["desktop"]
    assert checkout.is_dir()
    assert str(checkout) not in row["result"]["removed"]
    assert (
        f"Kept the source checkout {checkout} because it is still linked from DSH profile desktop."
        in (row["result"]["notes"])
    )

    code, payload = _remove("dsh", "--profile", "desktop")

    assert code == 0
    row = payload["hosts"]["dsh"]
    assert row["removal"] == "removed"
    assert not checkout.exists()
    assert str(checkout) in row["result"]["removed"]
    assert not any(note.startswith("Kept the source checkout") for note in row["result"]["notes"])


def test_dsh_remove_keeps_a_checkout_that_another_dsh_home_links_into(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    # The default home was set up from a GitHub source; a provider home then pointed --source into that checkout.
    checkout = tmp_path / "data" / "checkouts" / "0123abcd"
    plugin = checkout / "integrations" / "dsh" / "plugins" / "powercontext"
    plugin.mkdir(parents=True)
    provider = tmp_path / "Lody" / "dsh" / "providers" / "powercontext"
    _register_dsh(provider / "profiles" / "lody-acp", "powercontext-dsh")
    manifest = provider / "profiles" / "lody-acp" / "package.json"
    manifest.write_text(
        json.dumps({**json.loads(manifest.read_text()), "dependencies": {"powercontext-dsh": f"link:{plugin}"}}),
        encoding="utf-8",
    )
    _dsh_profiles(monkeypatch, tmp_path / ".dsh", {"web": {"powercontext-dsh": plugin}})
    monkeypatch.delenv("DSH_HOME")
    settings = json.loads(client_config.read_text(encoding="utf-8"))
    settings["hosts"]["dsh"]["homes"] = {str(provider.resolve()): {"profile": "lody-acp"}}
    client_config.write_text(json.dumps(settings), encoding="utf-8")

    code, payload = _remove("dsh")

    assert code == 0
    row = payload["hosts"]["dsh"]
    assert row["removal"] == "removed"
    assert checkout.is_dir()
    assert str(checkout) not in row["result"]["removed"]
    assert (
        f"Kept the source checkout {checkout} because it is still linked from DSH profile lody-acp in DSH home "
        f"{provider.resolve()}." in row["result"]["notes"]
    )
    assert _saved_hosts(client_config)["dsh"]["homes"] == {str(provider.resolve()): {"profile": "lody-acp"}}


def test_opencode_remove_keeps_a_checkout_that_a_dsh_profile_links_into(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    config, checkout = _install_opencode_from_github(tmp_path, monkeypatch)
    # DSH was set up with --source pointing into OpenCode's checkout.
    plugin = checkout / "integrations" / "dsh" / "plugins" / "powercontext"
    plugin.mkdir(parents=True)
    _dsh_profiles(monkeypatch, tmp_path / ".dsh", {"web": {"powercontext-dsh": plugin}})

    code, payload = _remove("opencode")

    assert code == 0
    row = payload["hosts"]["opencode"]
    assert row["removal"] == "removed"
    assert plugin.is_dir()
    assert str(checkout) not in row["result"]["removed"]
    assert row["result"]["notes"] == [
        f"Kept the source checkout {checkout} because it is still linked from DSH profile web."
    ]
    assert not (config / "plugins" / "powercontext-opencode.js").exists()
    assert "opencode" not in _saved_hosts(client_config)


def test_dsh_remove_keeps_a_checkout_that_opencodes_tui_entry_links_into(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    _config, checkout = _install_opencode_from_github(tmp_path, monkeypatch)
    plugin = checkout / "integrations" / "dsh" / "plugins" / "powercontext"
    plugin.mkdir(parents=True)
    _dsh_profiles(monkeypatch, tmp_path / ".dsh", {"web": {"powercontext-dsh": plugin}})

    code, payload = _remove("dsh")

    assert code == 0
    row = payload["hosts"]["dsh"]
    assert row["removal"] == "removed"
    assert (checkout / "integrations" / "opencode" / "plugins" / "powercontext" / "lib" / "tui.js").is_file()
    assert str(checkout) not in row["result"]["removed"]
    assert (
        f"Kept the source checkout {checkout} because it is still linked from OpenCode's TUI config."
        in (row["result"]["notes"])
    )
    assert "dsh" not in _saved_hosts(client_config)


@pytest.mark.parametrize("saved", [True, False], ids=["saved-connection", "unsaved-connection"])
def test_opencode_remove_keeps_a_checkout_that_a_remaining_tui_entry_links_into(
    saved: bool, tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    import powercontext.cli.opencode as opencode_cli

    config, checkout = _install_opencode_from_github(tmp_path, monkeypatch)
    other = checkout / "other-tui.js"
    other.write_text("export default {}\n", encoding="utf-8")
    tui = config / "tui.json"
    payload = json.loads(tui.read_text(encoding="utf-8"))
    payload["plugin"].append(other.as_uri())
    tui.write_text(json.dumps(payload), encoding="utf-8")
    if not saved:  # For example, the Client settings were reset after setup.
        settings = json.loads(client_config.read_text(encoding="utf-8"))
        del settings["hosts"]["opencode"]
        client_config.write_text(json.dumps(settings), encoding="utf-8")

    code, result = _remove("opencode")

    assert code == 0
    row = result["hosts"]["opencode"]
    assert row["removal"] == "removed"
    assert json.loads(opencode_cli._strip_jsonc(tui.read_text(encoding="utf-8")))["plugin"] == [other.as_uri()]
    assert other.is_file()
    assert str(checkout) not in row["result"]["removed"]
    assert row["result"]["notes"] == [
        f"Kept the source checkout {checkout} because it is still linked from OpenCode's TUI config."
    ]


def test_dsh_remove_after_opencode_keeps_a_checkout_that_a_remaining_tui_entry_loads(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    # OpenCode's own removal drops its saved connection; DSH's later removal must still see OpenCode's other entry.
    from powercontext.cli import dsh

    config, checkout = _install_opencode_from_github(tmp_path, monkeypatch)
    other = checkout / "other-tui.js"
    other.write_text("export default {}\n", encoding="utf-8")
    tui = config / "tui.json"
    payload = json.loads(tui.read_text(encoding="utf-8"))
    payload["plugin"].append(other.as_uri())
    tui.write_text(json.dumps(payload), encoding="utf-8")
    plugin = checkout / "integrations" / "dsh" / "plugins" / "powercontext"
    plugin.mkdir(parents=True)
    _dsh_profiles(monkeypatch, tmp_path / ".dsh", {"web": {"powercontext-dsh": plugin}})

    code, payload = _remove("opencode")

    assert code == 0
    assert checkout.is_dir()
    assert "opencode" not in _saved_hosts(client_config)
    monkeypatch.setattr(dsh, "_removal_command", lambda _target: None)

    code, payload = _remove("dsh")

    assert code == 0
    row = payload["hosts"]["dsh"]
    assert (row["removal"], row["host_registration"]) == ("removed", "not_checked")
    assert other.is_file()
    assert str(checkout) not in row["result"]["removed"]
    assert (
        f"Kept the source checkout {checkout} because it is still linked from OpenCode's TUI config."
        in row["result"]["notes"]
    )


def test_dsh_remove_keeps_a_checkout_while_a_saved_opencode_cannot_be_located(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    checkout = tmp_path / "data" / "checkouts" / "0123abcd"
    plugin = checkout / "integrations" / "dsh" / "plugins" / "powercontext"
    plugin.mkdir(parents=True)
    _dsh_profiles(monkeypatch, tmp_path / ".dsh", {"web": {"powercontext-dsh": plugin}})
    settings = json.loads(client_config.read_text(encoding="utf-8"))
    settings["hosts"]["opencode"] = {"server_url": "http://127.0.0.1:8000"}
    client_config.write_text(json.dumps(settings), encoding="utf-8")

    code, payload = _remove("dsh")

    assert code == 0
    assert checkout.is_dir()
    assert any(
        note.startswith(f"Kept the source checkout {checkout} because OpenCode's TUI config could not be located")
        for note in payload["hosts"]["dsh"]["result"]["notes"]
    )


@pytest.mark.parametrize("removed", ["opencode", "dsh"])
def test_remove_keeps_a_checkout_that_another_dsh_package_links_into(
    removed: str, tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    # Another DSH plugin was linked from the same checkout, by the profile being removed from or for OpenCode's.
    if removed == "opencode":
        _config, checkout = _install_opencode_from_github(tmp_path, monkeypatch)
        packages: dict[str, Path] = {}
    else:
        checkout = tmp_path / "data" / "checkouts" / "0123abcd"
        plugin = checkout / "integrations" / "dsh" / "plugins" / "powercontext"
        plugin.mkdir(parents=True)
        packages = {"powercontext-dsh": plugin}
    other = checkout / "other-dsh-plugin"
    other.mkdir()
    _dsh_profiles(monkeypatch, tmp_path / ".dsh", {"web": {**packages, "other-plugin": other}})

    code, payload = _remove(removed)

    assert code == 0
    row = payload["hosts"][removed]
    assert row["removal"] == "removed"
    assert other.is_dir()
    assert str(checkout) not in row["result"]["removed"]
    assert (
        f"Kept the source checkout {checkout} because it is still linked from DSH profile web."
        in (row["result"]["notes"])
    )
    manifest = json.loads((tmp_path / ".dsh" / "profiles" / "web" / "package.json").read_text(encoding="utf-8"))
    assert manifest["dependencies"] == {"other-plugin": f"link:{other}"}


@pytest.mark.parametrize("host", ["codex", "claude-code"])
def test_dsh_remove_keeps_a_checkout_that_a_local_marketplace_points_into(
    host: str, tmp_path: Path, client_config: Path, monkeypatch
) -> None:
    # Both hosts keep reading a local marketplace root after install; Codex's plugin commands fail once it is gone.
    checkout = tmp_path / "data" / "checkouts" / "0123abcd"
    plugin = checkout / "integrations" / "dsh" / "plugins" / "powercontext"
    plugin.mkdir(parents=True)
    _dsh_profiles(monkeypatch, tmp_path / ".dsh", {"web": {"powercontext-dsh": plugin}})
    if host == "codex":
        (tmp_path / "codex").mkdir()
        (tmp_path / "codex" / "config.toml").write_text(
            f'[marketplaces.powercontext]\nsource_type = "local"\nsource = "{checkout}"\n', encoding="utf-8"
        )
        user = "Codex marketplace powercontext"
    else:
        (tmp_path / "claude" / "plugins").mkdir(parents=True)
        marketplaces = {"powercontext": {"source": {"source": "directory", "path": str(checkout)}}}
        (tmp_path / "claude" / "plugins" / "known_marketplaces.json").write_text(
            json.dumps(marketplaces), encoding="utf-8"
        )
        user = "Claude Code marketplace powercontext"

    code, payload = _remove("dsh")

    assert code == 0
    assert checkout.is_dir()
    assert (
        f"Kept the source checkout {checkout} because it is still linked from {user}."
        in (payload["hosts"]["dsh"]["result"]["notes"])
    )


@pytest.mark.parametrize(
    ("removed", "broken"),
    [("dsh", "opencode-tui"), ("dsh", "dsh-profile"), ("dsh", "dsh-profile-array"), ("opencode", "dsh-profile")],
)
def test_remove_keeps_a_checkout_when_another_agents_state_cannot_be_read(
    removed: str, broken: str, tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    if removed == "opencode" or broken == "opencode-tui":
        config, checkout = _install_opencode_from_github(tmp_path, monkeypatch)
    else:
        config, checkout = tmp_path / "config", tmp_path / "data" / "checkouts" / "0123abcd"
    plugin = checkout / "integrations" / "dsh" / "plugins" / "powercontext"
    plugin.mkdir(parents=True)
    home = tmp_path / ".dsh"
    _dsh_profiles(monkeypatch, home, {"web": {"powercontext-dsh": plugin} if removed == "dsh" else {}, "desktop": {}})
    unreadable = config / "tui.json" if broken == "opencode-tui" else home / "profiles" / "desktop" / "package.json"
    unreadable.write_text("[]" if broken == "dsh-profile-array" else "{not json", encoding="utf-8")

    code, payload = _remove(removed)

    assert code == 0
    row = payload["hosts"][removed]
    assert row["removal"] == "removed"
    assert checkout.is_dir()
    assert str(checkout) not in row["result"]["removed"]
    assert any(
        note.startswith(f"Kept the source checkout {checkout} because ") and f"{unreadable} could not be read" in note
        for note in row["result"]["notes"]
    )
    if removed == "dsh" and broken != "opencode-tui":
        assert "dsh" in _saved_hosts(client_config)


@pytest.mark.parametrize(
    "content", ["{not json", "[]", '{"dependencies": []}'], ids=["invalid-json", "array", "dependencies-array"]
)
def test_dsh_remove_keeps_shared_state_while_another_profile_manifest_cannot_be_read(
    content: str, tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    from powercontext.cli.authorization import credential_path, write_stored_authorization

    source = tmp_path / "source" / "integrations" / "dsh" / "plugins" / "powercontext"
    source.mkdir(parents=True)
    home = tmp_path / ".dsh"
    _dsh_profiles(monkeypatch, home, {"web": {"powercontext-dsh": source}, "desktop": {"powercontext-dsh": source}})
    manifest = home / "profiles" / "desktop" / "package.json"
    manifest.write_text(content, encoding="utf-8")
    skill = home / "skills" / "powercontext-project-context"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "<!-- POWERCONTEXT-GUIDANCE:START -->\nguidance\n<!-- POWERCONTEXT-GUIDANCE:END -->\n", encoding="utf-8"
    )
    write_stored_authorization(credential_path("dsh"), server_url="http://127.0.0.1:8000", value="test-token")

    code, payload = _remove("dsh")

    assert code == 0
    row = payload["hosts"]["dsh"]
    assert row["removal"] == "removed"
    assert row["result"]["remaining_profiles"] == []
    assert any(
        note.startswith(f"Cannot read the DSH profile manifest {manifest}")
        and "`powercontext setup dsh --remove --profile web` again" in note
        for note in row["result"]["notes"]
    )
    assert (skill / "SKILL.md").is_file()
    assert credential_path("dsh").is_file()
    assert "dsh" in _saved_hosts(client_config)
    assert source.is_dir()


def test_dsh_remove_without_its_command_forgets_the_connection(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    from powercontext.cli import dsh
    from powercontext.cli.authorization import credential_path, write_stored_authorization

    home = tmp_path / ".dsh"
    monkeypatch.setenv("DSH_HOME", str(home))
    web = home / "profiles" / "web"
    _register_dsh(web, "powercontext-dsh", "powercontext-dsh-pet")
    skill = home / "skills" / "powercontext-project-context"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "<!-- POWERCONTEXT-GUIDANCE:START -->\nguidance\n<!-- POWERCONTEXT-GUIDANCE:END -->\n", encoding="utf-8"
    )
    client_config.write_text(json.dumps({"version": 1, "hosts": {"dsh": {"profile": "web"}}}), encoding="utf-8")
    write_stored_authorization(credential_path("dsh"), server_url="http://127.0.0.1:8000", value="test-token")

    def missing() -> str:
        raise SetupError("DeepSeek Harness CLI is not installed or is not on PATH.")  # noqa: TRY003

    removed_packages = []

    def fake_dsh(*arguments: str, executable: str | None = None) -> str:
        match arguments:
            case ("plugin", "--profile", profile, "remove", name):
                manifest = json.loads((home / "profiles" / profile / "package.json").read_text(encoding="utf-8"))
                del manifest["dependencies"][name]
                (home / "profiles" / profile / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
                removed_packages.append((profile, name))
            case _:
                raise AssertionError(arguments)
        return ""

    monkeypatch.setattr(dsh, "_run_dsh", fake_dsh)
    monkeypatch.setattr(dsh, "dsh_executable", missing)

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", "dsh", "--remove"])

    assert result.exit_code == 0, result.output
    assert "dsh: ok (removed; host registration not checked)" in result.output
    assert (
        "`dsh plugin --profile web remove powercontext-dsh-pet` and `dsh plugin --profile web remove powercontext-dsh`"
        in result.output
    )
    assert removed_packages == []
    assert not skill.exists()
    assert not credential_path("dsh").exists()
    assert "dsh" not in _saved_hosts(client_config)

    monkeypatch.setattr(dsh, "dsh_executable", lambda: "/usr/bin/dsh")
    code, payload = _remove("dsh", "--profile", "web")

    assert code == 0
    row = payload["hosts"]["dsh"]
    assert (row["removal"], row["host_registration"]) == ("removed", "checked")
    assert removed_packages == [("web", "powercontext-dsh-pet"), ("web", "powercontext-dsh")]


def test_dsh_desktop_remove_without_its_command_points_at_the_desktop_command(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    from powercontext.cli import dsh, dsh_runtime
    from powercontext.cli.authorization import credential_path, write_stored_authorization

    home = tmp_path / ".dsh"
    monkeypatch.setenv("DSH_HOME", str(home))
    _register_dsh(home / "profiles" / "desktop", "powercontext-dsh")
    client_config.write_text(json.dumps({"version": 1, "hosts": {"dsh": {"profile": "desktop"}}}), encoding="utf-8")
    write_stored_authorization(credential_path("dsh"), server_url="http://127.0.0.1:8000", value="test-token")
    monkeypatch.setattr(dsh_runtime, "desktop_runtime", lambda _command: None)  # No Desktop-installed dsh anywhere.
    monkeypatch.setattr(dsh, "_run_dsh", _unavailable)

    code, payload = _remove("dsh")

    assert code == 0
    row = payload["hosts"]["dsh"]
    assert row["host_registration"] == "not_checked"
    (note,) = row["result"]["notes"]
    assert "Desktop-installed dsh" in note
    assert "--profile desktop --dsh-command /path/to/Desktop/resources/runtime/cli/bin/dsh" in note
    assert not credential_path("dsh").exists()
    assert "dsh" not in _saved_hosts(client_config)


def test_unsupported_agent_fails_without_blocking_other_removals(
    tmp_path: Path, monkeypatch, client_config: Path
) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("WORKBUDDY_HOME", str(tmp_path / "workbuddy"))
    client_config.write_text(json.dumps({"version": 1, "hosts": {"hermes": {}, "workbuddy": {}}}), encoding="utf-8")

    code, payload = _remove("hermes", "workbuddy")

    assert code == 1
    assert payload["ok"] is False
    assert payload["hosts"]["hermes"]["status"] == "failed"
    assert "Automatic removal is not available for hermes" in payload["hosts"]["hermes"]["error"]
    assert payload["hosts"]["workbuddy"]["removal"] == "removed"
    assert _saved_hosts(client_config) == {"hermes": {}}


@pytest.mark.parametrize(
    "arguments",
    [
        ["setup", "--remove", "--json"],
        ["setup", "codex", "--remove", "--server-url", "https://memory.example"],
        ["setup", "codex", "--remove", "--source", "oceanbase/powercontext"],
        ["setup", "codex", "--remove", "--no-capture-prompts"],
        ["setup", "kimi-code", "--remove", "--workspace-scope"],
        ["setup", "codex", "--remove", "--env-file", ".env"],
        ["setup", "codex", "--remove", "--profile", "web"],
        ["setup", "dsh", "--remove", "--profile", "../web"],
    ],
)
def test_remove_rejects_missing_agents_and_setup_options(arguments: list[str], client_config: Path) -> None:
    result = CliRunner().invoke(create_cli([setup_app]), arguments)

    assert result.exit_code == 2
    if "--no-capture-prompts" in arguments:
        assert "--no-capture-prompts cannot be combined with --remove" in strip_ansi(result.output)
    assert not client_config.exists()


@pytest.mark.parametrize(
    ("patch", "reported"),
    [
        (
            "- id: llm-pi-ai\n  config:\n    providers:\n      powercontext-gateway:\n        api: openai-responses\n",
            True,
        ),
        (
            "- id: llm-pi-ai\n  config:\n    providers:\n      other:\n        displayName: powercontext-gateway\n",
            False,
        ),
        (None, False),
    ],
)
def test_dsh_remove_reports_a_gateway_model_route_left_in_the_profile_patch(
    tmp_path: Path, monkeypatch, client_config: Path, patch: str | None, reported: bool
) -> None:
    home = tmp_path / "dsh"
    _dsh_profiles(monkeypatch, home, {"web": {"powercontext-dsh": tmp_path / "plugin"}})
    patch_file = home / "profiles" / "web" / "cordis.patch.yml"
    if patch is not None:
        patch_file.write_text(patch, encoding="utf-8")

    code, payload = _remove("dsh")

    assert code == 0
    notes = payload["hosts"]["dsh"]["result"]["notes"]
    assert any("powercontext-gateway model provider" in note and str(patch_file) in note for note in notes) is reported
    # Removal reports the route; the user's patch stays as written.
    if patch is not None:
        assert patch_file.read_text(encoding="utf-8") == patch
