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


@pytest.mark.parametrize("scenario", ["ready", "previous-profile", "page-unavailable", "navigation-unavailable"])
def test_linux_ui_waits_for_the_persisted_profile_on_the_packaged_page(scenario: str) -> None:
    profile = "Desktop persisted profile"
    pending = scenario != "ready"

    def webdriver(request: httpx.Request) -> httpx.Response:
        nonlocal pending
        assert request.url.path == "/session/test/execute/sync"
        args = json.loads(request.content)["args"]
        if not args:
            # Older builds can expose the profile without a Services navigation button.
            assert pending and scenario in {"previous-profile", "navigation-unavailable"}
            pending = False
            return httpx.Response(503 if scenario == "navigation-unavailable" else 200, json={"value": False})
        assert args == [profile]
        if pending and scenario == "page-unavailable":
            pending = False
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "value": {
                    "url": "tauri://localhost/",
                    "title": "PowerContext Desktop",
                    "body": "Overview" if pending else profile,
                    "main": True,
                    "profile": not pending,
                }
            },
        )

    with httpx.Client(transport=httpx.MockTransport(webdriver), base_url="http://127.0.0.1") as client:
        page = UI_MODULE.wait_packaged_page(client, "/session/test", profile)
    assert not pending
    assert page == {"url": "tauri://localhost/", "title": "PowerContext Desktop"}


def test_linux_ui_rejects_a_non_packaged_page() -> None:
    def webdriver(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "value": {
                    "url": "https://example.org/",
                    "title": "PowerContext Desktop",
                    "body": "Desktop persisted profile",
                    "main": True,
                    "profile": True,
                }
            },
        )

    with (
        httpx.Client(transport=httpx.MockTransport(webdriver), base_url="http://127.0.0.1") as client,
        pytest.raises(UI_MODULE.HarnessFailure, match="installed_resources_not_packaged"),
    ):
        UI_MODULE.wait_packaged_page(client, "/session/test", "Desktop persisted profile")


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

        def wait(self, _script):
            pass

        def click(self, xpath):
            if "scope-switcher" in xpath:
                assert self.buttons[-1] == "记忆"
                raise ReachedScopePicker

    monkeypatch.setattr(workflow, "InstalledPage", Page)
    with pytest.raises(ReachedScopePicker):
        workflow.exercise_memory(None, "/session/test", Server(), "scope-test")


def test_installed_page_dismisses_the_scope_menu_and_pastes_through_webdriver() -> None:
    workflow = sys.modules[UI_MODULE.exercise_memory.__module__]
    keys = []
    focused = False

    def webdriver(request: httpx.Request) -> httpx.Response:
        nonlocal focused
        path = request.url.path.removeprefix("/session/test")
        if path == "/element":
            return httpx.Response(200, json={"value": {workflow.ELEMENT: "input-1"}})
        if path == "/element/input-1/enabled":
            return httpx.Response(200, json={"value": True})
        if path == "/actions":
            (keyboard,) = json.loads(request.content)["actions"]
            assert keyboard["type"] == "key"
            keys.extend((action["type"], action["value"]) for action in keyboard["actions"])
        elif path == "/element/input-1/click":
            focused = True
        elif path == "/element/input-1/value":
            assert focused
            keys.append(("text", json.loads(request.content)["text"]))
        else:
            pytest.fail(f"Unexpected WebDriver endpoint {path}")
        return httpx.Response(200, json={"value": None})

    with httpx.Client(transport=httpx.MockTransport(webdriver), base_url="http://127.0.0.1") as client:
        page = workflow.InstalledPage(client, "/session/test")
        page.press_escape()
        assert keys == [("keyDown", "\ue00c"), ("keyUp", "\ue00c")]
        keys.clear()
        page.paste("//input[@placeholder='搜索记忆']")
        assert keys == [("text", "\ue009a\ue003"), ("text", "\ue009v\ue000")]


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

    def memory(request: httpx.Request) -> httpx.Response:
        reference = {"family": "atomic-memory", "artifact_id": "test", "revision": 1}
        if request.method == "POST":
            assert request.url.path == "/v1/memory/remember"
            return httpx.Response(200, json={"records": [{"artifact": reference}]})
        assert request.url.path == "/v1/scopes/scope-test/artifacts/atomic-memory/test/revisions/1"
        return httpx.Response(
            200,
            json={
                **reference,
                "scope_id": "scope-test",
                "content": {"schema": "powercontext.atomic-memory.v1", "text": "desktop UI upgrade record"},
            },
        )

    @contextmanager
    def fixture():
        with httpx.Client(transport=httpx.MockTransport(memory), base_url="http://127.0.0.1") as server:
            yield server, "scope-test", "wheel-digest"

    monkeypatch.setattr(UI_MODULE, "isolated_server", fixture)

    def startup_only(_exe, _environment, _artifacts, report, *, server=None, scope=None):
        report["page"] = {"url": "tauri://localhost", "title": "PowerContext Desktop"}
        if server is not None:
            assert scope == "scope-test"
            report["workflow"] = {"clipboardContentPasteBack": True}
        else:
            assert scope is None

    monkeypatch.setattr(UI_MODULE, "run_ui", startup_only)
    report = UI_MODULE.qualify(package, "x11", exercise_fixture_workflow=fixture_workflow)
    assert ("workflow" in report) is fixture_workflow
    assert not state["installed"]
    assert report["status"] == "installed_ui_partial_passed"
    assert report["result"] == "partial"
    assert report["installation"]["upgrade_tested"] is False
    assert "upgrade" in report["qualification"]["not_covered"]
    assert report["qualification"]["workflow_source"] == ("ci_fixture" if fixture_workflow else "none")
    section = "covered" if fixture_workflow else "not_covered"
    assert "save_search_exact_read" in report["qualification"][section]
    assert "clipboard_paste_back" in report["qualification"][section]


def test_linux_ui_product_server_requires_current_desktop_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel = tmp_path / "server.whl"
    wheel.write_bytes(b"server wheel")
    contract = tmp_path / "openapi/powercontext.yaml"
    contract.parent.mkdir()
    contract.write_bytes(b"current contract")
    operations = tmp_path / "desktop/src-tauri/src/transport/operations.json"
    operations.parent.mkdir(parents=True)
    operations.write_text(
        json.dumps({"contractSha256": hashlib.sha256(contract.read_bytes()).hexdigest()}),
        encoding="utf-8",
    )
    monkeypatch.setattr(UI_MODULE, "ROOT", tmp_path)

    info = UI_MODULE.product_wheel_info(wheel)
    assert info["wheel"] == "server.whl"
    assert info["artifactSha256"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    operations.write_text(json.dumps({"contractSha256": "0" * 64}), encoding="utf-8")
    with pytest.raises(ValueError, match="Desktop generated HTTP contract"):
        UI_MODULE.product_wheel_info(wheel)
