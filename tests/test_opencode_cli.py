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

from __future__ import annotations

import ctypes
import json
import os
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from powercontext.cli.app import create_cli
from powercontext.cli.installation import setup as install_plugin
from powercontext.cli.system import SetupError, doctor_app, setup_app
from tests.install_support import configure_opencode


def _write_plugin(root: Path, *, built: bool = True) -> Path:
    plugin = root / "integrations" / "opencode" / "plugins" / "powercontext"
    (plugin / "skills" / "powercontext-project-context").mkdir(parents=True)
    (plugin / "package.json").write_text(
        '{"name": "powercontext-opencode", "powercontext": {"memoryProtocol": "atomic-artifact-v1"}}', encoding="utf-8"
    )
    (plugin / "skills" / "powercontext-project-context" / "SKILL.md").write_text(
        "---\nname: powercontext-project-context\ndescription: test\n---\n",
        encoding="utf-8",
    )
    references = plugin / "skills" / "powercontext-project-context" / "references"
    references.mkdir()
    (references / "memory.md").write_text("Memory procedure", encoding="utf-8")
    if built:
        (plugin / "lib").mkdir()
        (plugin / "lib" / "index.js").write_text("export default {}\n", encoding="utf-8")
        (plugin / "lib" / "tui.js").write_text("export default {}\n", encoding="utf-8")
    return plugin


def _fake_opencode(plugin: Path, config: Path, version: str = "1.18.21"):
    def run(*arguments: str, env: dict[str, str] | None = None) -> str:
        del env
        if arguments == ("--version",):
            # OpenCode 1 prints the bare version, OpenCode 2 its name and a `v`.
            return f"{version}\n" if version.startswith("1.") else f"opencode v{version}\n"
        if arguments == ("debug", "paths"):
            return f"config     {config}\n"
        if arguments == ("debug", "config") and version.startswith("1."):
            return json.dumps({"plugin": [plugin.as_uri()]})
        if arguments[0] == "plugin":
            return ""
        raise AssertionError(arguments)

    return run


def _write_probe_server(tmp_path: Path, mode: str) -> tuple[list[str], dict[str, str], Path, Path]:
    script = tmp_path / "probe_server.py"
    script.write_text(
        textwrap.dedent(
            """
            import base64
            import os
            import sys
            from http.server import BaseHTTPRequestHandler, HTTPServer
            from pathlib import Path

            marker = Path(os.environ["POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH"])
            nonce = os.environ["POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE"]
            pid_path = Path(os.environ["POWERCONTEXT_PROBE_PID_PATH"])
            mode = os.environ["POWERCONTEXT_PROBE_MODE"]
            pid_path.write_text(str(os.getpid()), encoding="utf-8")
            if mode == "exit":
                raise SystemExit(0)

            requests = 0

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    global requests
                    if mode == "api":
                        # OpenCode 2 loads plugins when an authenticated /api/plugin request lists them.
                        password = os.environ["OPENCODE_PASSWORD"]
                        expected = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
                        if self.path == "/api/plugin" and self.headers["Authorization"] == expected:
                            marker.write_text(nonce, encoding="utf-8")
                        self.send_response(200)
                        self.end_headers()
                        return
                    if self.path != "/session":
                        self.send_response(404)
                        self.end_headers()
                        return
                    requests += 1
                    if mode == "success":
                        marker.write_text("wrong" if requests == 1 else nonce, encoding="utf-8")
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"[]")

                def log_message(self, *_args):
                    pass

            HTTPServer(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1])), Handler).serve_forever()
            """
        ),
        encoding="utf-8",
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = int(listener.getsockname()[1])
    marker = tmp_path / "active"
    pid_path = tmp_path / "pid"
    env = {
        "POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH": str(marker),
        "POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE": "expected-nonce",
        "POWERCONTEXT_PROBE_MODE": mode,
        "POWERCONTEXT_PROBE_PID_PATH": str(pid_path),
    }
    return [sys.executable, str(script), "--port", str(port)], env, marker, pid_path


def _assert_process_stopped(pid_path: Path) -> None:
    pid = int(pid_path.read_text(encoding="utf-8"))
    if os.name == "nt":
        _assert_windows_process_stopped(pid)
        return
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.01)
    pytest.fail(f"probe process {pid} is still running")


