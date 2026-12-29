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

"""Observe the public discovery process with no catalog, target, host session or Server."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

from powercontext.ops import agents, protocol
from powercontext.paths import powercontext_data_dir

_REQUEST = {"protocol_version": 2, "action": "agent_discover", "request_id": "req-01"}
_ENDPOINT = "https://service.example/Team-a"
_INTEGRATIONS = Path(__file__).resolve().parents[1] / "integrations"


def _write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def _launch(home: Path, request: bytes = protocol.canonical(_REQUEST), /, *args: str, **env: str) -> dict[str, Any]:
    process = subprocess.run(
        [sys.executable, "-B", "-m", "powercontext.ops", *(args or ("--host-only",))],
        cwd=home,
        env={"HOME": str(home), "PATH": "", **env},
        input=request + b"\n",
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert not process.stderr
    assert process.stdout.count(b"\n") == 1
    assert b"secret" not in process.stdout and os.fsencode(home) not in process.stdout
    result = json.loads(process.stdout)
    assert process.returncode == (0 if result["outcome"] == "succeeded" else 1)
    return result


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if not agents._supported():
        pytest.skip("Requires POSIX Agent discovery")
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in (
        "POWERCONTEXT_HOME",
        "XDG_DATA_HOME",
        "MINIMAX_DATA_DIR",
        "MAVIS_DATA_DIR",
        "MAVIS_PROFILE",
        "CODEX_HOME",
        "POWERCONTEXT_CODEX_AUTHORIZATION",
    ):
        monkeypatch.delenv(key, raising=False)
    for binary in ("codex", "mcode"):
        path = tmp_path / ".local/bin" / binary
        _write(path, '#!/bin/sh\necho executed > "$HOME/unexpected"\n')
        path.chmod(0o700)
    return tmp_path


def _codex(home: Path, *, enabled: bool = True, helper: bool = False) -> Path:
    root = home / ".codex"
    _write(root / "config.toml", f'[plugins."powercontext@powercontext"]\nenabled = {str(enabled).lower()}')
    plugin = root / "plugins/cache/powercontext/powercontext/1.0.9"
    _write(
        plugin / ".codex-plugin/plugin.json", {"name": "powercontext", "version": "1.0.9", "mcpServers": "./.mcp.json"}
    )
    entry: dict[str, Any] = {
        "type": "http",
        "url": "https://SERVICE.example:443/Team-a/mcp/",
        "required": False,
        "env_http_headers": {"Authorization": "POWERCONTEXT_CODEX_AUTHORIZATION"},
    }
    if helper:
        script = plugin / "mcp_headers.py"
        _write(script, "raise SystemExit(1)")
        entry["url"] = _ENDPOINT + "/mcp/"
        entry["http_headers_helper"] = shlex.join([
            "uv",
            "run",
            "--frozen",
            "--quiet",
            "--project",
            str(plugin.resolve()),
            "python",
            str(script.resolve()),
            "--credential-file",
            str(root / "powercontext/credentials.json"),
        ])
    _write(plugin / ".mcp.json", {"mcpServers": {"powercontext": entry}})
    _write(
        plugin / "hooks/hooks.json",
        {"hooks": {event: [{}] for event in ("SessionStart", "PreToolUse", "UserPromptSubmit")}},
    )
    return root


def _minimax(home: Path) -> Path:
    root = home / ".minimax"
    plugin = root / "plugins/powercontext"
    entry = {"type": "streamable-http", "url": _ENDPOINT + "/mcp"}
    _write(root / "mcp.json", {"mcpServers": {"powercontext": entry}})
    manifest = ".minimax-plugin/plugin.json"
    bundle = "powercontext.mcp.json"
    _write(plugin / manifest, {"schemaVersion": 1, "version": "0.2.0", "name": "powercontext", "mcpServers": [bundle]})
    _write(plugin / bundle, {"schemaVersion": 1, "mcpServers": {"powercontext": entry}})
    name = hashlib.sha256(os.fsencode(root)).hexdigest() + ".json"
    files = {key: hashlib.sha256((plugin / key).read_bytes()).hexdigest() for key in (bundle, manifest)}
    _write(
        powercontext_data_dir() / "installations/minimax" / name, {"version": 1, "data_dir": str(root), "files": files}
    )
    return root


def test_host_only_process_with_large_minimax_wal_is_offline_and_read_only(home: Path) -> None:
    _codex(home)
    root = _minimax(home)
    database = root / "v2/sqlite/runtime-state.sqlite"
    _write(database, "x" * 1_294_336)
    _write(database.with_name(database.name + "-wal"), "x" * 4_128_272)
    # Refuse process, network and write attempts in the actual helper, including
    # writes outside HOME. Retain evidence even if discovery catches the exception.
    _write(
        home / "sitecustomize.py",
        """
import sys, os
def audit(event, args):
    if event in ("subprocess.Popen", "os.system", "os.posix_spawn", "os.mkdir", "os.remove", "os.rename") or event.startswith("socket.") or (
        event == "open" and args[2] & (os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_RDWR)
    ):
        os._exit(42)
