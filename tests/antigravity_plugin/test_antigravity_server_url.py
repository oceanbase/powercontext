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

"""The Server that the installed Hooks and doctor choose from setup, the MCP configuration, and the environment."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

from powercontext.cli.antigravity import AntigravityInstaller, antigravity_plugin_dir
from powercontext.cli.installation import PluginSource, SetupError, setup
from powercontext.cli.native_transport import resolve_host_transport
from powercontext.cli.transport import SetupTransport

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_PLUGIN = "integrations/antigravity/plugins/powercontext"
_SETUP_URL = "http://127.0.0.1:18001"
_SHARED_URL = "http://127.0.0.1:18002"
_HOST_URL = "http://127.0.0.1:18003"
_PACKAGED_URL = "http://127.0.0.1:8000"


def _install() -> Path:
    return Path(AntigravityInstaller().install(PluginSource(str(_REPOSITORY_ROOT)))["plugin_path"])


def _set_up(server_url: str) -> Path:
    plugin = _install()
    AntigravityInstaller().configure(
        SetupTransport(host="antigravity", server_url=server_url, allow_insecure_http=False)
    )
    return plugin


def _run(plugin: Path, home: Path, *arguments: str, payload: object = None) -> str:
    """Run plugin code as Antigravity does: from the plugin directory, without site packages."""

    environment = {name: value for name, value in os.environ.items() if name not in {"PYTHONPATH", "VIRTUAL_ENV"}}
    completed = subprocess.run(
        [sys.executable, "-S", *arguments],
        cwd=plugin,
        env={**environment, "HOME": str(home), "USERPROFILE": str(home), "PLUGIN_DATA": str(home / "plugin-data")},
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )
    return completed.stdout


@pytest.fixture
def scope_server() -> Iterator[tuple[str, list[str]]]:
    """Answer Scope lookups and record their paths."""

    paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            paths.append(self.path)
            body = json.dumps({"scope_id": "scope-from-setup"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *_args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", paths
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_shared_variable_does_not_block_mcp_calls_after_setup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scope_server: tuple[str, list[str]]
) -> None:
    server_url, paths = scope_server
    plugin = _set_up(server_url)
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", _SHARED_URL)
    payload = {
        "conversationId": "conversation",
        "cwd": str(tmp_path),
        "workspacePaths": [str(tmp_path)],
        "toolCall": {
            "name": "call_mcp_tool",
            "args": {
                "ServerName": "powercontext_powercontext",
                "ToolName": "search_memory",
                "Arguments": {"query": "release checklist"},
            },
        },
    }

    decision: dict[str, Any] = json.loads(_run(plugin, tmp_path, "hooks/bind_tools.py", payload=payload))

    assert decision == {
        "decision": "ask",
        "overwrite": {"Arguments": {"query": "release checklist", "scope_id": "scope-from-setup"}},
    }
    assert paths == ["/v1/scope-bindings/resolve"]


def _hook_url(plugin: Path, home: Path) -> str:
    code = (
        "from antigravity_settings import AntigravityPluginSettings as Settings; "
        "print(Settings.from_environment().server_url)"
    )
    return _run(plugin, home, "-c", code).strip()


def _assert_hook_and_doctor_use(plugin: Path, home: Path, expected: str) -> None:
    assert _hook_url(plugin, home) == expected
    assert resolve_host_transport("antigravity")[0] == expected


def test_configuration_files_precede_the_shared_variable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", _SHARED_URL)
    plugin = _set_up(_SETUP_URL)
    _assert_hook_and_doctor_use(plugin, tmp_path, _SETUP_URL)

    (plugin / "powercontext.json").unlink()
    _assert_hook_and_doctor_use(plugin, tmp_path, _SETUP_URL)  # From the shared Client settings.

    Path(os.environ["POWERCONTEXT_CLIENT_CONFIG_FILE"]).unlink()
    _assert_hook_and_doctor_use(plugin, tmp_path, _SETUP_URL)  # From mcp_config.json.

    (plugin / "mcp_config.json").unlink()
    _assert_hook_and_doctor_use(plugin, tmp_path, _SHARED_URL)


def test_plugin_copy_without_setup_uses_its_mcp_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plugin = _install()
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", _SHARED_URL)

    _assert_hook_and_doctor_use(plugin, tmp_path, _PACKAGED_URL)


def test_antigravity_variable_moves_only_the_hook(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plugin = _set_up(_SETUP_URL)
    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_SERVER_URL", _HOST_URL)

    assert _hook_url(plugin, tmp_path) == _HOST_URL
    with pytest.raises(ValueError, match="Antigravity Hook and MCP URLs differ"):
        resolve_host_transport("antigravity")


def _older_source(directory: Path) -> str:
    """Copy the plugin with the metadata of v1.6.4, whose Hooks read the shared variable before the saved Server."""

    shutil.copytree(_REPOSITORY_ROOT / _PLUGIN, directory / _PLUGIN)
    metadata = {"powercontext": {"memoryProtocol": "atomic-artifact-v1"}}
    (directory / _PLUGIN / ".powercontext.json").write_text(json.dumps(metadata), encoding="utf-8")
    return str(directory)


def test_setup_refuses_a_variable_that_the_selected_plugin_reads_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", _SHARED_URL)
    with pytest.raises(SetupError, match="Unset POWERCONTEXT_CLIENT_SERVER_URL"):
        setup("antigravity", _older_source(tmp_path / "older"), server_url=_SETUP_URL)
    assert not antigravity_plugin_dir().exists()

    setup("antigravity", str(_REPOSITORY_ROOT), server_url=_SETUP_URL)
    _assert_hook_and_doctor_use(antigravity_plugin_dir(), tmp_path, _SETUP_URL)

    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_SERVER_URL", _HOST_URL)
    with pytest.raises(SetupError, match="Unset POWERCONTEXT_ANTIGRAVITY_SERVER_URL"):
        setup("antigravity", str(_REPOSITORY_ROOT), server_url=_SETUP_URL)


def test_older_installed_plugin_keeps_the_conflict_diagnostics(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    setup("antigravity", _older_source(tmp_path / "older"), server_url=_SETUP_URL)
    assert resolve_host_transport("antigravity")[0] == _SETUP_URL

    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", _SHARED_URL)
    with pytest.raises(ValueError, match="Antigravity Hook and MCP URLs differ"):
        resolve_host_transport("antigravity")
    connection = SetupTransport(host="antigravity", server_url=_SETUP_URL, allow_insecure_http=False)
    with pytest.raises(SetupError, match="Unset POWERCONTEXT_CLIENT_SERVER_URL"):
        AntigravityInstaller().configure(connection)