def _assert_windows_process_stopped(pid: int) -> None:
    if sys.platform != "win32":
        pytest.fail("Windows process handles are only available on Windows")
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    # Query the PID published by the server, which can differ from Popen.pid
    # when the Windows virtualenv launcher starts another Python process.
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER: the process no longer exists.
            return
        raise ctypes.WinError(error)
    try:
        result = kernel32.WaitForSingleObject(handle, 1000)
        if result == 0xFFFFFFFF:  # WAIT_FAILED
            raise ctypes.WinError(ctypes.get_last_error())
        assert result == 0, f"probe process {pid} is still running"  # WAIT_OBJECT_0
    finally:
        kernel32.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="Windows process-handle semantics")
def test_process_exit_assertion_rejects_a_live_windows_process(tmp_path: Path) -> None:
    pid_path = tmp_path / "pid"
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]) as process:
        pid_path.write_text(str(process.pid), encoding="utf-8")
        try:
            # Unlike POSIX, os.kill(pid, 0) can terminate a Windows process.
            with pytest.raises(AssertionError, match="is still running"):
                _assert_process_stopped(pid_path)
            assert process.poll() is None
        finally:
            process.terminate()
            process.wait(timeout=5)


def test_setup_opencode_installs_plugin_and_owned_skill(tmp_path: Path, monkeypatch, installed_agent_checks) -> None:
    import powercontext.cli.opencode as opencode_cli

    checkout = tmp_path / "checkout"
    plugin = _write_plugin(checkout)
    config = tmp_path / "config"
    config.mkdir()
    stale_tui = config / "plugins" / "powercontext-opencode-tui.js"
    stale_tui.parent.mkdir()
    stale_tui.write_text("export default {}\n", encoding="utf-8")
    (stale_tui.parent / ".powercontext-opencode.json").write_text(
        json.dumps({"schema": 1, "owner": "powercontext", "integration": "opencode-plugin"}), encoding="utf-8"
    )
    (config / "tui.json").write_text(
        json.dumps({"$schema": "https://opencode.ai/tui.json", "plugin": ["@mem9/opencode", str(stale_tui)]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(opencode_cli, "which", lambda _name: "/usr/bin/opencode")
    monkeypatch.setattr(opencode_cli, "_run_opencode", _fake_opencode(plugin, config))
    monkeypatch.setattr(
        opencode_cli,
        "_run_opencode_probe",
        lambda _command, env: Path(env["POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH"]).write_text(
            env["POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE"], encoding="utf-8"
        ),
    )

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", "opencode", "--source", str(checkout)])

    skill = config / "skills" / "powercontext-project-context"
    assert result.exit_code == 0
    assert "opencode: ok" in result.output
    assert (config / "plugins" / "powercontext-opencode.js").is_file()
    tui_config = json.loads((config / "tui.json").read_text(encoding="utf-8"))
    assert tui_config["plugin"][0] == "@mem9/opencode"
    assert not stale_tui.exists()
    assert str(stale_tui) not in tui_config["plugin"]
    assert str((plugin / "lib" / "tui.js").resolve()) in tui_config["plugin"]
    assert (skill / "SKILL.md").is_file()
    assert (skill / "references" / "memory.md").read_text(encoding="utf-8") == "Memory procedure"
    assert json.loads((skill / ".powercontext.json").read_text(encoding="utf-8"))["owner"] == "powercontext"


def _patch_opencode_runtime(tmp_path: Path, monkeypatch, plugin: Path, config: Path, version: str = "1.18.21") -> None:
    import powercontext.cli.opencode as opencode_cli

    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(opencode_cli, "which", lambda _name: "/usr/bin/opencode")
    monkeypatch.setattr(opencode_cli, "_run_opencode", _fake_opencode(plugin, config, version))
    monkeypatch.setattr(
        opencode_cli,
        "_run_opencode_probe",
        lambda _command, env: Path(env["POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH"]).write_text(
            env["POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE"], encoding="utf-8"
        ),
    )


def test_setup_opencode_appends_tui_plugin_to_jsonc_config_with_comments(
    tmp_path: Path, monkeypatch, installed_agent_checks
) -> None:
    import powercontext.cli.opencode as opencode_cli

    checkout = tmp_path / "checkout"
    plugin = _write_plugin(checkout)
    config = tmp_path / "config"
    config.mkdir()
    stale_tui = config / "plugins" / "powercontext-opencode-tui.js"
    stale_tui.parent.mkdir()
    stale_tui.write_text("export default {}\n", encoding="utf-8")
    (stale_tui.parent / ".powercontext-opencode.json").write_text(
        json.dumps({"schema": 1, "owner": "powercontext", "integration": "opencode-plugin"}), encoding="utf-8"
    )
    (config / "tui.jsonc").write_text(
        "// custom theme\n"
        "{\n"
        '  "$schema": "https://opencode.ai/tui.json",\n'
        "  // keep this comment\n"
        '  "plugin": ["@mem9/opencode", ' + json.dumps(str(stale_tui)) + ",], // trailing comment\n"
        "}\n",
        encoding="utf-8",
    )
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config)

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", "opencode", "--source", str(checkout)])

    assert result.exit_code == 0
    assert "opencode: ok" in result.output
    assert (config / "plugins" / "powercontext-opencode.js").is_file()
    assert not stale_tui.exists()
    original = (config / "tui.jsonc").read_text(encoding="utf-8")
    assert "// custom theme" in original
    assert "// keep this comment" in original
    assert "// trailing comment" in original
    tui_config = json.loads(opencode_cli._strip_jsonc(original))
    assert tui_config["plugin"][0] == "@mem9/opencode"
    assert str((plugin / "lib" / "tui.js").resolve()) in tui_config["plugin"]
    assert str(stale_tui) not in tui_config["plugin"]


def test_setup_opencode_replaces_stale_checkout_tui_entries(
    tmp_path: Path, monkeypatch, installed_agent_checks
) -> None:
    checkout = tmp_path / "checkout"
    plugin = _write_plugin(checkout)
    config = tmp_path / "config"
    config.mkdir()
    stale = (
        tmp_path
        / "data"
        / "checkouts"
        / "opencode"
        / ("a" * 16)
        / ("b" * 16)
        / ("c" * 40)
        / "integrations"
        / "opencode"
        / "plugins"
        / "powercontext"
        / "lib"
        / "tui.js"
    )
    (config / "tui.json").write_text(
        json.dumps({"$schema": "https://opencode.ai/tui.json", "plugin": ["@mem9/opencode", str(stale)]}),
        encoding="utf-8",
    )
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config)

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", "opencode", "--source", str(checkout)])

    assert result.exit_code == 0
    tui_config = json.loads((config / "tui.json").read_text(encoding="utf-8"))
    assert tui_config["plugin"][0] == "@mem9/opencode"
    assert str(stale) not in tui_config["plugin"]
    assert str((plugin / "lib" / "tui.js").resolve()) in tui_config["plugin"]


def test_setup_opencode_preserves_malformed_tui_entries(tmp_path: Path, monkeypatch, installed_agent_checks) -> None:
    checkout = tmp_path / "checkout"
    plugin = _write_plugin(checkout)
    config = tmp_path / "config"
    config.mkdir()
    (config / "tui.json").write_text(
        json.dumps({"$schema": "https://opencode.ai/tui.json", "plugin": ["http://[::1", "@mem9/opencode"]}),
        encoding="utf-8",
    )
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config)

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", "opencode", "--source", str(checkout)])

    assert result.exit_code == 0
    tui_config = json.loads((config / "tui.json").read_text(encoding="utf-8"))
    assert tui_config["plugin"][0] == "http://[::1"
    assert tui_config["plugin"][1] == "@mem9/opencode"
    assert str((plugin / "lib" / "tui.js").resolve()) in tui_config["plugin"]


