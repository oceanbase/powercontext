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
import tomllib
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


def verify_license_files(image: str, root: Path) -> None:
    root = root.resolve()
    with (root / "pyproject.toml").open("rb") as project:
        patterns = tomllib.load(project)["project"]["license-files"]
    expected = {
        path.relative_to(root).as_posix() for pattern in patterns for path in root.glob(pattern) if path.is_file()
    }
    result = docker(
        "run",
        "--rm",
        "--entrypoint",
        "python",
        image,
        "-c",
        """
import json
from importlib.metadata import distribution

project = distribution("powercontext")
files = [
    path.as_posix().split("/licenses/", 1)[1]
    for path in project.files or ()
    if ".dist-info/licenses/" in path.as_posix() and project.locate_file(path).is_file()
]
print(json.dumps({"files": files, "metadata": project.metadata.get_all("License-File") or []}))
""",
    )
    installed = json.loads(result.stdout)
    require(
        set(installed["files"]) == expected, f"Installed license files differ from project declaration: {installed}"
    )
    require(
        set(installed["metadata"]) == expected, f"License-File metadata differs from project declaration: {installed}"
    )
    print("Installed PowerContext license files and metadata match pyproject.toml", flush=True)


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


def wait_until_ready(container: str, base_url: str) -> None:
    # Repeated Linux measurements found fresh-volume seekdb startup taking up to 151 seconds.
    started = time.monotonic()
    deadline = started + 180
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
            print(f"{container}: ready after {time.monotonic() - started:.3f} seconds", flush=True)
            return
        time.sleep(1)
    raise RuntimeError(f"Server was not ready within 180 seconds: {last_error}")  # noqa: TRY003


def save_diagnostics(container: str, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    for command, filename in (("logs", "server.log"), ("inspect", "container.json")):
        result = docker(command, container, check=False)
        (output / filename).write_text(result.stdout + result.stderr)
    # Read only the synthetic volume's known native log directory while the container
    # is running. An exited container records a collection error rather than spawning a reader.
    try:
        result = docker("exec", container, "python", "-c", _NATIVE_LOG_READER)
        manifest = json.loads(result.stdout)
        archive = base64.b64decode(manifest.pop("archive"), validate=True)
        (output / "seekdb-native-logs.zip").write_bytes(archive)
        (output / "seekdb-native-logs.json").write_text(json.dumps(manifest, indent=2) + "\n")
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as error:
        # Preserve the original acceptance failure if diagnostic collection fails.
        (output / "seekdb-native-logs-error.txt").write_text(str(error) + "\n")


def start(image: str, container: str, volume: str, backend: str, environment: dict[str, str]) -> str:
    docker(
        "run",
        "--detach",
        "--name",
        container,
        "--publish",
        "127.0.0.1::8000",
        "--volume",
        f"{volume}:/data",
        *(argument for key, value in environment.items() for argument in ("--env", f"{key}={value}")),
        image,
    )
    endpoint = docker("port", container, "8000/tcp").stdout.strip()
    require(endpoint.startswith("127.0.0.1:"), f"Unexpected published endpoint: {endpoint}")
    base_url = f"http://{endpoint}"
    wait_until_ready(container, base_url)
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
    if database_json := environment.get("POWERCONTEXT_SERVER_DATABASE"):
        for key, value in json.loads(database_json).items():
            require(configuration["database"][key] == value, f"Database JSON override was not preserved for {key}")
    if backend == "seekdb":
        require(configuration["database"]["path"] == "/data/seekdb", "Default seekdb data must be on the /data volume")
    return base_url


def exercise(image: str, backend: str, environment: dict[str, str], output: Path) -> None:
    identity = f"powercontext-smoke-{output.name}-{uuid4().hex}"
    container = identity
    volume = f"{identity}-data"
    phase = "first-start"
    docker("volume", "create", volume)
    try:
        base_url = start(image, container, volume, backend, environment)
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
        save_diagnostics(container, output / phase)
        docker("stop", container)
        docker("rm", container)

        phase = "replacement"
        base_url = start(image, container, volume, backend, environment)
        restored_scope = request(base_url, scope_path)
        require(restored_scope["summary"] == identity, "Scope did not survive container replacement")
        restored = request(base_url, artifact_path)
        require(restored == before, "Artifact identity, revision or content changed after container replacement")
        print(f"{output.name}: non-root startup, readiness, HTTP write/read and volume persistence passed", flush=True)
    finally:
        try:
            save_diagnostics(container, output / phase)
        finally:
            docker("rm", "--force", container, check=False)
            docker("volume", "rm", volume, check=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--output", type=Path, default=Path("docker-smoke"))
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1])
    arguments = parser.parse_args()
    verify_license_files(arguments.image, arguments.source_root)
    cases = (
        ("seekdb", "seekdb", {}),
        ("sqlite", "sqlite", {"POWERCONTEXT_SERVER_DATABASE_KIND": "sqlite"}),
        (
            "sqlite-json",
            "sqlite",
            {
                "POWERCONTEXT_SERVER_DATABASE": json.dumps({
                    "kind": "sqlite",
                    "url": "sqlite+aiosqlite:////data/sqlite-json.db",
                }),
            },
        ),
    )
    for name, backend, environment in cases:
        exercise(arguments.image, backend, environment, arguments.output / name)


if __name__ == "__main__":
    main()
