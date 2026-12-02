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

"""Regression tests for the real Linux installed-package acceptance boundary."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "linux_installed_acceptance", ROOT / "desktop/tests/linux_installed_acceptance.py"
)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
EXECUTABLE = MODULE.EXECUTABLE
session_evidence = MODULE.session_evidence

UI_SPEC = importlib.util.spec_from_file_location("installed_linux_ui", ROOT / "desktop/tests/installed_linux_ui.py")
assert UI_SPEC is not None and UI_SPEC.loader is not None
UI_MODULE = importlib.util.module_from_spec(UI_SPEC)
UI_SPEC.loader.exec_module(UI_MODULE)


@pytest.mark.parametrize(
    ("status", "expected_removal"),
    [
        ("install ok installed", True),
        ("install ok unpacked", True),
        ("deinstall ok config-files", False),
        ("", False),
    ],
)
def test_install_attempt_cleanup_uses_actual_package_status(
    monkeypatch: pytest.MonkeyPatch, status: str, expected_removal: bool
) -> None:
    removed: list[bool] = []
    monkeypatch.setattr(MODULE, "package_status", lambda: status)
    monkeypatch.setattr(MODULE, "remove", lambda: removed.append(True))

    MODULE.remove_after_install_attempt()

    assert bool(removed) is expected_removal


def test_wayland_session_requires_gnome_and_wayland_display(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "ubuntu:GNOME")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("DISPLAY", ":1")
    evidence = session_evidence("wayland")
    assert evidence["session_type"] == "wayland"
    assert evidence["desktop"] == "ubuntu:GNOME"


def test_x11_session_requires_display(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert session_evidence("x11")["display"] == ":0"


def test_non_gnome_or_wrong_session_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.setenv("DISPLAY", ":0")
    with pytest.raises(ValueError, match="GNOME"):
        session_evidence("x11")


def test_installed_acceptance_uses_the_normal_system_executable() -> None:
    assert Path("/usr/bin/powercontext-desktop") == EXECUTABLE
    assert os.path.isabs(EXECUTABLE)


def test_linux_ui_harness_uses_the_packaged_tauri_capability() -> None:
    capabilities = UI_MODULE.tauri_capabilities(EXECUTABLE)
    assert capabilities == {
        "capabilities": {
            "alwaysMatch": {
                "browserName": "wry",
                "tauri:options": {"application": "/usr/bin/powercontext-desktop"},
            }
        }
    }


def test_linux_ui_harness_accepts_the_linux_tauri_origin() -> None:
    assert UI_MODULE.PACKAGED_ORIGIN == ("tauri", "localhost")


def test_linux_ui_harness_accepts_the_actual_packaged_page() -> None:
    class Client:
        def post(self, _path: str, **kwargs):
            assert kwargs["json"]["args"] == ["Desktop persisted profile"]
            return httpx.Response(
                200,
                request=httpx.Request("POST", "http://127.0.0.1/session/test/execute/sync"),
                json={
                    "value": {
                        "url": "tauri://localhost/",
                        "title": "PowerContext Desktop",
                        "body": "Desktop persisted profile",
                        "main": True,
                        "profile": True,
                    }
                },
            )

    assert UI_MODULE.wait_packaged_page(Client(), "/session/test", "Desktop persisted profile") == {
        "url": "tauri://localhost/",
        "title": "PowerContext Desktop",
    }


def test_linux_ui_harness_waits_for_previous_versions_profile_without_new_navigation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(UI_MODULE.time, "sleep", lambda _seconds: None)

    class Client:
        calls = 0

        def post(self, _path: str, **kwargs):
            self.calls += 1
            if self.calls == 2:
                assert "return Boolean(button)" in kwargs["json"]["script"]
                value: object = False
            else:
                value = {
                    "url": "tauri://localhost",
                    "title": "PowerContext Desktop",
                    "body": "Overview" if self.calls == 1 else "Desktop persisted profile",
                    "main": True,
                    "profile": self.calls == 3,
                }
            return httpx.Response(
                200,
                request=httpx.Request("POST", "http://127.0.0.1/session/test/execute/sync"),
                json={"value": value},
            )

    client = Client()
    assert UI_MODULE.wait_packaged_page(client, "/session/test", "Desktop persisted profile") == {
        "url": "tauri://localhost",
        "title": "PowerContext Desktop",
    }
    assert client.calls == 3


def test_linux_ui_failure_captures_screenshot_before_webdriver_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = tmp_path / "driver"
    driver.write_bytes(b"driver")
    monkeypatch.setattr(UI_MODULE, "executable_in_path", lambda *_args: driver)
    monkeypatch.setattr(UI_MODULE, "free_port", lambda: 12345)
    monkeypatch.setattr(UI_MODULE, "start_driver", lambda *_args: object())
    monkeypatch.setattr(UI_MODULE, "wait_endpoint", lambda *_args: None)
    monkeypatch.setattr(UI_MODULE, "terminate_process_group", lambda *_args: None)

    def failed_page(*_args):
        raise UI_MODULE.HarnessFailure("packaged_page_failed")

    monkeypatch.setattr(UI_MODULE, "wait_packaged_page", failed_page)

    class Client:
        def __init__(self, **_kwargs):
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.closed = True

        def post(self, _path: str, **_kwargs):
            return httpx.Response(
                200,
                request=httpx.Request("POST", "http://127.0.0.1/session"),
                json={"value": {"sessionId": "test", "capabilities": {}}},
            )

        def get(self, _path: str, **_kwargs):
            assert not self.closed
            return httpx.Response(
                200,
                request=httpx.Request("GET", "http://127.0.0.1/session/test/screenshot"),
                json={"value": "c2NyZWVuc2hvdA=="},
            )

        def delete(self, _path: str):
            return httpx.Response(200)

    monkeypatch.setattr(UI_MODULE.httpx, "Client", Client)
    report: dict[str, object] = {}
    with pytest.raises(UI_MODULE.HarnessFailure, match="packaged_page_failed"):
        UI_MODULE.run_ui(driver, {}, tmp_path / "evidence", report)
    assert report["screenshotCaptured"] is True
    assert (tmp_path / "evidence/linux-installed-ui.png").read_bytes() == b"screenshot"


def test_linux_ui_harness_accepts_explicit_driver_paths(tmp_path: Path) -> None:
    tauri_driver = tmp_path / "tauri-driver"
    webkit_driver = tmp_path / "WebKitWebDriver"
    for driver in (tauri_driver, webkit_driver):
        driver.write_bytes(b"#!/bin/sh\n")
        driver.chmod(0o755)
    environment = {
        "TAURI_DRIVER": str(tauri_driver),
        "WEBKIT_WEBDRIVER": str(webkit_driver),
        "PATH": "",
    }
    assert UI_MODULE.executable_in_path("tauri-driver", environment) == tauri_driver
    assert UI_MODULE.executable_in_path("WebKitWebDriver", environment) == webkit_driver