def test_setup_opencode_keeps_tui_config_bytes_when_no_entry_changes(
    tmp_path: Path, monkeypatch, installed_agent_checks
) -> None:
    checkout = tmp_path / "checkout"
    plugin = _write_plugin(checkout)
    config = tmp_path / "config"
    config.mkdir()
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config)
    command = ["setup", "opencode", "--source", str(checkout)]

    first = CliRunner().invoke(create_cli([setup_app]), command)
    before = (config / "tui.json").read_bytes()
    second = CliRunner().invoke(create_cli([setup_app]), command)

    assert first.exit_code == 0
    assert second.exit_code == 0
    assert (config / "tui.json").read_bytes() == before


def test_setup_opencode_keeps_previous_install_when_tui_config_is_invalid(
    tmp_path: Path, monkeypatch, installed_agent_checks
) -> None:
    checkout = tmp_path / "checkout"
    plugin = _write_plugin(checkout)
    config = tmp_path / "config"
    config.mkdir()
    plugins_dir = config / "plugins"
    plugins_dir.mkdir()
    previous_plugin = plugins_dir / "powercontext-opencode.js"
    previous_plugin.write_text("export default {previous}\n", encoding="utf-8")
    (plugins_dir / ".powercontext-opencode.json").write_text(
        json.dumps({"schema": 1, "owner": "powercontext", "integration": "opencode-plugin"}), encoding="utf-8"
    )
    (config / "tui.json").write_text("{ not json", encoding="utf-8")
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config)

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", "opencode", "--source", str(checkout)])

    assert result.exit_code == 1
    assert "TUI config" in result.output
    assert previous_plugin.read_text(encoding="utf-8") == "export default {previous}\n"
    assert not (config / "skills" / "project-context").exists()


