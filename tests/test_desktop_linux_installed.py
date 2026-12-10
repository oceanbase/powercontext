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

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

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


def cleanup_module_for(module: Any) -> Any:
    return MODULE if module is MODULE else sys.modules[UI_MODULE.remove_after_install_attempt.__module__]


@pytest.mark.parametrize(
    ("initial_status", "status", "expected_removal"),
    [
        ("", "install ok installed", True),
        ("", "install ok unpacked", True),
        ("", "install ok half-configured", True),
        ("", "", False),
        ("deinstall ok config-files", "deinstall ok config-files", False),
        ("hold ok installed", "hold ok installed", False),
    ],
)
def test_install_attempt_cleanup_uses_actual_package_status(
    monkeypatch: pytest.MonkeyPatch, initial_status: str, status: str, expected_removal: bool
) -> None:
    removed: list[bool] = []
    monkeypatch.setattr(MODULE, "package_status", lambda: status)
    monkeypatch.setattr(MODULE, "remove", lambda: removed.append(True))

    MODULE.remove_after_install_attempt(initial_status)

    assert bool(removed) is expected_removal


@pytest.mark.parametrize("module", [MODULE, UI_MODULE])
@pytest.mark.parametrize(
    "status", ["install ok installed", "hold ok installed", "install ok unpacked", "install ok half-configured"]
)
def test_existing_package_is_rejected_before_any_install_or_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: Any, status: str
) -> None:
    monkeypatch.setattr(module, "session_evidence", lambda _session: {"session_type": "x11"})
    monkeypatch.setattr(module, "package_status", lambda: status)
    monkeypatch.setattr(module, "verify_package", lambda *_args, **_kwargs: pytest.fail("package inspected"))
    monkeypatch.setattr(module, "install", lambda _package: pytest.fail("pre-existing package replaced"))
    monkeypatch.setattr(cleanup_module_for(module), "remove", lambda: pytest.fail("pre-existing package removed"))

    with pytest.raises(ValueError, match="pre-existing Desktop package"):
        module.qualify(tmp_path / "candidate.deb", "x11")


@pytest.mark.parametrize("module", [MODULE, UI_MODULE])
@pytest.mark.parametrize("after_attempt", ["", "install ok unpacked"])
def test_failed_install_only_cleans_up_a_package_created_by_this_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: Any, after_attempt: str
) -> None:
    package = tmp_path / "candidate.deb"
    package.write_bytes(b"candidate")
    state = {"status": "", "removed": False}
    monkeypatch.setattr(module, "session_evidence", lambda _session: {"session_type": "x11"})
    monkeypatch.setattr(module, "package_status", lambda: state["status"])
    monkeypatch.setattr(cleanup_module_for(module), "package_status", lambda: state["status"])
    monkeypatch.setattr(module, "verify_package", lambda *_args, **_kwargs: {"package": {"version": "0.1.0"}})

    class Server:
        def post(self, _path: str, **_kwargs):
            return httpx.Response(
                200,
                request=httpx.Request("POST", "http://127.0.0.1/v1/memory/remember"),
                json={"records": [{"artifact": {"artifact_id": "test", "revision": 1}}]},
            )

    @contextmanager
    def fixture(**_kwargs):
        yield Server(), "scope-test", "wheel-digest"

    monkeypatch.setattr(module, "isolated_server", fixture)
    monkeypatch.setattr(module, "saved_reference", lambda _value: {})

    def failed_install(_package: Path) -> None:
        state["status"] = after_attempt
        raise ValueError("apt install failed")  # noqa: TRY003 - controlled installation failure

    monkeypatch.setattr(module, "install", failed_install)

    def remove() -> None:
        state["removed"] = True
        state["status"] = ""

    monkeypatch.setattr(cleanup_module_for(module), "remove", remove)
    with pytest.raises(ValueError, match="apt install failed"):
        module.qualify(package, "x11")
    assert state["removed"] is bool(after_attempt)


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


