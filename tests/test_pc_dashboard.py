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

"""``pc dashboard`` against a real loopback listener standing in for Core."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from powercontext.cli.pc import dashboard as dashboard_module
from powercontext.cli.pc import up as up_module
from powercontext.cli.pc.app import app
from powercontext.cli.pc.status import CoreOwner
from powercontext.service.environment import write_protected_file


class _Core(BaseHTTPRequestHandler):
    dashboard_status = 200

    def do_GET(self) -> None:
        code = self.dashboard_status if self.path == "/dashboard/" else 404
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - BaseHTTPRequestHandler signature.
        return None


@pytest.fixture
def core_server() -> Iterator[tuple[str, type[_Core]]]:
    handler = type("Core", (_Core,), {})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", handler
    finally:
        server.shutdown()
        server.server_close()


class _Snapshot:
    def __init__(self, owner: CoreOwner, running: bool, endpoint: str) -> None:
        self.owner, self.running, self.endpoint = owner, running, endpoint

    def inspect(self) -> up_module.CoreSnapshot:
        return up_module.CoreSnapshot(
            owner=self.owner, running=self.running, ready=self.running, endpoint=self.endpoint
        )

    def mutation(self) -> nullcontext[None]:  # pragma: no cover - dashboard never changes Core
        raise AssertionError("pc dashboard must not change Core")  # noqa: TRY003


@pytest.fixture
def opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setenv("POWERCONTEXT_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    seen: list[str] = []
    monkeypatch.setattr(dashboard_module, "desktop_app", lambda: None)
    monkeypatch.setattr(dashboard_module, "open_desktop", lambda app: seen.append(f"desktop:{app}") or True)
    monkeypatch.setattr(dashboard_module, "open_url", lambda url: seen.append(url) or True)
    return seen


def _core(monkeypatch: pytest.MonkeyPatch, url: str, *, owner: CoreOwner = CoreOwner.CLI, running: bool = True) -> None:
    monkeypatch.setattr(up_module, "core_control", lambda: _Snapshot(owner, running, url))


def test_installed_desktop_opens_instead_of_the_browser(
    opened: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app_path = tmp_path / "PowerContext Desktop.app"
    monkeypatch.setattr(dashboard_module, "desktop_app", lambda: app_path)

    result = CliRunner().invoke(app, ["dashboard"])

    assert result.exit_code == 0
    assert opened == [f"desktop:{app_path}"]


def test_web_opens_cores_dashboard_even_with_desktop_installed(
    opened: list[str], monkeypatch: pytest.MonkeyPatch, core_server: tuple[str, type[_Core]], tmp_path: Path
) -> None:
    url, _handler = core_server
    _core(monkeypatch, url)
    monkeypatch.setattr(dashboard_module, "desktop_app", lambda: tmp_path / "PowerContext Desktop.app")

    result = CliRunner().invoke(app, ["dashboard", "--web"])

    assert result.exit_code == 0, result.output
    assert opened == [f"{url}/dashboard/"]
    assert f"{url}/dashboard/" in result.output


def test_a_turned_off_dashboard_is_explained_instead_of_opened(
    opened: list[str], monkeypatch: pytest.MonkeyPatch, core_server: tuple[str, type[_Core]]
) -> None:
    url, handler = core_server
    handler.dashboard_status = 404
    _core(monkeypatch, url)

    result = CliRunner().invoke(app, ["dashboard"])

    assert result.exit_code == 1
    assert "turned off" in result.output
    # A pc-managed Core is switched with a command, never by editing an immutable revision by hand.
    assert "`pc up --dashboard on`" in result.output
    assert "revisions" not in result.output
    assert opened == []


def test_an_external_core_with_the_dashboard_off_is_told_where_to_turn_it_on(
    opened: list[str], monkeypatch: pytest.MonkeyPatch, core_server: tuple[str, type[_Core]]
) -> None:
    url, handler = core_server
    handler.dashboard_status = 404
    _core(monkeypatch, url, owner=CoreOwner.EXTERNAL)

    result = CliRunner().invoke(app, ["dashboard", "--web"])

    assert result.exit_code == 1
    assert "pc did not start" in result.output
    assert "POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true" in result.output
    assert "pc up" not in result.output
    assert opened == []


def test_a_desktop_core_with_the_dashboard_off_points_to_desktop(
    opened: list[str], monkeypatch: pytest.MonkeyPatch, core_server: tuple[str, type[_Core]]
) -> None:
    url, handler = core_server
    handler.dashboard_status = 404
    _core(monkeypatch, url, owner=CoreOwner.DESKTOP)

    result = CliRunner().invoke(app, ["dashboard", "--web"])

    assert result.exit_code == 1
    assert "Desktop" in result.output
    assert opened == []


def test_dashboard_turned_off_in_the_core_settings_is_reported_without_asking_core(
    opened: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, core_server: tuple[str, type[_Core]]
) -> None:
    url, _handler = core_server
    write_protected_file(tmp_path / "config" / "core.env", b"POWERCONTEXT_SERVER_DASHBOARD_ENABLED=false\n")
    _core(monkeypatch, url)

    result = CliRunner().invoke(app, ["dashboard"])

    assert result.exit_code == 1
    assert "turned off" in result.output
    assert opened == []


def test_a_stopped_core_asks_for_pc_up(opened: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    _core(monkeypatch, "http://127.0.0.1:9", running=False)

    result = CliRunner().invoke(app, ["dashboard"])

    assert result.exit_code == 1
    assert "pc up" in result.output
    assert opened == []


def test_a_stopped_desktop_core_points_to_desktop(opened: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    _core(monkeypatch, "http://127.0.0.1:9", owner=CoreOwner.DESKTOP, running=False)

    result = CliRunner().invoke(app, ["dashboard", "--web"])

    assert result.exit_code == 1
    assert "start it from PowerContext Desktop" in result.output
    assert "pc up" not in result.output
    assert opened == []