def test_opencode_skill_refresh_replaces_only_an_owned_installation(tmp_path: Path, monkeypatch) -> None:
    from powercontext.cli.guidance import END, START

    first, second = _write_plugin(tmp_path / "first"), _write_plugin(tmp_path / "second")
    for package, value in ((first, "first"), (second, "second")):
        skill = package / "skills/powercontext-project-context"
        (skill / "SKILL.md").write_text(f"{START}\n{value}\n{END}\n", encoding="utf-8")
        (skill / "references/memory.md").unlink()
    config = tmp_path / "config"
    configure_opencode(monkeypatch, config)
    install_plugin("opencode", source=str(first))
    install_plugin("opencode", source=str(second))
    target = config / "skills/powercontext-project-context"
    assert (target / "SKILL.md").read_text(encoding="utf-8") == f"{START}\nsecond\n{END}\n"
    assert not list(target.parent.glob(".powercontext-project-context.*"))


def test_interrupted_plugin_install_recovers_on_retry(tmp_path: Path, monkeypatch) -> None:
    package = _write_plugin(tmp_path / "source")
    config = tmp_path / "config"
    configure_opencode(monkeypatch, config)
    target = config / "plugins/powercontext-opencode.js"
    manifest = target.parent / ".powercontext-opencode.json"
    real_replace = os.replace

    def interrupted_replace(first, second):
        if Path(second) == target:
            raise OSError("publication failed")  # noqa: TRY003
        return real_replace(first, second)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupted_replace)
        with pytest.raises(SetupError):
            install_plugin("opencode", source=str(package))
    assert not target.exists()
    assert not manifest.exists()
    assert not list(config.rglob("*.tmp"))
    install_plugin("opencode", source=str(package))
    assert target.read_bytes() == (package / "lib/index.js").read_bytes()
    assert json.loads(manifest.read_text()) == {
        "schema": 1,
        "owner": "powercontext",
        "integration": "opencode-plugin",
        "memory_protocol": "atomic-artifact-v1",
    }


def test_setup_opencode_refuses_unowned_skill(tmp_path: Path, monkeypatch, installed_agent_checks) -> None:
    import powercontext.cli.opencode as opencode_cli

    checkout = tmp_path / "checkout"
    plugin = _write_plugin(checkout)
    config = tmp_path / "config"
    target = config / "skills" / "powercontext-project-context"
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text("user-owned\n", encoding="utf-8")
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(opencode_cli, "which", lambda _name: "/usr/bin/opencode")
    monkeypatch.setattr(opencode_cli, "_run_opencode", _fake_opencode(plugin, config))

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", "opencode", "--source", str(checkout)])

    assert result.exit_code == 1
    assert "is not owned by PowerContext" in result.output
    assert (target / "SKILL.md").read_text(encoding="utf-8") == "user-owned\n"
    assert not (config / "plugins" / "powercontext-opencode.js").exists()
    assert not (config / "plugins" / ".powercontext-opencode.json").exists()


def test_run_opencode_probe_executes_request_waits_for_nonce_and_stops_process(tmp_path: Path) -> None:
    import powercontext.cli.opencode as opencode_cli

    command, env, marker, pid_path = _write_probe_server(tmp_path, "success")

    opencode_cli._run_opencode_probe(command, env)

    assert marker.read_text(encoding="utf-8") == "expected-nonce"
    _assert_process_stopped(pid_path)


def test_run_opencode_probe_loads_opencode_2_plugins_through_its_api(tmp_path: Path) -> None:
    import powercontext.cli.opencode as opencode_cli

    command, env, marker, pid_path = _write_probe_server(tmp_path, "api")

    opencode_cli._run_opencode_probe(command, env | {"OPENCODE_PASSWORD": "probe-password"})

    assert marker.read_text(encoding="utf-8") == "expected-nonce"
    _assert_process_stopped(pid_path)