def test_installed_workflow_opens_memories_before_the_scope_switcher(monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = sys.modules[UI_MODULE.exercise_memory.__module__]

    class ReachedScopePicker(Exception):
        pass

    class Server:
        base_url = "http://127.0.0.1:9999"

    class Page:
        def __init__(self, _client, _prefix):
            self.buttons = []

        def button(self, label):
            self.buttons.append(label)

        def type(self, _xpath, _value):
            pass

        def observe(self, _script):
            return ["desktop-ci-fixture"]

        def wait(self, _script):
            pass

        def click(self, xpath):
            if "scope-switcher" in xpath:
                assert self.buttons[-1] == "记忆"
                raise ReachedScopePicker

    monkeypatch.setattr(workflow, "InstalledPage", Page)
    with pytest.raises(ReachedScopePicker):
        workflow.exercise_memory(None, "/session/test", Server(), "scope-test", "desktop-ci-fixture")


def test_installed_page_dismisses_the_scope_menu_with_escape(monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = sys.modules[UI_MODULE.exercise_memory.__module__]
    page = workflow.InstalledPage(None, "/session/test")
    calls: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(page, "request", lambda path, payload: calls.append((path, payload)))

    page.press_escape()

    assert calls == [
        (
            "/actions",
            {
                "actions": [
                    {
                        "type": "key",
                        "id": "installed-ui-keyboard",
                        "actions": [
                            {"type": "keyDown", "value": "\ue00c"},
                            {"type": "keyUp", "value": "\ue00c"},
                        ],
                    }
                ]
            },
        )
    ]


def test_installed_page_pastes_through_webdriver_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = sys.modules[UI_MODULE.exercise_memory.__module__]
    page = workflow.InstalledPage(None, "/session/test")
    calls: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(page, "element", lambda _xpath: "input-1")
    monkeypatch.setattr(page, "request", lambda path, payload: calls.append((path, payload)))

    page.paste("//input[@placeholder='搜索记忆']")

    assert calls == [
        ("/element/input-1/click", {}),
        ("/element/input-1/value", {"text": "\ue009a\ue003"}),
        ("/element/input-1/value", {"text": "\ue009v\ue000"}),
    ]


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


@pytest.mark.parametrize("failed_call", [1, 2])
def test_linux_ui_harness_retries_transient_webdriver_errors(monkeypatch: pytest.MonkeyPatch, failed_call: int) -> None:
    monkeypatch.setattr(UI_MODULE.time, "sleep", lambda _seconds: None)

    class Client:
        calls = 0

        def post(self, _path: str, **_kwargs):
            self.calls += 1
            request = httpx.Request("POST", "http://127.0.0.1/session/test/execute/sync")
            if self.calls == failed_call:
                return httpx.Response(503, request=request)
            if failed_call == 2 and self.calls == 1:
                value: object = {
                    "url": "tauri://localhost",
                    "title": "PowerContext Desktop",
                    "body": "Overview",
                    "main": True,
                    "profile": False,
                }
            else:
                value = {
                    "url": "tauri://localhost",
                    "title": "PowerContext Desktop",
                    "body": "Desktop persisted profile",
                    "main": True,
                    "profile": True,
                }
            return httpx.Response(200, request=request, json={"value": value})

    client = Client()
    assert UI_MODULE.wait_packaged_page(client, "/session/test", "Desktop persisted profile") == {
        "url": "tauri://localhost",
        "title": "PowerContext Desktop",
    }
    assert client.calls == (2 if failed_call == 1 else 3)


@pytest.mark.parametrize("value", [None, 42, [], "not base64!"])
def test_linux_ui_screenshot_rejects_non_string_or_invalid_data(tmp_path: Path, value: object) -> None:
    class Client:
        def get(self, _path: str, **_kwargs):
            return httpx.Response(
                200,
                request=httpx.Request("GET", "http://127.0.0.1/session/test/screenshot"),
                json={"value": value},
            )

    image = tmp_path / "screenshot.png"
    assert UI_MODULE.screenshot(Client(), "/session/test", image) is False
    assert not image.exists()


def test_linux_installed_harness_failure_writes_failure_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = tmp_path / "failed.json"

    def fail(*_args, **_kwargs):
        raise MODULE.HarnessFailure("fixture_contract_failed")

    monkeypatch.setattr(MODULE, "qualify", fail)
    monkeypatch.setattr(
        MODULE.sys,
        "argv",
        [
            "linux_installed_acceptance.py",
            "--package",
            "candidate.deb",
            "--session-type",
            "wayland",
            "--output",
            str(report),
        ],
    )
    with pytest.raises(SystemExit) as error:
        MODULE.main()
    assert error.value.code == 1
    assert json.loads(report.read_text(encoding="utf-8")) == {
        "format_version": 1,
        "status": "installed_package_failed",
        "error": "Desktop isolated fixture failed (fixture_contract_failed): ",
    }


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


@pytest.mark.parametrize("fixture_workflow", [False, True])
def test_linux_ui_reports_only_the_installed_workflows_it_exercises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixture_workflow: bool
) -> None:
    package = tmp_path / "desktop.deb"
    package.write_bytes(b"package")
    executable = tmp_path / "powercontext-desktop"
    executable.write_bytes(b"executable")
    monkeypatch.setattr(UI_MODULE, "EXECUTABLE", executable)
    monkeypatch.setattr(UI_MODULE, "session_evidence", lambda _session: {"session_type": "x11"})
    monkeypatch.setattr(UI_MODULE, "verify_package", lambda *_args, **_kwargs: {"package": {"version": "0.1.0"}})
    monkeypatch.setattr(UI_MODULE, "seed_profile", lambda root: root / "profiles.json")
    monkeypatch.setattr(UI_MODULE, "read_seeded_profile", lambda _path: {})
    monkeypatch.setattr(UI_MODULE, "exact_memory_text", lambda *_args: "desktop UI upgrade record")
    monkeypatch.setattr(UI_MODULE, "optional_version", lambda *_args: "")
    state = {"installed": False}
    monkeypatch.setattr(UI_MODULE, "package_status", lambda: "install ok installed" if state["installed"] else "")
    monkeypatch.setattr(UI_MODULE, "install", lambda _package: state.update(installed=True))
    monkeypatch.setattr(UI_MODULE, "remove_after_install_attempt", lambda _initial: state.update(installed=False))
    monkeypatch.setattr(
        UI_MODULE,
        "command",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, stdout="/usr/bin/powercontext-desktop\n"),
    )

    class Server:
        def post(self, _path: str, **_kwargs):
            return httpx.Response(
                200,
                request=httpx.Request("POST", "http://127.0.0.1/v1/memory/remember"),
                json={"records": [{"artifact": {"family": "atomic-memory", "artifact_id": "test", "revision": 1}}]},
            )

    @contextmanager
    def fixture():
        yield Server(), "scope-test", "wheel-digest"

    monkeypatch.setattr(UI_MODULE, "isolated_server", fixture)
    calls: list[tuple[object, object]] = []

    def startup_only(_exe, _environment, _artifacts, report, *, server=None, scope=None, compatibility_profile_id=None):
        calls.append((server, scope))
        assert compatibility_profile_id == ("desktop-ci-fixture" if fixture_workflow else None)
        report["page"] = {"url": "tauri://localhost", "title": "PowerContext Desktop"}
        if fixture_workflow:
            report["workflow"] = {"clipboardContentPasteBack": True}

    monkeypatch.setattr(UI_MODULE, "run_ui", startup_only)
    report = UI_MODULE.qualify(package, "x11", exercise_fixture_workflow=fixture_workflow)
    if fixture_workflow:
        assert len(calls) == 1
        assert isinstance(calls[0][0], Server)
        assert calls[0][1] == "scope-test"
    else:
        assert calls == [(None, None)]
    assert report["status"] == "installed_ui_partial_passed"
    assert report["result"] == "partial"
    assert report["installation"]["upgrade_tested"] is False
    assert "upgrade" in report["qualification"]["not_covered"]
    assert report["qualification"]["workflow_source"] == ("ci_fixture" if fixture_workflow else "none")
    section = "covered" if fixture_workflow else "not_covered"
    assert "save_search_exact_read" in report["qualification"][section]
    assert "clipboard_paste_back" in report["qualification"][section]


