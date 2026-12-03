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

"""Exercise the built Server image and its persistent volume through the public HTTP API."""

from __future__ import annotations

import argparse
import base64
import json
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from uuid import uuid4

_NATIVE_LOG_READER = """
import base64
import io
import json
import os
import shutil
import zipfile
from pathlib import Path

root = Path('/data/seekdb/log')
remaining = 16 * 1024 * 1024
files = []
buffer = io.BytesIO()
with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
    paths = sorted(root.glob('*.log*')) if not root.is_symlink() else []
    for path in paths:
        if not remaining:
            break
        if path.is_symlink() or not path.is_file():
            continue
        segments = []
        captured = 0
        try:
            source = path.open('rb')
        except FileNotFoundError:
            continue
        with source:
            size = source.seek(0, os.SEEK_END)
            length = min(size, 4 * 1024 * 1024, remaining)
            if length < size:
                head = length // 2
                ranges = [('head/' + path.name, 0, head),
                          ('tail/' + path.name, size - (length - head), length - head)]
            else:
                ranges = [(path.name, 0, length)]
            for entry, offset, count in ranges:
                if not count and size:
                    continue
                source.seek(offset)
                content = source.read(count)
                archive.writestr(entry, content)
                remaining -= len(content)
                captured += len(content)
                segments.append({'path': entry, 'offset_bytes': offset, 'captured_bytes': len(content)})
        files.append({'path': path.name, 'size_bytes': size, 'captured_bytes': captured,
                      'truncated': captured < size, 'segments': segments})
usage = shutil.disk_usage('/data')
print(json.dumps({'archive': base64.b64encode(buffer.getvalue()).decode('ascii'),
                  'files': files, 'budget_exhausted': remaining == 0,
                  'filesystem': {'total_bytes': usage.total, 'used_bytes': usage.used, 'free_bytes': usage.free}}))
"""