def test_run_opencode_probe_handles_process_exit_and_stops_process(tmp_path: Path) -> None:
    import powercontext.cli.opencode as opencode_cli

    command, env, marker, pid_path = _write_probe_server(tmp_path, "exit")

    opencode_cli._run_opencode_probe(command, env)

    assert not marker.exists()
    _assert_process_stopped(pid_path)


def test_run_opencode_probe_times_out_and_stops_process(tmp_path: Path, monkeypatch) -> None:
    import powercontext.cli.opencode as opencode_cli

    command, env, _marker, pid_path = _write_probe_server(tmp_path, "timeout")
    # Give the Python child time to publish its PID before testing timeout cleanup.
    monkeypatch.setattr(opencode_cli, "_ACTIVATION_PROBE_TIMEOUT", 2.0)

    with pytest.raises(SetupError, match="Cannot run"):
        opencode_cli._run_opencode_probe(command, env)

    _assert_process_stopped(pid_path)


def test_setup_opencode_requires_built_bundle(tmp_path: Path, monkeypatch, installed_agent_checks) -> None:
    import powercontext.cli.opencode as opencode_cli

    checkout = tmp_path / "checkout"
    plugin = _write_plugin(checkout, built=False)
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(opencode_cli, "which", lambda _name: "/usr/bin/opencode")
    monkeypatch.setattr(opencode_cli, "_run_opencode", _fake_opencode(plugin, tmp_path / "config"))

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", "opencode", "--source", str(checkout)])

    assert result.exit_code == 1
    assert "lib/index.js" in result.output


@pytest.mark.parametrize("output", ["1.17.9", "opencode v2.3.9", "opencode v3.0.0", "0.18.21"])
def test_setup_opencode_rejects_unsupported_version(
    output: str, tmp_path: Path, monkeypatch, installed_agent_checks
) -> None:
    import powercontext.cli.opencode as opencode_cli

    checkout = tmp_path / "checkout"
    _write_plugin(checkout)
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(opencode_cli, "which", lambda _name: "/usr/bin/opencode")
    monkeypatch.setattr(opencode_cli, "_run_opencode", lambda *_arguments: f"{output}\n")

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", "opencode", "--source", str(checkout)])

    assert result.exit_code == 1
    assert "PowerContext requires OpenCode v1.18.21 or newer in the 1.x line, or v2.4.1 or newer in the 2.x line" in (
        " ".join(result.output.split())
    )
    assert not (tmp_path / "config").exists()


@pytest.mark.parametrize("version", ["1.18.21", "1.19.6", "2.4.1", "2.10.0"])
def test_setup_opencode_installs_the_layout_of_each_supported_line(
    version: str, tmp_path: Path, monkeypatch, installed_agent_checks
) -> None:
    checkout = tmp_path / "checkout"
    plugin = _write_plugin(checkout)
    (plugin / "lib" / "index.js").write_text("export default {server, setup}\n", encoding="utf-8")
    (plugin / "lib" / "tui.js").write_text("export default {tui, setup}\n", encoding="utf-8")
    config = tmp_path / "config"
    config.mkdir()
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, version)

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", "opencode", "--source", str(checkout)])

    assert result.exit_code == 0, result.output
    plugins = config / "plugins"
    if version.startswith("1."):
        assert (plugins / "powercontext-opencode.js").read_bytes() == (plugin / "lib" / "index.js").read_bytes()
        assert not (plugins / "powercontext-opencode").exists()
        tui = json.loads((config / "tui.json").read_text(encoding="utf-8"))
        assert str((plugin / "lib" / "tui.js").resolve()) in tui["plugin"]
    else:
        directory = plugins / "powercontext-opencode"
        assert sorted(path.name for path in directory.iterdir()) == ["index.js", "tui.js"]
        assert (directory / "index.js").read_bytes() == (plugin / "lib" / "index.js").read_bytes()
        assert (directory / "tui.js").read_bytes() == (plugin / "lib" / "tui.js").read_bytes()
        assert not (plugins / "powercontext-opencode.js").exists()
        assert not (config / "tui.json").exists()
        assert not (config / "cli.json").exists()
    assert (config / "skills" / "powercontext-project-context" / "SKILL.md").is_file()