def test_linux_ui_product_server_requires_current_qualified_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel = tmp_path / "server.whl"
    wheel.write_bytes(b"server wheel")
    contract = tmp_path / "openapi/powercontext.yaml"
    contract.parent.mkdir()
    contract.write_bytes(b"current contract")
    compatibility = tmp_path / "compatibility.json"
    profile = {
        "id": "qualified-server",
        "serverCommit": "source-commit",
        "artifactSha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
        "contractSha256": hashlib.sha256(contract.read_bytes()).hexdigest(),
        "operations": [
            "list_scopes",
            "get_default_scope",
            "remember_memory",
            "search_memory",
            "get_artifact_revision",
        ],
    }
    compatibility.write_text(json.dumps([profile]), encoding="utf-8")
    monkeypatch.setattr(UI_MODULE, "ROOT", tmp_path)
    monkeypatch.setattr(UI_MODULE, "PRODUCT_COMPATIBILITY", compatibility)

    assert UI_MODULE.product_profile_for_wheel(wheel)["id"] == "qualified-server"
    profile["contractSha256"] = "0" * 64
    compatibility.write_text(json.dumps([profile]), encoding="utf-8")
    with pytest.raises(ValueError, match="current anonymous Desktop client contract"):
        UI_MODULE.product_profile_for_wheel(wheel)
