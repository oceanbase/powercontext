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

"""Check that the installed application renders its first-run page on Windows CI."""

from __future__ import annotations

import base64
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx


def free_port() -> int:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return reservation.getsockname()[1]


@contextmanager
def owned_process(command: list[str], environment: dict[str, str]) -> Iterator[subprocess.Popen[bytes]]:
    process = subprocess.Popen(  # noqa: S603 - exact installed app or verified driver, only on CI
        command,
        stdout=sys.stdout,
        stderr=sys.stderr,
        env=environment,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)


def wait_endpoint(client: httpx.Client, path: str, process: subprocess.Popen[bytes], stage: str) -> None:
    for _ in range(150):
        if process.poll() is not None:
            message = f"{stage}_process_exited ({process.returncode})"
            raise RuntimeError(message)
        try:
            if client.get(path, timeout=1).is_success:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise RuntimeError(stage + "_readiness_timeout")


def wait_packaged_page(client: httpx.Client, prefix: str) -> None:
    for _ in range(100):
        response = client.post(
            prefix + "/execute/sync",
            json={
                "script": """
                    const heading = document.querySelector("main #first-run-title");
                    return {
                        url: location.href,
                        ready: document.title === "PowerContext Desktop"
                            && Boolean(heading?.getClientRects().length && heading.textContent.trim())
                    };
                """,
                "args": [],
            },
        )
        response.raise_for_status()
        page = response.json()["value"]
        if page["ready"]:
            url = urlsplit(page["url"])
            if (url.scheme, url.netloc) != ("http", "tauri.localhost"):
                raise RuntimeError("installed_resources_not_packaged")
            return
        time.sleep(0.2)
    raise RuntimeError("installed_first_run_page_not_rendered")


def capture_failure_screenshot(client: httpx.Client, prefix: str) -> None:
    try:
        response = client.get(prefix + "/screenshot", timeout=10)
        response.raise_for_status()
        artifacts = Path(__file__).resolve().parents[1] / ".artifacts"
        artifacts.mkdir(exist_ok=True)
        (artifacts / "installed-ui-failure.png").write_bytes(base64.b64decode(response.json()["value"]))
    except (httpx.HTTPError, KeyError, OSError, TypeError, ValueError):
        print("Could not capture the failed WebView2 window.", file=sys.stderr)


@contextmanager
def debug_policy(arguments: str) -> Iterator[None]:
    if os.name != "nt" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("disposable_windows_github_runner_required")
    import winreg

    path = r"SOFTWARE\Policies\Microsoft\Edge\WebView2\AdditionalBrowserArguments"
    name = "powercontext-desktop.exe"
    with winreg.CreateKeyEx(
        winreg.HKEY_LOCAL_MACHINE, path, access=winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
    ) as key:
        try:
            previous = winreg.QueryValueEx(key, name)
        except FileNotFoundError:
            previous = None
        # Elevated WebView2 hosts ignore user environment overrides. Limit this temporary
        # machine override to the exact CI app; never alter the wildcard/default policy.
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, arguments)
        try:
            yield
        finally:
            if previous is None:
                winreg.DeleteValue(key, name)
            else:
                winreg.SetValueEx(key, name, 0, previous[1], previous[0])


def run_ui(executable: Path, driver: Path) -> None:
    debug_address = f"127.0.0.1:{free_port()}"
    driver_port = free_port()
    environment = dict(os.environ, TAURI_WEBVIEW_AUTOMATION="true")
    debug_arguments = f"--remote-debugging-port={debug_address.rsplit(':', 1)[1]} --remote-debugging-address=127.0.0.1"
    environment.pop("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", None)
    with (
        debug_policy(debug_arguments),
        owned_process([str(executable)], environment) as app,
        httpx.Client(base_url=f"http://{debug_address}", trust_env=False) as debug,
    ):
        wait_endpoint(debug, "/json/version", app, "installed_webview")
        with (
            owned_process([str(driver), f"--port={driver_port}", "--host=127.0.0.1"], environment) as process,
            httpx.Client(base_url=f"http://127.0.0.1:{driver_port}", trust_env=False, timeout=60) as client,
        ):
            wait_endpoint(client, "/status", process, "webdriver")
            created = client.post(
                "/session",
                json={
                    "capabilities": {
                        "alwaysMatch": {
                            "browserName": "webview2",
                            "ms:edgeChromium": True,
                            "ms:edgeOptions": {"debuggerAddress": debug_address},
                        }
                    }
                },
                timeout=120,
            )
            created.raise_for_status()
            session_id = created.json()["value"]["sessionId"]
            prefix = f"/session/{session_id}"
            try:
                wait_packaged_page(client, prefix)
            except Exception:
                capture_failure_screenshot(client, prefix)
                raise
            if app.poll() is None:
                client.delete(prefix).raise_for_status()


def main() -> None:
    if os.name != "nt" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("disposable_windows_github_runner_required")
    executable = Path(sys.argv[1]).resolve(strict=True)
    driver = Path(os.environ["DESKTOP_EDGE_DRIVER"]).resolve(strict=True)
    run_ui(executable, driver)


if __name__ == "__main__":
    main()