def test_setup_opencode_2_replaces_the_opencode_1_installation(
    tmp_path: Path, monkeypatch, installed_agent_checks
) -> None:
    checkout = tmp_path / "checkout"
    plugin = _write_plugin(checkout)
    config = tmp_path / "config"
    config.mkdir()
    (config / "tui.json").write_text(json.dumps({"plugin": ["@mem9/opencode"]}), encoding="utf-8")
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "1.19.6")
    setup = ["setup", "opencode", "--source", str(checkout)]
    assert CliRunner().invoke(create_cli([setup_app]), setup).exit_code == 0
    tui_bundle = str((plugin / "lib" / "tui.js").resolve())
    # OpenCode 2's first start copies the tui.json entries into its own terminal config.
    (config / "cli.json").write_text(
        f'{{\n  // migrated\n  "theme": {{"name": "opencode"}},\n  "plugins": ["@mem9/opencode", {json.dumps(tui_bundle)}],\n}}\n',
        encoding="utf-8",
    )

    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "2.4.1")
    result = CliRunner().invoke(create_cli([setup_app]), setup)

    assert result.exit_code == 0, result.output
    assert not (config / "plugins" / "powercontext-opencode.js").exists()
    assert (config / "plugins" / "powercontext-opencode" / "index.js").is_file()
    assert json.loads((config / "tui.json").read_text(encoding="utf-8")) == {"plugin": ["@mem9/opencode"]}
    cli = (config / "cli.json").read_text(encoding="utf-8")
    assert "// migrated" in cli
    import powercontext.cli.opencode as opencode_cli

    assert json.loads(opencode_cli._strip_jsonc(cli)) == {"theme": {"name": "opencode"}, "plugins": ["@mem9/opencode"]}

    # Back on OpenCode 1, setup restores the plugin file and the tui.json entry.
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "1.19.6")
    assert CliRunner().invoke(create_cli([setup_app]), setup).exit_code == 0
    assert (config / "plugins" / "powercontext-opencode.js").is_file()
    assert not (config / "plugins" / "powercontext-opencode").exists()
    assert tui_bundle in json.loads((config / "tui.json").read_text(encoding="utf-8"))["plugin"]


def test_setup_opencode_2_reads_tui_entries_that_carry_options(
    tmp_path: Path, monkeypatch, installed_agent_checks
) -> None:
    import powercontext.cli.opencode as opencode_cli

    checkout = tmp_path / "checkout"
    plugin = _write_plugin(checkout)
    config = tmp_path / "config"
    config.mkdir()
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "1.19.6")
    setup = ["setup", "opencode", "--source", str(checkout)]
    assert CliRunner().invoke(create_cli([setup_app]), setup).exit_code == 0
    tui_bundle = (plugin / "lib" / "tui.js").resolve()
    # OpenCode 2's first start copies a tui.json entry that has options as an object.
    other = {"package": "@other/opencode-tui", "options": {"compact": True}}
    entries = ["@mem9/opencode", {"package": str(tui_bundle), "options": {"compact": True}}, other]
    (config / "cli.json").write_text(json.dumps({"plugins": entries}), encoding="utf-8")

    # tui.json's entry and the object in cli.json each load the bundle, and another agent's removal must see both.
    assert [path for _, path in opencode_cli.checkout_links()[0]].count(tui_bundle) == 2

    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "2.4.1")
    result = CliRunner().invoke(create_cli([setup_app]), setup)

    assert result.exit_code == 0, result.output
    assert json.loads((config / "cli.json").read_text(encoding="utf-8")) == {"plugins": ["@mem9/opencode", other]}


@pytest.mark.parametrize("recorded", [None, ["index.js", "tui.js", "../index.js"], ["index.js", "tui.js", "D:x.js"]])
def test_setup_opencode_2_refuses_an_unowned_plugin_directory(
    tmp_path: Path, monkeypatch, installed_agent_checks, recorded: list[str] | None
) -> None:
    checkout = tmp_path / "checkout"
    plugin = _write_plugin(checkout)
    config = tmp_path / "config"
    (config / "plugins" / "powercontext-opencode").mkdir(parents=True)
    (config / "plugins" / "powercontext-opencode" / "index.js").write_text("mine\n", encoding="utf-8")
    if recorded is not None:
        # A manifest that names a file outside the directory does not make it PowerContext's.
        identity = {"schema": 1, "owner": "powercontext", "integration": "opencode-plugin"}
        manifest = json.dumps({**identity, "plugin_directory": recorded})
        (config / "plugins" / ".powercontext-opencode.json").write_text(manifest, encoding="utf-8")
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "2.4.1")

    result = CliRunner().invoke(create_cli([setup_app]), ["setup", "opencode", "--source", str(checkout)])

    assert result.exit_code == 1
    assert "not owned by PowerContext" in " ".join(result.output.split())
    assert (config / "plugins" / "powercontext-opencode" / "index.js").read_text(encoding="utf-8") == "mine\n"