def docker(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(  # noqa: S603 - fixed Docker executable and argument list, no shell
        ["docker", *arguments],  # noqa: S607 - Docker is provided by the build environment
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if check and result.returncode:
        raise RuntimeError(f"docker {arguments[0]} failed: {result.stderr}")  # noqa: TRY003
    return result


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def request(
    base_url: str, path: str, *, body: dict[str, Any] | None = None, status: int = 200, timeout: float = 10
) -> dict[str, Any]:
    payload = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(  # noqa: S310 - loopback address published by the test container
        f"{base_url}{path}", data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - same loopback endpoint
        require(response.status == status, f"{path} returned HTTP {response.status}, expected {status}")
        return json.load(response)


def observe_failed_startup(container: str, base_url: str, started: float, output: Path) -> None:
    """Temporarily collect timing after failure; this observation never changes acceptance."""

    observation: dict[str, Any] = {"acceptance_deadline_seconds": 30, "outcome": "observation_expired"}
    try:
        while time.monotonic() - started < 180:
            state = json.loads(docker("inspect", "--format", "{{json .State}}", container).stdout)
            if not state["Running"]:
                observation.update(outcome="container_exited", state=state)
                break
            try:
                ready = request(base_url, "/health/ready", timeout=2)
            except (OSError, ValueError, AssertionError) as error:
                observation["last_error"] = str(error)
            else:
                observation["readiness"] = ready
                if ready.get("status") in {"ready", "degraded"}:
                    observation["outcome"] = "ready_after_deadline"
                    break
            time.sleep(1)
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as error:
        observation.update(outcome="observation_failed", error=str(error))
    finally:
        observation["elapsed_seconds"] = time.monotonic() - started
        output.mkdir(parents=True, exist_ok=True)
        (output / "startup-observation.json").write_text(json.dumps(observation, indent=2) + "\n")
        print(f"Failed-startup diagnostic observation: {observation}", flush=True)


def wait_until_ready(container: str, base_url: str, output: Path) -> None:
    # Retain the image workflow's existing 30-second startup budget.
    started = time.monotonic()
    deadline = started + 30
    last_error = "Server did not respond"
    while time.monotonic() < deadline:
        state = json.loads(docker("inspect", "--format", "{{json .State}}", container).stdout)
        require(state["Running"], f"Server exited before readiness: {state}")
        try:
            ready = request(base_url, "/health/ready", timeout=2)
            require(ready["status"] in {"ready", "degraded"}, f"Unexpected readiness response: {ready}")
        except (OSError, ValueError, AssertionError) as error:
            last_error = str(error)
        else:
            return
        time.sleep(1)
    print("Startup exceeded the 30-second acceptance deadline; observing until 180 seconds for diagnosis", flush=True)
    observe_failed_startup(container, base_url, started, output)
    raise RuntimeError(f"Server was not ready within 30 seconds: {last_error}")  # noqa: TRY003


def save_diagnostics(container: str, image: str, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    for command, filename in (("logs", "server.log"), ("inspect", "container.json")):
        result = docker(command, container, check=False)
        (output / filename).write_text(result.stdout + result.stderr)
    # A separate read-only reader also works after the Server exits or stops. Only the
    # synthetic acceptance volume's known native log directory is read, never database files.
    try:
        result = docker(
            "run",
            "--rm",
            "--read-only",
            "--network",
            "none",
            "--volumes-from",
            f"{container}:ro",
            "--entrypoint",
            "python",
            image,
            "-c",
            _NATIVE_LOG_READER,
        )
        manifest = json.loads(result.stdout)
        archive = base64.b64decode(manifest.pop("archive"), validate=True)
        (output / "seekdb-native-logs.zip").write_bytes(archive)
        (output / "seekdb-native-logs.json").write_text(json.dumps(manifest, indent=2) + "\n")
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as error:
        # Preserve the original acceptance failure if diagnostic collection fails.
        (output / "seekdb-native-logs-error.txt").write_text(str(error) + "\n")


def start(image: str, container: str, volume: str, backend: str, output: Path) -> str:
    environment = ["--env", "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite"] if backend == "sqlite" else []
    docker(
        "run",
        "--detach",
        "--name",
        container,
        "--publish",
        "127.0.0.1::8000",
        "--volume",
        f"{volume}:/data",
        *environment,
        image,
    )
    endpoint = docker("port", container, "8000/tcp").stdout.strip()
    require(endpoint.startswith("127.0.0.1:"), f"Unexpected published endpoint: {endpoint}")
    base_url = f"http://{endpoint}"
    wait_until_ready(container, base_url, output)
    # Inspect settings using the image's installed Python and unmodified container environment.
    configuration = json.loads(
        docker(
            "exec",
            container,
            "python",
            "-c",
            "import json, os; from powercontext.server.settings import ServerSettings; "
            "print(json.dumps({'uid': os.getuid(), 'database': ServerSettings().database.model_dump(mode='json')}))",
        ).stdout
    )
    require(configuration["uid"] != 0, "Server image must run as a non-root user")
    require(configuration["database"]["kind"] == backend, f"Unexpected database: {configuration['database']}")
    if backend == "seekdb":
        require(configuration["database"]["path"] == "/data/seekdb", "Default seekdb data must be on the /data volume")
    return base_url


def exercise(image: str, backend: str, output: Path) -> None:
    identity = f"powercontext-smoke-{backend}-{uuid4().hex}"
    container = identity
    volume = f"{identity}-data"
    phase = "first-start"
    docker("volume", "create", volume)
    try:
        base_url = start(image, container, volume, backend, output / phase)
        scope = request(
            base_url,
            "/v1/scopes",
            body={"title": "Container persistence", "summary": identity, "idempotency_key": identity},
            status=201,
        )
        scope_path = f"/v1/scopes/{scope['scope_id']}"
        text = f"Persist this exact memory across container replacement: {identity}."
        artifact = request(
            base_url,
            f"{scope_path}/artifacts",
            body={"family": "atomic-memory", "content": {"kind": "fact", "text": text}},
            status=201,
        )
        artifact_path = f"{scope_path}/artifacts/atomic-memory/{artifact['artifact_id']}"
        before = request(base_url, artifact_path)
        require(before["content"]["text"] == text, "Newly written memory did not read back")
        docker("stop", container)
        save_diagnostics(container, image, output / phase)
        docker("rm", container)

        phase = "replacement"
        base_url = start(image, container, volume, backend, output / phase)
        restored_scope = request(base_url, scope_path)
        require(restored_scope["summary"] == identity, "Scope did not survive container replacement")
        restored = request(base_url, artifact_path)
        require(restored == before, "Artifact identity, revision or content changed after container replacement")
        print(f"{backend}: non-root startup, readiness, HTTP write/read and volume persistence passed", flush=True)
    finally:
        try:
            save_diagnostics(container, image, output / phase)
        finally:
            docker("rm", "--force", container, check=False)
            docker("volume", "rm", volume, check=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--output", type=Path, default=Path("docker-smoke"))
    arguments = parser.parse_args()
    for backend in ("seekdb", "sqlite"):
        exercise(arguments.image, backend, arguments.output / backend)


if __name__ == "__main__":
    main()
