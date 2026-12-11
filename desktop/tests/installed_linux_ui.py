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

"""Qualify the installed Debian package in a real GNOME WebKit session."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "desktop/tests"))
sys.path.insert(0, str(ROOT / "scripts"))

from desktop_linux_package import verify as verify_package  # noqa: E402
from installed_fixture import exact_memory_text, isolated_server, saved_reference  # noqa: E402
from installed_linux_workflow import exercise_memory  # noqa: E402
from linux_installed_acceptance import (  # noqa: E402
    EXECUTABLE,
    PERSISTED_PROFILE_NAME,
    SUPPORTED_SESSIONS,
    command,
    install,
    package_is_absent,
    package_status,
    read_seeded_profile,
    remove_after_install_attempt,
    require,
    seed_profile,
    session_evidence,
    terminate_process_group,
)
from real_server import HarnessFailure  # noqa: E402

PACKAGE_NAME = "power-context-desktop"
PACKAGED_ORIGIN = ("tauri", "localhost")
PRODUCT_COMPATIBILITY = ROOT / "desktop/src-tauri/src/connections/compatibility.json"


def product_profile_for_wheel(wheel: Path) -> dict[str, str]:
    require(wheel.is_file() and not wheel.is_symlink(), "qualified Server wheel must be a regular file")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    profiles = json.loads(PRODUCT_COMPATIBILITY.read_text(encoding="utf-8"))
    matches = [profile for profile in profiles if profile["artifactSha256"] == digest]
    require(len(matches) == 1, "Server wheel is not uniquely qualified by the product compatibility records")
    profile = matches[0]
    current_contract = hashlib.sha256((ROOT / "openapi/powercontext.yaml").read_bytes()).hexdigest()
    require(
        profile["contractSha256"] == current_contract,
        "qualified Server profile does not support the current anonymous Desktop client contract",
    )
    required = {"list_scopes", "get_default_scope", "remember_memory", "search_memory", "get_artifact_revision"}
    require(required <= set(profile["operations"]), "qualified Server profile lacks the memory workflow operations")
    return {"id": profile["id"], "serverCommit": profile["serverCommit"], "artifactSha256": digest}


def free_port() -> int:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return int(reservation.getsockname()[1])


def tauri_capabilities(executable: Path) -> dict[str, object]:
    return {
        "capabilities": {
            "alwaysMatch": {
                "browserName": "wry",
                "tauri:options": {"application": str(executable)},
            }
        }
    }


def optional_version(command_name: str, *arguments: str) -> str:
    if shutil.which(command_name) is None:
        return ""
    result = command([command_name, *arguments], check=False)
    return (result.stdout or result.stderr).strip()


def executable_in_path(name: str, environment: dict[str, str]) -> Path:
    variable = {"tauri-driver": "TAURI_DRIVER", "WebKitWebDriver": "WEBKIT_WEBDRIVER"}[name]
    configured = environment.get(variable)
    candidate = Path(configured).expanduser() if configured else None
    if candidate is None:
        found = shutil.which(name, path=environment.get("PATH"))
        candidate = Path(found) if found else None
    if candidate is None or not candidate.is_file() or not os.access(candidate, os.X_OK):
        raise HarnessFailure(f"missing_linux_webdriver_tool:{name}")
    return candidate.resolve()


def wait_endpoint(client: httpx.Client, process: subprocess.Popen[bytes], stage: str) -> None:
    for _ in range(150):
        if process.poll() is not None:
            raise HarnessFailure(f"{stage}_process_exited", str(process.returncode))
        try:
            if client.get("/status", timeout=1).is_success:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise HarnessFailure(f"{stage}_readiness_timeout")


def wait_packaged_page(client: httpx.Client, prefix: str, profile_name: str) -> dict[str, str]:
    opened_connections = False
    for _ in range(150):
        try:
            response = client.post(
                prefix + "/execute/sync",
                json={
                    "script": """
                        return {
                          url: location.href,
                          title: document.title,
                          body: document.body ? document.body.innerText : '',
                          main: Boolean(document.querySelector('#main')),
                          profile: Boolean(document.body && (
                            document.body.innerText.includes(arguments[0]) ||
                            [...document.querySelectorAll('select option')]
                              .some((item) => (item.textContent || '').includes(arguments[0]))
                          ))
                        };
                    """,
                    "args": [profile_name],
                },
            )
            response.raise_for_status()
            page = response.json()["value"]
            if page["main"] and page["title"] == "PowerContext Desktop" and page["body"].strip():
                origin = urlsplit(page["url"])
                if (origin.scheme, origin.netloc) != PACKAGED_ORIGIN:
                    raise HarnessFailure(f"installed_resources_not_packaged:{page['url']}")
                if page["profile"]:
                    return {key: str(value) for key, value in page.items() if key in {"url", "title"}}
                if not opened_connections:
                    navigation = client.post(
                        prefix + "/execute/sync",
                        json={
                            "script": """
                                const button = [...document.querySelectorAll('nav button')]
                                  .find((item) => /服务|Services/.test(item.textContent || ''));
                                if (button) button.click();
                                return Boolean(button);
                            """,
                            "args": [],
                        },
                    )
                    navigation.raise_for_status()
                    opened_connections = bool(navigation.json()["value"])
        except httpx.HTTPError:
            # WebDriver may reject a request while the WebView is still attaching.
            pass
        time.sleep(0.2)
    raise HarnessFailure("installed_desktop_not_rendered")


def screenshot(client: httpx.Client, prefix: str, destination: Path) -> bool:
    try:
        response = client.get(prefix + "/screenshot", timeout=10)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("value"), str):
            return False
        destination.write_bytes(base64.b64decode(payload["value"], validate=True))
    except (httpx.HTTPError, OSError, ValueError, binascii.Error):
        return False
    return True


def start_driver(
    driver: Path,
    native_driver: Path,
    environment: dict[str, str],
    log_path: Path,
    port: int,
    native_port: int,
) -> subprocess.Popen[bytes]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = log_path.open("wb")
    try:
        process = subprocess.Popen(  # noqa: S603 - paths were resolved and validated above
            [
                str(driver),
                f"--port={port}",
                f"--native-port={native_port}",
                "--native-driver",
                str(native_driver),
            ],
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except BaseException:
        log.close()
        raise
    log.close()
    return process


def run_ui(
    executable: Path,
    environment: dict[str, str],
    artifacts: Path,
    report: dict[str, object],
    *,
    server: httpx.Client | None = None,
    scope: str | None = None,
    compatibility_profile_id: str | None = None,
) -> None:
    driver = executable_in_path("tauri-driver", environment)
    native_driver = executable_in_path("WebKitWebDriver", environment)
    driver_port = free_port()
    native_port = free_port()
    report["tauriDriverSha256"] = hashlib.sha256(driver.read_bytes()).hexdigest()
    report["webkitWebDriverSha256"] = hashlib.sha256(native_driver.read_bytes()).hexdigest()
    report["tauriDriver"] = str(driver)
    report["webkitWebDriver"] = str(native_driver)
    artifacts.mkdir(parents=True, exist_ok=True)
    log_path = artifacts / "linux-installed-ui-driver.log"
    screenshot_path = artifacts / "linux-installed-ui.png"
    report["artifacts"] = {
        "directory": str(artifacts),
        "driverLog": str(log_path),
        "screenshot": str(screenshot_path),
    }
    process = start_driver(
        driver,
        native_driver,
        dict(environment, TAURI_WEBVIEW_AUTOMATION="true"),
        log_path,
        driver_port,
        native_port,
    )
    session_prefix: str | None = None
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{driver_port}", trust_env=False, timeout=60) as client:
            try:
                wait_endpoint(client, process, "tauri_driver")
                report["stage"] = "session_attach"
                created = client.post("/session", json=tauri_capabilities(executable), timeout=120)
                created.raise_for_status()
                value = created.json()["value"]
                session_id = value.get("sessionId") or created.json().get("sessionId")
                if not session_id:
                    raise HarnessFailure("tauri_driver_session_id_missing")  # noqa: TRY301
                session_prefix = f"/session/{session_id}"
                report["browserVersion"] = value.get("capabilities", {}).get("browserVersion")
                report["stage"] = "packaged_page"
                report["page"] = wait_packaged_page(client, session_prefix, PERSISTED_PROFILE_NAME)
                if server is not None and scope is not None and compatibility_profile_id is not None:
                    report["stage"] = "memory_workflow"
                    report["workflow"] = exercise_memory(
                        client, session_prefix, server, scope, compatibility_profile_id
                    )
                report["screenshotCaptured"] = screenshot(client, session_prefix, screenshot_path)
                report["stage"] = "startup_or_memory_complete"
            except (httpx.HTTPError, HarnessFailure) as error:
                report["status"] = "installed_ui_qualification_failed"
                report["error"] = str(error)
                report["screenshotCaptured"] = (
                    screenshot(client, session_prefix, screenshot_path) if session_prefix is not None else False
                )
                raise
    finally:
        if session_prefix is not None:
            with (
                suppress(httpx.HTTPError),
                httpx.Client(base_url=f"http://127.0.0.1:{driver_port}", trust_env=False, timeout=20) as client,
            ):
                client.delete(session_prefix)
        terminate_process_group(process)
    report["result"] = "passed"


def qualify(
    package: Path,
    session_type: str,
    previous_package: Path | None = None,
    expected_version: str | None = None,
    artifacts: Path | None = None,
    report: dict[str, Any] | None = None,
    exercise_fixture_workflow: bool = False,
    product_server_wheel: Path | None = None,
) -> dict[str, Any]:
    session = session_evidence(session_type)
    require(
        not (exercise_fixture_workflow and product_server_wheel is not None),
        "choose either fixture or normal-product Server qualification",
    )
    product_profile = product_profile_for_wheel(product_server_wheel) if product_server_wheel is not None else None
    workflow_profile_id = (
        product_profile["id"] if product_profile else "desktop-ci-fixture" if exercise_fixture_workflow else None
    )
    initial_status = package_status()
    require(package_is_absent(initial_status), "refusing to replace a pre-existing Desktop package")
    package_evidence = verify_package(package, expected_version=expected_version)
    previous_evidence = verify_package(previous_package) if previous_package is not None else None
    if previous_evidence is not None:
        previous_version = previous_evidence["package"]["version"]
        current_version = package_evidence["package"]["version"]
        require(
            command(["dpkg", "--compare-versions", previous_version, "lt", current_version], check=False).returncode
            == 0,
            "previous Desktop package version must precede the target version",
        )
    artifact_directory = artifacts or package.parent / f"{package.stem}.artifacts"
    environment = dict(os.environ)
    with tempfile.TemporaryDirectory(prefix="powercontext-linux-installed-ui-") as directory:
        root = Path(directory)
        data_home = root / "data"
        environment.update({
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_DATA_HOME": str(data_home),
            "XDG_STATE_HOME": str(root / "state"),
            "XDG_CACHE_HOME": str(root / "cache"),
        })
        profile_path = seed_profile(data_home)
        installed = False
        if report is None:
            report = {}
        report.update({
            "format_version": 1,
            "status": "installed_ui_qualification_failed",
            "session": session,
            "package": package_evidence,
            "serverQualification": product_profile,
            "previousPackageEvidence": previous_evidence,
            "packageSha256": hashlib.sha256(package.read_bytes()).hexdigest(),
            "executable": str(EXECUTABLE),
            "sourceCommit": os.environ.get("GITHUB_SHA", "local"),
            "platform": {
                "gnomeVersion": optional_version("gnome-shell", "--version"),
                "webkitGtkVersion": optional_version("dpkg-query", "-W", "-f=${Version}", "libwebkit2gtk-4.1-0"),
            },
        })
        server_fixture = (
            isolated_server(qualified_wheel=product_server_wheel, expected_sha256=product_profile["artifactSha256"])
            if product_profile is not None
            else isolated_server()
        )
        with server_fixture as (server, scope, wheel_digest):
            report["serverWheelSha256"] = wheel_digest
            seeded = server.post(
                "/v1/memory/remember",
                json={"scope_id": scope, "kind": "note", "text": "desktop UI upgrade record"},
            )
            seeded.raise_for_status()
            reference = saved_reference(seeded.json())
            try:
                if previous_package is not None:
                    installed = True
                    install(previous_package)
                    read_seeded_profile(profile_path)
                    previous_report: dict[str, object] = {
                        "format_version": 1,
                        "status": "previous_package_smoke_passed",
                    }
                    run_ui(EXECUTABLE, environment, artifact_directory / "previous", previous_report)
                    report["previousPackage"] = previous_report
                installed = True
                install(package)
                require(package_status() == "install ok installed", "target package was not installed")
                require(
                    EXECUTABLE.is_file() and not EXECUTABLE.is_symlink(),
                    "installed Desktop executable is missing",
                )
                report["desktopExecutableSha256"] = hashlib.sha256(EXECUTABLE.read_bytes()).hexdigest()
                files = command(["dpkg", "-L", PACKAGE_NAME]).stdout.splitlines()
                require(not any(path.startswith("/etc/systemd/") for path in files), "package installed a system unit")
                read_seeded_profile(profile_path)
                if exact_memory_text(server, scope, reference) != "desktop UI upgrade record":
                    raise HarnessFailure("installed_independent_server_record_unreadable_after_upgrade")
                run_ui(
                    EXECUTABLE,
                    environment,
                    artifact_directory / "current",
                    report,
                    server=server if workflow_profile_id else None,
                    scope=scope if workflow_profile_id else None,
                    compatibility_profile_id=workflow_profile_id,
                )
            finally:
                if installed:
                    remove_after_install_attempt(initial_status)
            require(package_is_absent(package_status()), "Desktop package remained installed after removal")
            read_seeded_profile(profile_path)
            if exact_memory_text(server, scope, reference) != "desktop UI upgrade record":
                raise HarnessFailure("installed_independent_server_record_unreadable_after_removal")
        # The refactored release UI does not yet expose the old observation,
        # personal-setup or exact-reference copy controls. Do not claim full
        # #2111 qualification until those workflows can run in the package.
        report["status"] = "installed_ui_partial_passed"
        report["result"] = "partial"
        covered = ["packaged_page"]
        not_covered = [
            "observation_views",
            "personal_setup_and_lifecycle",
            "native_credentials_and_diagnostics",
            "real_ime",
            "keyboard_focus",
            "screen_reader",
            "high_contrast",
            "small_window_and_scaling",
        ]
        if workflow_profile_id:
            covered.extend(["connection_and_exact_scope", "save_search_exact_read", "clipboard_paste_back"])
        else:
            not_covered.extend(["connection_and_exact_scope", "save_search_exact_read", "clipboard_paste_back"])
        if previous_package is None:
            not_covered.append("upgrade")
        report["qualification"] = {
            "covered": covered,
            "not_covered": not_covered,
            "workflow_source": "product" if product_profile else "ci_fixture" if exercise_fixture_workflow else "none",
        }
        report["installation"] = {
            "installed": True,
            "removed": True,
            "upgrade_tested": previous_package is not None,
            "profile_preserved": True,
            "independent_server_data_preserved": True,
            "persisted_profile_read": True,
            "independent_server_record_read": True,
            "system_unit_created": False,
        }
        return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--previous-package", type=Path)
    parser.add_argument("--session-type", choices=sorted(SUPPORTED_SESSIONS), required=True)
    parser.add_argument("--version")
    parser.add_argument(
        "--product-server-wheel",
        type=Path,
        help="Exact wheel from a bundled normal-product compatibility profile; exercise the installed product workflow",
    )
    parser.add_argument(
        "--exercise-fixture-workflow",
        action="store_true",
        help="Exercise the installed connection and memory UI; requires a package built with ci-fixtures",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    evidence: dict[str, Any] = {}
    try:
        evidence = qualify(
            args.package,
            args.session_type,
            args.previous_package,
            args.version,
            args.output.with_name(f"{args.output.stem}-artifacts"),
            report=evidence,
            exercise_fixture_workflow=args.exercise_fixture_workflow,
            product_server_wheel=args.product_server_wheel,
        )
    except (OSError, ValueError, subprocess.SubprocessError, HarnessFailure, httpx.HTTPError) as error:
        evidence.update({"format_version": 1, "status": "installed_ui_qualification_failed", "error": str(error)})
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        parser.exit(1, f"Linux installed UI acceptance failed: {error}\n")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
