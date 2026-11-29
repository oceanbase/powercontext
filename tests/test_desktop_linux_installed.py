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
    assert UI_MODULE.PACKAGED_ORIGIN == "tauri://localhost"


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