def test_doctor_opencode_2_checks_the_plugin_directory_without_debug_config(
    tmp_path: Path, monkeypatch, server_checks
) -> None:
    import powercontext.cli.opencode as opencode_cli

    plugin = _write_plugin(tmp_path / "checkout")
    config = tmp_path / "config"
    config.mkdir()
    # The fake answers `debug config` only for OpenCode 1, which prints the resolved config; OpenCode 2 starts its
    # background service for it.
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "2.4.1")
    install_plugin("opencode", source=str(plugin))
    launches: list[dict[str, str]] = []

    def probe(command: list[str], env: dict[str, str]) -> None:
        assert command[1] == "serve"
        launches.append(env)
        Path(env["POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH"]).write_text(
            env["POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE"], encoding="utf-8"
        )

    monkeypatch.setattr(opencode_cli, "_run_opencode_probe", probe)

    result = CliRunner().invoke(create_cli([doctor_app]), ["doctor", "opencode", "--json"])

    assert result.exit_code == 0, result.output
    checks = json.loads(result.output)["hosts"]["opencode"]["checks"]
    assert len(launches) == 1
    assert launches[0]["OPENCODE_PASSWORD"]
    assert checks["opencode"]["status"] == "ok"
    assert checks["plugin"]["detail"] == "powercontext-opencode is configured and active"
    assert checks["skill"]["status"] == "ok"

    (config / "plugins" / "powercontext-opencode" / "index.js").unlink()
    launches.clear()
    result = CliRunner().invoke(create_cli([doctor_app]), ["doctor", "opencode", "--json"])

    assert result.exit_code == 1
    assert launches == []
    checks = json.loads(result.output)["hosts"]["opencode"]["checks"]
    assert checks["plugin"]["detail"] == "PowerContext OpenCode plugin is not configured"


def test_doctor_opencode_1_reports_an_opencode_2_installation_as_not_configured(
    tmp_path: Path, monkeypatch, server_checks
) -> None:
    import powercontext.cli.opencode as opencode_cli

    plugin = _write_plugin(tmp_path / "checkout")
    config = tmp_path / "config"
    config.mkdir()
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "2.4.1")
    install_plugin("opencode", source=str(plugin))
    # OpenCode downgraded without rerunning setup: OpenCode 1 does not load the plugin directory.
    _patch_opencode_runtime(tmp_path, monkeypatch, plugin, config, "1.19.5")
    run = opencode_cli._run_opencode
    # OpenCode 1 resolves plugin files in the plugins directory, and there is none.
    monkeypatch.setattr(
        opencode_cli,
        "_run_opencode",
        lambda *arguments, env=None: (
            json.dumps({"plugin": []}) if arguments == ("debug", "config") else run(*arguments, env=env)
        ),
    )
    launches: list[list[str]] = []
    monkeypatch.setattr(opencode_cli, "_run_opencode_probe", lambda command, env: launches.append(command))

    result = CliRunner().invoke(create_cli([doctor_app]), ["doctor", "opencode", "--json"])

    assert result.exit_code == 1
    assert launches == []
    checks = json.loads(result.output)["hosts"]["opencode"]["checks"]
    assert checks["plugin"]["detail"] == "PowerContext OpenCode plugin is not configured"