sys.addaudithook(audit)
""",
    )
    before = {file: file.stat().st_mtime_ns for file in home.rglob("*")}
    reply = _launch(home, PYTHONPATH=str(home))
    assert reply["protocol_version"] == 2 and reply["schema_version"] == 1
    assert reply["request_id"] == "req-01" and reply["other_configurations"] == []
    codex, minimax = reply["hosts"]
    for status in (codex, minimax):
        assert status["install_state"] == "installed"
        assert status["integration_status"] == "configured"
        assert status["configured_endpoint"] == _ENDPOINT
        assert status["binding_scope_kind"] == "workspace_dynamic" and status["configured_scope_id"] is None
        assert status["supported_actions"] == ["verify"]
        assert len(status["instance_ref"]) == 64
        assert agents.revalidate_instance(status["host_id"], status["instance_ref"]).root == home / (
            "." + status["host_id"]
        )
    assert codex["plugin_version"] == "1.0.9" and codex["update_available"]
    assert codex["plugin_enabled"] is True and codex["capture_prompts"] is None
    assert minimax["plugin_version"] == "0.2.0" and not minimax["update_available"]
    assert minimax["plugin_enabled"] is None and minimax["capture_prompts"] is False
    assert before == {file: file.stat().st_mtime_ns for file in home.rglob("*")}


@pytest.fixture
def mac_applications(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (home / ".local/bin/codex").unlink()
    monkeypatch.setattr(agents.agent_hosts, "_SYSTEM_PREFIXES", ())
    monkeypatch.setattr(agents.agent_hosts.sys, "platform", "darwin")
    applications = home / "system/Applications"
    monkeypatch.setattr(agents.agent_hosts, "_SYSTEM_APPLICATIONS", applications)
    return applications


@pytest.mark.parametrize("first_has_cli", [False, True])
def test_codex_uses_newest_runnable_bundle(home: Path, mac_applications: Path, first_has_cli: bool) -> None:
    _codex(home)

    def install(folder: Path, name: str, release: str, executable: bool = True) -> Path:
        contents = folder / name / "Contents"
        contents.mkdir(parents=True)
        (contents / "Info.plist").write_bytes(
            plistlib.dumps({
                "CFBundleIdentifier": "com.openai.codex",
                "CFBundleShortVersionString": release,
            })
        )
        cli = contents / "Resources/codex"
        if executable:
            _write(cli, "#!/bin/sh\nexit 1")
            cli.chmod(0o700)
        return cli

    install(home / "Applications", "Codex.app", "26.9.10", first_has_cli)
    install(mac_applications, "Codex.app", "26.9.15")
    newest = install(mac_applications, "ChatGPT.app", "26.10.1")
    status = agents.discover(["codex"])["hosts"][0]
    assert status["host_version"] == "26.10.1"
    assert agents.revalidate_instance("codex", status["instance_ref"]).executable == newest
    newest.unlink()
    assert agents.discover(["codex"])["hosts"][0]["host_version"] == "26.9.15"


@pytest.mark.parametrize("broken", ["xml", "cycle", "date", "encoding", "key"])
def test_broken_codex_app_plist_does_not_abort_other_host(home: Path, mac_applications: Path, broken: str) -> None:
    plist = home / "Applications/Codex.app/Contents/Info.plist"
    if broken == "cycle":
        plist.parent.mkdir(parents=True)
        plist.symlink_to(plist.name)
    else:
        _write(
            plist,
            {
                "xml": '<?xml version="1.0"?><plist>',
                "date": "<plist><dict><key>Built</key><date>unknown</date></dict></plist>",
                "encoding": '<?xml version="1.0" encoding="not-an-encoding"?><plist><dict/></plist>',
                "key": "<plist><key>stray</key></plist>",
            }[broken],
        )
    binary = plist.parent / "Resources/codex"
    _write(binary, "#!/bin/sh\nexit 1")
    binary.chmod(0o700)
    _codex(home)
    _minimax(home)

    codex, minimax = agents.discover()["hosts"]

    assert codex["install_state"] == "installed"
    assert codex["host_version"] is None
    assert agents.revalidate_instance("codex", codex["instance_ref"]).executable == binary
    assert minimax["integration_status"] == "configured"


@pytest.mark.parametrize("app", ["Codex.app", "ChatGPT.app"])
def test_codex_embedded_cli_is_found_only_inside_the_app(home: Path, mac_applications: Path, app: str) -> None:
    _codex(home)
    contents = home / "Applications" / app / "Contents"
    _write(
        contents / "Info.plist",
        "<plist><dict><key>CFBundleIdentifier</key><string>com.openai.codex</string>"
        "<key>CFBundleShortVersionString</key><string>26.1111.21308</string></dict></plist>",
    )
    binary = contents / "Resources/codex-cli/bin/codex"
    _write(binary, "#!/bin/sh\nexit 1")
    binary.chmod(0o700)
    found = agents.discover(["codex"])["hosts"][0]
    assert found["host_version"] == "26.1111.21308" and found["supported_actions"] == ["verify"]
    assert agents.revalidate_instance("codex", found["instance_ref"]).executable == binary
    binary.rename(home / "outside")
    binary.symlink_to(home / "outside")
    missing = agents.discover(["codex"])["hosts"][0]
    assert missing["install_state"] == "config_only_cli_not_found" and missing["supported_actions"] == []


def test_codex_standalone_resolves_current_release_and_rejects_redirects(home: Path) -> None:
    _codex(home)
    launcher = home / ".local/bin/codex"
    install = home / ".codex/packages/standalone"
    binary = install / "versions/1.2.3/bin/codex"
    binary.parent.mkdir(parents=True)
    launcher.rename(binary)
    (install / "current").symlink_to("versions/1.2.3")
    launcher.symlink_to(install / "current/bin/codex")
    found = _launch(home)["hosts"][0]
    assert found["supported_actions"] == ["verify"]
    assert agents.revalidate_instance("codex", found["instance_ref"]).executable == binary
    (install / "current").unlink()
    (install / "current").symlink_to((install / "versions/1.2.3").rename(home / "outside"))
    current = agents.discover(["codex"])["hosts"][0]
    if current["supported_actions"]:
        assert agents.revalidate_instance("codex", current["instance_ref"]).executable != home / "outside/bin/codex"


def test_missing_default_and_standard_mcp_do_not_establish_plugin_ownership(home: Path) -> None:
    before = _launch(home, protocol.canonical(_REQUEST), "--catalog-file", "missing.json")
    assert all(
        h["install_state"] == "installed" and h["integration_status"] == "not_installed" for h in before["hosts"]
    )
    assert all(h["instance_ref"] is None and not h["supported_actions"] for h in before["hosts"])
    _write(home / ".codex/config.toml", f'[mcp_servers.powercontext]\nurl = "{_ENDPOINT}/mcp/"')
    _write(
        home / ".minimax/mcp.json",
        {"mcpServers": {"powercontext": {"type": "streamable-http", "url": _ENDPOINT + "/mcp"}}},
    )
    for status in _launch(home)["hosts"]:
        assert status["configured_endpoint"] == _ENDPOINT
        assert status["diagnostic_code"] == "mcp_only"
        assert status["plugin_enabled"] is status["plugin_version"] is status["instance_ref"] is None
        assert status["supported_actions"] == []


def test_records_and_overrides_only_give_redacted_notices(home: Path) -> None:
    alternate = home / "secret-other"
    _codex(alternate)
    _minimax(alternate)
    _write(
        home / ".config/powercontext/clients.json",
        {
            "version": 1,
            "hosts": {
                "minimax": {"minimax_data_dir": str(alternate / ".minimax"), "server_url": "https://secret.example"}
            },
        },
    )
    env = {"CODEX_HOME": str(alternate / ".codex"), "MAVIS_DATA_DIR": str(alternate / ".minimax")}
    reply = _launch(home, **env)
    assert all(h["configured_endpoint"] is None and not h["supported_actions"] for h in reply["hosts"])
    assert {n["source"] for n in reply["other_configurations"]} == {
        "installation_record",
        "connection_record",
        "known_override",
    }
    assert all(n["location_hint"] is None for n in reply["other_configurations"])
    _minimax(home)
    other = _launch(home, **env)["hosts"][1]
    assert other["configured_endpoint"] == _ENDPOINT
    assert other["diagnostic_code"] == "target_conflict" and other["instance_ref"] is None


@pytest.mark.parametrize("broken", ["duplicate", "symlink", "fifo", "oversize", "unsafe_url", "include"])
def test_bad_host_isolated(home: Path, broken: str) -> None:
    _codex(home)
    path = home / ".minimax/mcp.json"
    path.parent.mkdir()
    if broken == "duplicate":
        _write(path, '{"mcpServers": {}, "mcpServers": {}}')
    elif broken == "symlink":
        path.symlink_to(home / "secret-other")
    elif broken == "fifo":
        os.mkfifo(path)
    elif broken == "oversize":
        _write(path, "{}" + " " * 2**21)
    elif broken == "include":
        _write(path, {"$include": "secret-other"})
    else:
        _write(
            path, {"mcpServers": {"powercontext": {"type": "streamable-http", "url": "https://secret@example.com/mcp"}}}
        )
    codex, minimax = _launch(home)["hosts"]
    assert codex["integration_status"] == "configured"
    assert minimax["integration_status"] == minimax["diagnostic_code"] == "unreadable_config"
    assert minimax["instance_ref"] is None and minimax["supported_actions"] == []


@pytest.mark.parametrize(
    ("config", "plugin_enabled"),
    [
        ("[features]\nplugins = false", False),
        ('[plugins."powercontext@powercontext".mcp_servers.powercontext]\nenabled = false', True),
    ],
)
def test_codex_disabled_native_mcp_does_not_use_saved_credentials(
    home: Path, config: str, plugin_enabled: bool
) -> None:
    root = _codex(home, helper=True)
    saved = root / "powercontext/credentials.json"
    _write(saved, {"version": 1, "authorization": "Bearer secret", "server_url": _ENDPOINT})
    saved.chmod(0o600)
    initial = _launch(home)["hosts"][0]
    assert initial["credential_status"] == "configured"
    with (root / "config.toml").open("a") as fp:
        fp.write("\n" + config + "\n")
    disabled = _launch(home)["hosts"][0]
    assert disabled["integration_status"] == "disabled"
    assert disabled["plugin_enabled"] is plugin_enabled
    assert disabled["credential_status"] == "not_applicable"
    assert disabled["supported_actions"] == []
    with pytest.raises(protocol.OpsError, match="instance_changed"):
        agents.revalidate_instance("codex", initial["instance_ref"])


def test_capture_is_unknown_without_a_host_setting_and_false_when_disabled(home: Path) -> None:
    _codex(home)
    assert _launch(home)["hosts"][0]["capture_prompts"] is None
    assert _launch(home, POWERCONTEXT_CODEX_CAPTURE_PROMPTS="false")["hosts"][0]["capture_prompts"] is False
    assert _launch(home, POWERCONTEXT_CODEX_CAPTURE_PROMPTS="true")["hosts"][0]["capture_prompts"] is True
    _codex(home, enabled=False)
    assert _launch(home, POWERCONTEXT_CODEX_CAPTURE_PROMPTS="true")["hosts"][0]["capture_prompts"] is False


def test_revalidate_rejects_replaced_root_and_ambiguous_cache(home: Path) -> None:
    root = _codex(home, enabled=False)
    original = agents.discover(["codex"])["hosts"][0]
    assert original["plugin_enabled"] is False and original["integration_status"] == "disabled"
    old = root.rename(home / "old")
    shutil.copytree(old, root)
    with pytest.raises(protocol.OpsError, match="instance_changed"):
        agents.revalidate_instance("codex", original["instance_ref"])
    current = agents.discover(["codex"])["hosts"][0]
    assert current["instance_ref"] and current["instance_ref"] != original["instance_ref"]
    (root / "plugins/cache/powercontext/powercontext/0.9.0").mkdir()
    with pytest.raises(protocol.OpsError, match="instance_changed"):
        agents.revalidate_instance("codex", current["instance_ref"])


@pytest.mark.parametrize("hosts", [["codex", "minimax"], ["minimax", "codex"]])
@pytest.mark.parametrize("use_private", [False, True])
def test_empty_minimax_database_preserves_host_isolation(home: Path, hosts: list[str], use_private: bool) -> None:
    _codex(home)
    root = _minimax(home)
    if not use_private:
        (root / "mcp.json").unlink()
    db = root / "v2/sqlite/runtime-state.sqlite"
    db.parent.mkdir(parents=True)
    sqlite3.connect(db).close()
    reply = _launch(home, protocol.canonical(_REQUEST | {"hosts": hosts}))
    by_host = {item["host_id"]: item for item in reply["hosts"]}
    assert by_host["codex"]["integration_status"] == "configured"
    minimax = by_host["minimax"]
    assert minimax["plugin_enabled"] is None
    assert minimax["integration_status"] == ("configured" if use_private else "needs_repair")
    if not use_private:
        assert minimax["diagnostic_code"] == "plugin_state_unknown"
    assert db.read_bytes() == b"" and list(db.parent.iterdir()) == [db]


@pytest.mark.parametrize("disabled", [True, False])
def test_closed_wal_database_reports_minimax_plugin_state_without_side_effects(home: Path, disabled: bool) -> None:
    if not hasattr(sqlite3.Connection, "deserialize"):
        pytest.skip("SQLite deserialization unavailable")
    root = _minimax(home)
    private = root / "mcp.json"
    data = json.loads(private.read_bytes())
    data["mcpServers"]["powercontext"]["enabled"] = False
    _write(private, data)
    path = root / "v2/sqlite/runtime-state.sqlite"
    path.parent.mkdir(parents=True)
    db = sqlite3.connect(path)
    try:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("CREATE TABLE local_runtime_plugin_local_disabled (canonical_root TEXT)")
        if disabled:
            db.execute(
                "INSERT INTO local_runtime_plugin_local_disabled VALUES (?)", (str(root / "plugins/powercontext"),)
            )
        db.commit()
    finally:
        db.close()
    before = path.read_bytes()
    assert before[18:20] == bytes([2, 2])
    status = _launch(home)["hosts"][1]
    assert status["plugin_enabled"] is not disabled
    assert status["integration_status"] == ("disabled" if disabled else "configured")
    assert path.read_bytes() == before and list(path.parent.iterdir()) == [path]


def test_disabled_minimax_plugin_does_not_disable_independent_private_mcp(home: Path) -> None:
    if not hasattr(sqlite3.Connection, "deserialize"):
        pytest.skip("SQLite deserialization unavailable")
    root = _minimax(home)
    db = root / "v2/sqlite/runtime-state.sqlite"
    db.parent.mkdir(parents=True)
    connection = sqlite3.connect(db)
    try:
        connection.execute("CREATE TABLE local_runtime_plugin_local_disabled (canonical_root TEXT)")
        connection.execute(
            "INSERT INTO local_runtime_plugin_local_disabled VALUES (?)", (str(root / "plugins/powercontext"),)
        )
        connection.commit()
    finally:
        connection.close()
    status = agents.discover(["minimax"])["hosts"][0]
    assert status["integration_status"] == "configured" and status["plugin_enabled"] is False
    (root / "mcp.json").unlink()
    assert agents.discover(["minimax"])["hosts"][0]["integration_status"] == "disabled"


@pytest.mark.parametrize("expected", ["configured", "invalid", "url_mismatch", "unsafe_permissions"])
def test_redacted_credential_status(home: Path, expected: str) -> None:
    path = _codex(home, helper=True) / "powercontext/credentials.json"
    data = {"version": 1, "authorization": "Bearer secret", "server_url": _ENDPOINT}
    if expected == "url_mismatch":
        data["server_url"] = _ENDPOINT + "-other"
    if expected == "invalid":
        del data["authorization"]
    _write(path, data)
    path.chmod(0o644 if expected == "unsafe_permissions" else 0o600)
    status = _launch(home)["hosts"][0]
    assert status["credential_status"] == expected
    assert status["integration_status"] == ("configured" if expected == "configured" else "needs_repair")
    target = agents.revalidate_instance("codex", status["instance_ref"])
    assert target.credential_file == (path if expected == "configured" else None)


@pytest.mark.parametrize(
    ("native", "stored", "usable"),
    [
        ("https://SERVICE.example/Team-a/mcp/", _ENDPOINT, False),
        ("https://service.example:443/Team-a/mcp", _ENDPOINT, False),
        ("https://SERVICE.example:443/Team-a/mcp/", "https://SERVICE.example:443/Team-a/", True),
        (_ENDPOINT + "/mcp/", _ENDPOINT, True),
        (_ENDPOINT + "/mcp/", _ENDPOINT.lower(), False),
        (_ENDPOINT + "/mcp/mcp/", _ENDPOINT + "/mcp", False),
    ],
)
def test_codex_discovery_matches_the_bundled_header_helper(home: Path, native: str, stored: str, usable: bool) -> None:
    root = _codex(home, helper=True)
    plugin = next(root.rglob(".mcp.json")).parent
    shutil.copytree(
        _INTEGRATIONS / "codex/plugins/powercontext",
        plugin,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(".mcp.json", ".venv", "__pycache__", "hooks", ".codex-plugin"),
    )
    config = json.loads((plugin / ".mcp.json").read_bytes())
    config["mcpServers"]["powercontext"]["url"] = native
    _write(plugin / ".mcp.json", config)
    path = root / "powercontext/credentials.json"
    _write(path, {"version": 1, "authorization": "Bearer secret", "server_url": stored})
    path.chmod(0o600)
    helper = subprocess.run(
        [sys.executable, "-B", str(plugin / "mcp_headers.py"), "--credential-file", str(path)],
        cwd=home,
        env={"HOME": str(home), "PATH": ""},
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert ("Authorization" in json.loads(helper.stdout)) is usable
    status = _launch(home)["hosts"][0]
    assert status["credential_status"] == ("configured" if usable else "url_mismatch")
    assert status["integration_status"] == ("configured" if usable else "needs_repair")
    assert agents.revalidate_instance("codex", status["instance_ref"]).credential_file == (path if usable else None)


def test_saved_credential_requires_a_native_binding(home: Path) -> None:
    root = _codex(home)
    path = root / "powercontext/credentials.json"
    _write(path, {"version": 1, "authorization": "Bearer secret", "server_url": _ENDPOINT})
    path.chmod(0o600)
    status = _launch(home)["hosts"][0]
    assert status["credential_status"] == "not_configured"
    assert status["integration_status"] == "needs_repair"
    assert status["diagnostic_code"] == "plugin_damaged"
    assert agents.revalidate_instance("codex", status["instance_ref"]).credential_file is None

    config = next(root.rglob(".mcp.json"))
    entry = {"type": "http", "url": _ENDPOINT + "/mcp/"}
    _write(config, {"mcpServers": {"powercontext": entry}})
    unmapped = _launch(home, POWERCONTEXT_CODEX_AUTHORIZATION="Bearer secret")["hosts"][0]
    assert unmapped["credential_status"] == "not_configured"
    assert unmapped["integration_status"] == "needs_repair"
    entry["http_headers_helper"] = shlex.join(["unrelated", "--credential-file", str(path)])
    _write(config, {"mcpServers": {"powercontext": entry}})
    _assert_no_target(_launch(home)["hosts"][0], "target_conflict")


@pytest.mark.parametrize("helper", [True, False])
def test_native_env_header_never_selects_a_saved_file(
    home: Path, monkeypatch: pytest.MonkeyPatch, helper: bool
) -> None:
    path = _codex(home, helper=helper) / "powercontext/credentials.json"
    _write(path, {"version": 1, "authorization": "Bearer secret", "server_url": _ENDPOINT})
    path.chmod(0o600)
    for value, expected in (("Bearer secret-env", "configured"), ("secret-token", "invalid")):
        monkeypatch.setenv("POWERCONTEXT_CODEX_AUTHORIZATION", value)
        status = _launch(home, POWERCONTEXT_CODEX_AUTHORIZATION=value)["hosts"][0]
        assert status["credential_status"] == expected
        assert status["integration_status"] == ("configured" if expected == "configured" else "needs_repair")
        assert agents.revalidate_instance("codex", status["instance_ref"]).credential_file is None


def test_native_http_header_is_private_and_distinct_from_saved_credential(home: Path) -> None:
    root = _codex(home)
    config = next(root.rglob(".mcp.json"))
    entry = {"type": "http", "url": _ENDPOINT + "/mcp/", "http_headers": {"authorization": "Bearer secret"}}
    _write(config, {"mcpServers": {"powercontext": entry}})
    config.chmod(0o644)
    assert _launch(home)["hosts"][0]["credential_status"] == "unsafe_permissions"
    config.chmod(0o600)
    status = _launch(home)["hosts"][0]
    assert status["credential_status"] == "configured"
    assert agents.revalidate_instance("codex", status["instance_ref"]).credential_file is None


def test_standalone_codex_bearer_env_ignores_saved_file(home: Path) -> None:
    root = home / ".codex"
    path = root / "powercontext/credentials.json"
    _write(path, {"version": 1, "authorization": "Bearer secret", "server_url": _ENDPOINT})
    path.chmod(0o600)
    _write(
        root / "config.toml", f'[mcp_servers.powercontext]\nurl = "{_ENDPOINT}/mcp/"\nbearer_token_env_var = "PC_TOKEN"'
    )
    assert _launch(home)["hosts"][0]["credential_status"] == "not_configured"
    status = _launch(home, **{"PC_TOKEN": "secret"})["hosts"][0]
    assert status["credential_status"] == "configured" and status["diagnostic_code"] == "mcp_only"
    assert status["instance_ref"] is None


def test_codex_helper_requires_an_installed_script_and_complete_header(home: Path) -> None:
    root = _codex(home, helper=True)
    path = root / "powercontext/credentials.json"
    _write(path, {"version": 1, "authorization": "secret", "server_url": _ENDPOINT})
    path.chmod(0o600)
    status = _launch(home)["hosts"][0]
    assert status["credential_status"] == "invalid"
    assert agents.revalidate_instance("codex", status["instance_ref"]).credential_file is None
    next(root.rglob("mcp_headers.py")).unlink()
    _assert_no_target(_launch(home)["hosts"][0], "plugin_damaged")


def test_codex_helper_cannot_read_a_record_without_its_required_mapping(home: Path) -> None:
    root = _codex(home, helper=True)
    path = root / "powercontext/credentials.json"
    _write(path, {"version": 1, "authorization": "Bearer secret", "server_url": _ENDPOINT})
    path.chmod(0o600)
    config = next(root.rglob(".mcp.json"))
    mcp = json.loads(config.read_bytes())
    del mcp["mcpServers"]["powercontext"]["env_http_headers"]
    _write(config, mcp)
    _assert_no_target(_launch(home)["hosts"][0], "plugin_damaged")


@pytest.mark.parametrize(
    "fields",
    [
        {"hosts": ["other"]},
        {"hosts": ["codex", "codex"]},
        {"hosts": None},
        {"refresh_host_versions": 1},
        {"root": "secret"},
        {"action": "inspect"},
        {"protocol_version": 1},
    ],
)
def test_strict_protocol(home: Path, fields: dict[str, Any]) -> None:
    reply = _launch(home, protocol.canonical(_REQUEST | fields))
    assert reply["outcome"] == "rejected"
    assert reply["error"]["code"] in {"unsupported_action", "invalid_request"}
    assert reply["protocol_version"] == fields.get("protocol_version", 2)


def test_malformed_wire_and_no_v1_server_binding(home: Path) -> None:
    for data in (b'{"protocol_version":2,"action":"agent_discover","hosts":[],"hosts":[]}', b"\xff", b"x" * 65537):
        assert _launch(home, data)["outcome"] == "rejected"
    result = _launch(home, protocol.canonical(_REQUEST | {"protocol_version": 1, "action": "inspect"}))
    assert result["protocol_version"] == 1 and result["error"]["code"] == "invalid_target_binding"


def test_unqualified_platform_and_release_pins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agents, "_supported", lambda: False)
    assert agents.discover()["hosts"] == []
    capabilities = tomllib.loads((_INTEGRATIONS / "capabilities.toml").read_text(encoding="utf-8"))["integrations"]
    for status in agents.discover(["codex", "minimax"])["hosts"]:
        assert status["integration_status"] == status["install_state"] == "unsupported_on_platform"
        assert status["instance_ref"] is None and not status["supported_actions"]
        host = status["host_id"]
        assert status["declared_availability"] == next(
            item["availability"] for item in capabilities if item["id"] == host
        )
        manifest = _INTEGRATIONS / host / "plugins/powercontext" / f".{host}-plugin/plugin.json"
        assert status["bundled_plugin_version"] == json.loads(manifest.read_text(encoding="utf-8"))["version"]


def test_external_plugin_stale_record_and_missing_launcher(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _minimax(home)
    (home / ".local/bin/mcode").unlink()
    monkeypatch.setattr(agents.agent_hosts, "_SYSTEM_PREFIXES", ())
    current = agents.discover(["minimax"])["hosts"][0]
    assert current["install_state"] == "config_only_cli_not_found"
    assert current["configured_endpoint"] == _ENDPOINT and current["supported_actions"] == []
    plugin = root / "plugins/powercontext"
    manifest = plugin / ".minimax-plugin/plugin.json"
    manifest.write_bytes(manifest.read_bytes() + b" ")
    external = agents.discover(["minimax"])["hosts"][0]
    assert external["diagnostic_code"] == "external_ownership" and external["instance_ref"] is None
    shutil.rmtree(plugin)
    (root / "mcp.json").unlink()
    stale = agents.discover(["minimax"])["hosts"][0]
    assert stale["diagnostic_code"] == "plugin_damaged" and not stale["supported_actions"]


def test_static_npm_version_for_one_requested_host(home: Path) -> None:
    binary = home / ".local/bin/mcode"
    package = home / ".local/lib/node_modules/@minimax-ai/code"
    _write(package / "package.json", {"name": "@minimax-ai/code", "version": "0.8.8"})
    target = binary.rename(package / "mcode")
    binary.symlink_to(target)
    selected = _launch(home, protocol.canonical(_REQUEST | {"hosts": ["minimax"], "refresh_host_versions": True}))
    assert len(selected["hosts"]) == 1 and selected["hosts"][0]["host_version"] == "0.8.8"
    assert not (home / "unexpected").exists()


def test_cyclic_npm_metadata_does_not_abort_discovery(home: Path) -> None:
    _minimax(home)
    package = home / ".local/lib/node_modules/@minimax-ai/code"
    package.mkdir(parents=True)
    (package / "package.json").symlink_to("package.json")
    binary = home / ".local/bin/mcode"
    binary.symlink_to(binary.rename(package / "mcode"))
    _codex(home)
    minimax, codex = agents.discover(["minimax", "codex"])["hosts"]
    assert minimax["host_version"] is None and minimax["integration_status"] == "configured"
    assert codex["integration_status"] == "configured"


@pytest.mark.parametrize("runtime", [".npm-global", ".local", "brew"])
@pytest.mark.parametrize(
    ("host", "binary", "package", "entry"),
    [("codex", "codex", "@openai/codex", "bin/codex.js"), ("minimax", "mcode", "@minimax-ai/code", "cli.js")],
)
def test_npm_launcher_revalidates_node_without_shell_path(
    home: Path, monkeypatch: pytest.MonkeyPatch, runtime: str, host: str, binary: str, package: str, entry: str
) -> None:
    (_codex if host == "codex" else _minimax)(home)
    (home / ".local/bin" / binary).unlink()
    prefix = home / ".npm-global"
    module = prefix / "lib/node_modules" / package
    script = module / entry
    _write(script, "#!/usr/bin/env node\n")
    script.chmod(0o700)
    (prefix / "bin").mkdir()
    (prefix / "bin" / binary).symlink_to(script)
    _write(module / "package.json", {"name": package, "version": "0.174.0"})
    monkeypatch.setattr(agents.agent_hosts, "_SYSTEM_PREFIXES", (home / "brew",))
    monkeypatch.setenv("PATH", str(home / "untrusted"))
    outside = home / "untrusted/node"
    _write(outside, "#!/bin/sh\nexit 1")
    outside.chmod(0o700)
    node = home / runtime / "bin/node"
    node.parent.mkdir(parents=True, exist_ok=True)
    target = home / runtime / "Cellar/node/24/bin/node"
    _write(target, '#!/bin/sh\necho executed > "$HOME/unexpected"\n')
    target.chmod(0o700)
    node.symlink_to(target)
    status = agents.discover([host])["hosts"][0]
    assert status["host_version"] == "0.174.0"
    instance = agents.revalidate_instance(host, status["instance_ref"])
    assert instance.executable == script and instance.node == target
    assert not (home / "unexpected").exists()
    node.unlink()
    node.symlink_to(outside)
    current = agents.discover([host])["hosts"][0]
    assert current["install_state"] == "installed" and not current["supported_actions"]
    with pytest.raises(protocol.OpsError, match="instance_changed"):
        agents.revalidate_instance(host, status["instance_ref"])


def test_symlinked_root_is_never_a_second_managed_configuration(home: Path) -> None:
    root = _codex(home)
    (home / ".minimax").symlink_to(root)
    codex, minimax = agents.discover()["hosts"]
    assert codex["instance_ref"] and minimax["instance_ref"] is None
    assert minimax["integration_status"] == "unreadable_config" and not minimax["supported_actions"]


def test_remote_http_consent_cannot_move_between_prefixes(home: Path) -> None:
    _write(home / ".codex/config.toml", '[mcp_servers.powercontext]\nurl = "http://service.example/Team-a/mcp/"')
    saved = home / ".config/powercontext/clients.json"
    for prefix in ["Team-b", "Team-a"]:
        _write(
            saved,
            {
                "version": 1,
                "hosts": {"codex": {"server_url": f"http://service.example/{prefix}", "allow_insecure_http": True}},
            },
        )
        status = agents.discover(["codex"])["hosts"][0]
        if prefix != "Team-a":
            _assert_no_target(status, "insecure_endpoint")
        assert status["allow_insecure_http"] == (prefix == "Team-a")
        assert status["configured_endpoint"] == ("http://service.example/Team-a" if prefix == "Team-a" else None)


def test_credential_redirect_revokes_previous_instance(home: Path) -> None:
    root = _codex(home)
    status = agents.discover(["codex"])["hosts"][0]
    assert status["instance_ref"]
    alternate = home / "secret-other"
    _write(alternate / "credentials.json", {"version": 1, "authorization": "Bearer secret", "server_url": _ENDPOINT})
    (root / "powercontext").symlink_to(alternate, target_is_directory=True)
    with pytest.raises(protocol.OpsError, match="instance_changed"):
        agents.revalidate_instance("codex", status["instance_ref"])
    rejected = _launch(home)["hosts"][0]
    assert rejected["integration_status"] == "unreadable_config"
    assert rejected["instance_ref"] is None and rejected["supported_actions"] == []


@pytest.mark.parametrize("value", ["secret", "Bearer secret ", "Bearer", "Bearer two tokens"])
def test_minimax_rejects_headers_that_are_not_literal_bearer_credentials(home: Path, value: str) -> None:
    path = home / ".minimax/mcp.json"
    entry = {"type": "streamable-http", "url": _ENDPOINT + "/mcp", "headers": {"authorization": value}}
    _write(path, {"mcpServers": {"powercontext": entry}})
    path.chmod(0o600)
    status = _launch(home)["hosts"][1]
    assert status["credential_status"] == "invalid" and status["integration_status"] == "needs_repair"


def test_minimax_private_credentials_are_redacted_and_permission_checked(home: Path) -> None:
    path = home / ".minimax/mcp.json"
    entry = {"type": "streamable-http", "url": _ENDPOINT + "/mcp", "headers": {"Authorization": "Bearer secret"}}
    _write(path, {"mcpServers": {"powercontext": entry}})
    path.chmod(0o644)
    bad = _launch(home)["hosts"][1]
    assert bad["credential_status"] == "unsafe_permissions" and bad["integration_status"] == "needs_repair"
    path.chmod(0o600)
    good = _launch(home)["hosts"][1]
    assert good["credential_status"] == "configured" and good["integration_status"] == "configured"
    assert good["instance_ref"] is None


def _assert_no_target(status: dict[str, Any], diagnostic: str) -> None:
    assert status["integration_status"] == (
        "unreadable_config" if diagnostic == "unreadable_config" else "needs_repair"
    )
    assert status["diagnostic_code"] == diagnostic
    assert status["instance_ref"] is None and status["supported_actions"] == []


@pytest.mark.parametrize("key", ["POWERCONTEXT_HOME", "XDG_DATA_HOME"])
def test_external_installation_directory_is_not_a_broken_host(
    home: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setenv(key, str(home.parent / "secret-outside"))
    assert agents.discover(["minimax"])["hosts"][0]["integration_status"] == "not_installed"
    _write(
        home / ".minimax/mcp.json",
        {"mcpServers": {"powercontext": {"type": "streamable-http", "url": _ENDPOINT + "/mcp"}}},
    )
    status = agents.discover(["minimax"])["hosts"][0]
    assert status["diagnostic_code"] == "mcp_only" and status["configured_endpoint"] == _ENDPOINT


def test_future_connection_record_cannot_supply_a_target_or_consent(home: Path) -> None:
    _write(
        home / ".config/powercontext/clients.json",
        {"version": 2, "hosts": {"codex": {"server_url": "https://secret.example"}}},
    )
    _minimax(home / "secret-other")
    before = _launch(home, CODEX_HOME="secret-other")
    assert all(status["integration_status"] == "not_installed" for status in before["hosts"])
    assert [n["source"] for n in before["other_configurations"]] == ["known_override", "installation_record"]
    _codex(home)
    _minimax(home)
    for status in _launch(home)["hosts"]:
        _assert_no_target(status, "unsupported_record_version")
        assert status["configured_endpoint"] is None and not status["allow_insecure_http"]


def test_future_installation_record_does_not_hide_other_locations(home: Path) -> None:
    _minimax(home / "secret-other")
    directory = powercontext_data_dir() / "installations/minimax"
    name = hashlib.sha256(os.fsencode(home / ".minimax")).hexdigest() + ".json"
    _write(directory / name, {"version": 2})
    before = _launch(home)
    assert before["hosts"][1]["integration_status"] == "not_installed"
    assert [n["source"] for n in before["other_configurations"]] == ["installation_record"]
    (home / ".minimax").mkdir()
    _assert_no_target(_launch(home)["hosts"][1], "unsupported_record_version")


def test_insecure_endpoint_withholds_even_an_owned_target(home: Path) -> None:
    root = _codex(home)
    plugin = root / "plugins/cache/powercontext/powercontext/1.0.9"
    entry = {"type": "http", "url": "http://192.168.1.10:8000/mcp/"}
    _write(plugin / ".mcp.json", {"mcpServers": {"powercontext": entry}})
    status = _launch(home)["hosts"][0]
    _assert_no_target(status, "insecure_endpoint")
    assert status["configured_endpoint"] is None and not status["allow_insecure_http"]


def test_codex_cache_metadata_is_not_a_version(home: Path) -> None:
    cache = _codex(home) / "plugins/cache/powercontext/powercontext"
    _write(cache / ".DS_Store", "metadata")
    (cache / "staging").mkdir()
    status = agents.discover(["codex"])["hosts"][0]
    assert status["instance_ref"] and status["plugin_version"] == "1.0.9"
    (cache / "0.9.0").mkdir()
    _assert_no_target(agents.discover(["codex"])["hosts"][0], "multiple_plugin_versions")


@pytest.mark.parametrize("private", ["missing", "disabled"])
def test_unknown_minimax_state_without_active_private_mcp_revokes_target(home: Path, private: str) -> None:
    root = _minimax(home)
    original = agents.discover(["minimax"])["hosts"][0]
    if private == "missing":
        (root / "mcp.json").unlink()
    else:
        entry = {"type": "streamable-http", "url": _ENDPOINT + "/mcp", "enabled": False}
        _write(root / "mcp.json", {"mcpServers": {"powercontext": entry}})
    _write(root / "v2/sqlite/runtime-state.sqlite-wal", "pending")
    status = agents.discover(["minimax"])["hosts"][0]
    _assert_no_target(status, "plugin_state_unknown")
    assert status["plugin_enabled"] is None
    with pytest.raises(protocol.OpsError, match="instance_changed"):
        agents.revalidate_instance("minimax", original["instance_ref"])


def test_setup_paths_under_symlinked_home_ancestor(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    actual = home / "real/user"
    actual.mkdir(parents=True)
    (home / "alias").symlink_to(actual.parent, target_is_directory=True)
    alias = home / "alias/user"
    monkeypatch.setenv("HOME", str(alias))
    root = _codex(alias, helper=True)
    _minimax(alias)
    path = root / "powercontext/credentials.json"
    _write(path, {"version": 1, "authorization": "Bearer secret", "server_url": _ENDPOINT})
    path.chmod(0o600)
    for status in agents.discover()["hosts"]:
        assert status["instance_ref"] and status["integration_status"] == "configured"
    assert agents.discover(["codex"])["hosts"][0]["credential_status"] == "configured"


def test_equivalent_minimax_installation_records_are_not_ambiguous(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    actual = home / "real/user"
    actual.mkdir(parents=True)
    (home / "alias").symlink_to(actual.parent, target_is_directory=True)
    alias = home / "alias/user"
    monkeypatch.setenv("HOME", str(alias))
    root = _minimax(alias)
    directory = powercontext_data_dir() / "installations/minimax"
    record = next(directory.glob("*.json"))
    duplicate = json.loads(record.read_text(encoding="utf-8"))
    duplicate["data_dir"] = str(root.resolve())
    duplicate_name = hashlib.sha256(os.fsencode(root.resolve())).hexdigest() + ".json"
    _write(directory / duplicate_name, duplicate)

    status = agents.discover(["minimax"])["hosts"][0]

    assert status["integration_status"] == "configured"
    assert status["instance_ref"]
    duplicate["files"] = {}
    _write(directory / duplicate_name, duplicate)
    _assert_no_target(agents.discover(["minimax"])["hosts"][0], "unreadable_config")


@pytest.mark.parametrize(
    ("fields", "diagnostic"),
    [
        ('command = "secret"\nargs = ["serve"]', "unsupported_transport"),
        ('command = ""', "unreadable_config"),
        ("command = 123", "unreadable_config"),
        ('command = "secret"\nargs = [1]', "unreadable_config"),
        ('command = "secret"\nurl = "https://example.org/mcp"', "unreadable_config"),
    ],
)
def test_codex_stdio_registration_is_never_an_http_connection(home: Path, fields: str, diagnostic: str) -> None:
    _write(home / ".codex/config.toml", f"[mcp_servers.powercontext]\n{fields}")
    status = _launch(home)["hosts"][0]
    _assert_no_target(status, diagnostic)
    assert status["configured_endpoint"] is None
