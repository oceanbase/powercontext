#!/usr/bin/env python3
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

"""Run a job-owned native systemd user manager through the runner's existing Docker daemon."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

INSTALL_SESSION = r"""
set -euo pipefail
sources=/etc/apt/sources.list.d/ubuntu.sources
cp "$sources" /run/native-manager-ubuntu.sources
python3 - <<'PYTHON'
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

cache = os.environ.get("PC_CI_PACKAGE_CACHE_ENDPOINT", "").rstrip("/")
repositories = {
    "archive": cache + "/ubuntu/" if cache else "https://mirrors.aliyun.com/ubuntu/",
    "security": cache + "/ubuntu-security/" if cache else "https://mirrors.aliyun.com/ubuntu/",
}
# APT does not honor CIDR entries in Docker-injected no_proxy values.
# Keep other repositories on their configured proxy and reach this host directly.
cache_host = urlsplit(repositories["archive"]).hostname
Path("/etc/apt/apt.conf.d/99powercontext-native-cache").write_text(
    f'Acquire::http::Proxy::{cache_host} "DIRECT";\n'
    f'Acquire::https::Proxy::{cache_host} "DIRECT";\n'
)
path = Path("/etc/apt/sources.list.d/ubuntu.sources")
path.write_text("".join(
    re.sub(r"https?://(archive|security)\.ubuntu\.com/ubuntu/?(?=\s|$)",
           lambda match: repositories[match[1]], line) if line.startswith("URIs:") else line
    for line in path.read_text().splitlines(keepends=True)
))
PYTHON
install_session() {
  apt-get update &&
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends dbus-user-session
}
if ! install_session; then
  cp /run/native-manager-ubuntu.sources "$sources"
  install_session
fi
"""


def docker(*arguments: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *arguments], check=True, text=True, capture_output=capture)  # noqa: S603, S607


def remove_container(container: str) -> None:
    result = subprocess.run(["docker", "rm", "--force", container], check=False)  # noqa: S603, S607
    if result.returncode:
        # A previous cleanup may already have removed it. A daemon failure must
        # leave the state available for the job's always-cleanup to retry.
        remaining = docker("ps", "--all", "--quiet", "--filter", f"id={container}", capture=True)
        if remaining.stdout.strip():
            result.check_returncode()


def remove_runtime(runtime: Path) -> None:
    if not runtime.exists():
        return
    # systemd creates its owned inaccessible/dir with mode 000. Restore owner
    # access before descending, without following links outside this job's tree.
    for root, directories, _ in os.walk(runtime):
        for name in directories:
            directory = Path(root) / name
            metadata = directory.lstat()
            if stat.S_ISDIR(metadata.st_mode) and metadata.st_uid == os.getuid():
                directory.chmod(metadata.st_mode | stat.S_IRWXU)
    shutil.rmtree(runtime)


def stop(state: Path) -> None:
    if not state.exists():
        return
    saved = json.loads(state.read_text())
    remove_container(saved["container"])
    remove_runtime(Path(saved["runtime_root"]))
    state.unlink()


def wait_until_ready(container: str, client: Path) -> None:
    probe_env = {
        "HOME": os.environ["HOME"],
        "PATH": os.environ["PATH"],
        "TMPDIR": "/tmp",  # noqa: S108 - match the native launcher's environment
        "XDG_RUNTIME_DIR": str(client),
    }
    deadline = time.monotonic() + 60
    while True:
        probe = subprocess.run(
            ["systemctl", "--user", "show-environment"],  # noqa: S607 - runner's native tool
            env=probe_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if probe.returncode == 0:
            return
        if time.monotonic() >= deadline:
            message = "Native user manager did not become ready: " + probe.stderr.strip()
            raise RuntimeError(message)
        docker("exec", container, "systemctl", "is-active", "--quiet", "powercontext-ci-user-manager.service")
        time.sleep(0.2)


def start(state: Path, work_dir: Path) -> None:
    image = os.environ.get("PC_CI_NATIVE_MANAGER_IMAGE", "")
    if not re.fullmatch(r".+@sha256:[0-9a-f]{64}", image):
        message = "PC_CI_NATIVE_MANAGER_IMAGE must name the runner image with its sha256 digest"
        raise ValueError(message)
    if state.exists():
        message = f"Native manager state already exists: {state}; stop it before starting again"
        raise ValueError(message)
    if not work_dir.is_dir() or not state.parent.is_relative_to(work_dir):
        message = "The state directory must exist inside the shared runner work directory"
        raise ValueError(message)
    runtime = Path(tempfile.mkdtemp(prefix="pc-native-manager-", dir=state.parent))
    container = ""
    state_created = False
    try:
        manager = runtime / "manager"
        client = runtime / "client"
        manager.mkdir(mode=0o700)
        client.mkdir(mode=0o700)
        container = docker(
            "create",
            "--privileged",
            "--cgroupns=private",
            "--network=host",
            "--user=0",
            "--tmpfs",
            "/run",
            "--tmpfs",
            "/run/lock",
            "--mount",
            f"type=bind,source={work_dir},target={work_dir}",
            "--env",
            "container=docker",
            "--entrypoint",
            "/sbin/init",
            image,
            capture=True,
        ).stdout.strip()
        with state.open("x") as output:
            state_created = True
            json.dump({"container": container, "runtime_root": str(runtime)}, output)
        docker("start", container)
        docker(
            "exec",
            "--env",
            "PC_CI_PACKAGE_CACHE_ENDPOINT=" + os.environ.get("PC_CI_PACKAGE_CACHE_ENDPOINT", ""),
            container,
            "bash",
            "-c",
            INSTALL_SESSION,
        )
        docker(
            "exec",
            container,
            "systemd-run",
            "--unit=powercontext-ci-user-manager",
            f"--uid={os.getuid()}",
            f"--gid={os.getgid()}",
            "--property=Delegate=yes",
            f"--setenv=XDG_RUNTIME_DIR={manager}",
            "/usr/lib/systemd/systemd",
            "--user",
        )
        # Cross-namespace private manager sockets reject peer PID credentials.
        # A real client directory exposing only the session bus uses systemctl's
        # standard user-bus transport and also survives the native env-clear.
        (client / "bus").symlink_to(manager / "bus")
        wait_until_ready(container, client)
        with Path(os.environ["GITHUB_ENV"]).open("a") as output:
            output.write(f"XDG_RUNTIME_DIR={client}\n")
    except BaseException:
        if container:
            remove_container(container)
        remove_runtime(runtime)
        if state_created:
            state.unlink(missing_ok=True)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop"))
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path)
    args = parser.parse_args()
    state = args.state.resolve()
    if args.action == "stop":
        stop(state)
    else:
        if args.work_dir is None:
            parser.error("start requires --work-dir")
        start(state, args.work_dir.resolve())


if __name__ == "__main__":
    main()