def test_doctor_opencode_reports_plugin_when_another_plugin_writes_to_stdout(
    tmp_path: Path, monkeypatch, server_checks
) -> None:
    import powercontext.cli.opencode as opencode_cli

    plugin = _write_plugin(tmp_path / "checkout")
    config = tmp_path / "config"
    configure_opencode(monkeypatch, config)
    install_plugin("opencode", source=str(plugin))
    monkeypatch.setattr(opencode_cli, "which", lambda _name: "/usr/bin/opencode")
    fake_opencode = _fake_opencode(plugin, config)

    def noisy(*arguments: str, env: dict[str, str] | None = None) -> str:
        output = fake_opencode(*arguments, env=env)
        if arguments == ("debug", "config"):
            return f"[another-plugin] initialized\n{output}"
        return output

    monkeypatch.setattr(opencode_cli, "_run_opencode", noisy)
    monkeypatch.setattr(
        opencode_cli,
        "_run_opencode_probe",
        lambda _command, env: Path(env["POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH"]).write_text(
            env["POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE"], encoding="utf-8"
        ),
    )

    result = CliRunner().invoke(create_cli([doctor_app]), ["doctor", "opencode", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)["hosts"]["opencode"]
    assert payload["checks"]["plugin"]["status"] == "ok"
    assert payload["checks"]["skill"]["status"] == "ok"


def test_doctor_opencode_rejects_configured_but_inactive_plugin(tmp_path: Path, monkeypatch, server_checks) -> None:
    import powercontext.cli.opencode as opencode_cli

    plugin = _write_plugin(tmp_path / "checkout with spaces")
    config = tmp_path / "config"
    configure_opencode(monkeypatch, config)
    install_plugin("opencode", source=str(plugin))
    monkeypatch.setattr(opencode_cli, "which", lambda _name: "/usr/bin/opencode")

    def inactive(*arguments: str, env: dict[str, str] | None = None) -> str:
        del env
        if arguments == ("--version",):
            return "1.18.21\n"
        if arguments == ("debug", "paths"):
            return f"config     {config}\n"
        if arguments == ("debug", "config"):
            return json.dumps({"plugin": [plugin.as_uri()]})
        raise AssertionError(arguments)

    monkeypatch.setattr(opencode_cli, "_run_opencode", inactive)
    monkeypatch.setattr(opencode_cli, "_run_opencode_probe", lambda _command, _env: None)

    result = CliRunner().invoke(create_cli([doctor_app]), ["doctor", "opencode", "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.output)["hosts"]["opencode"]
    assert payload["checks"]["plugin"]["status"] == "failed"
    assert "did not activate" in payload["checks"]["plugin"]["detail"]


def _record_opencode_serve(monkeypatch, *, activate: bool) -> list[list[str]]:
    """Stand in for `opencode serve` at the process boundary and record each launch."""

    launches: list[list[str]] = []
    real_popen = subprocess.Popen

    class FakeServe:
        def __init__(self, command: list[str], **kwargs) -> None:
            launches.append(command)
            if activate:
                env = kwargs["env"]
                Path(env["POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH"]).write_text(
                    env["POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE"], encoding="utf-8"
                )

        def poll(self) -> int:
            return 0

    def popen(command, *args, **kwargs):
        if list(command[1:2]) == ["serve"]:
            return FakeServe(command, **kwargs)
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return launches


def test_doctor_opencode_does_not_start_serve_when_plugin_is_not_configured(
    tmp_path: Path, monkeypatch, server_checks
) -> None:
    import powercontext.cli.opencode as opencode_cli

    config = tmp_path / "config"
    config.mkdir()
    configure_opencode(monkeypatch, config)

    def unconfigured(*arguments: str, env: dict[str, str] | None = None) -> str:
        del env
        if arguments == ("debug", "config"):
            return json.dumps({"plugin": ["@other/opencode-plugin"]})
        raise AssertionError(arguments)

    monkeypatch.setattr(opencode_cli, "_run_opencode", unconfigured)
    launches = _record_opencode_serve(monkeypatch, activate=True)

    result = CliRunner().invoke(create_cli([doctor_app]), ["doctor", "opencode", "--json"])

    assert result.exit_code == 1
    checks = json.loads(result.output)["hosts"]["opencode"]["checks"]
    assert launches == []
    assert checks["opencode"]["status"] == "ok"
    assert checks["plugin"] == {
        "ok": False,
        "status": "failed",
        "detail": "PowerContext OpenCode plugin is not configured",
    }
    assert checks["plugin_memory_protocol"]["status"] == "degraded"
    assert checks["skill"]["status"] == "failed"
    assert checks["skill"]["detail"] == "PowerContext OpenCode Skill is not installed"


def test_doctor_opencode_probes_activation_when_plugin_is_configured(
    tmp_path: Path, monkeypatch, server_checks
) -> None:
    import powercontext.cli.opencode as opencode_cli

    plugin = _write_plugin(tmp_path / "checkout")
    config = tmp_path / "config"
    configure_opencode(monkeypatch, config)
    install_plugin("opencode", source=str(plugin))
    monkeypatch.setattr(opencode_cli, "_run_opencode", _fake_opencode(plugin, config))
    launches = _record_opencode_serve(monkeypatch, activate=True)

    result = CliRunner().invoke(create_cli([doctor_app]), ["doctor", "opencode", "--json"])

    assert result.exit_code == 0
    checks = json.loads(result.output)["hosts"]["opencode"]["checks"]
    assert [command[1] for command in launches] == ["serve"]
    assert checks["plugin"]["status"] == "ok"
    assert checks["plugin"]["detail"] == "powercontext-opencode is configured and active"
