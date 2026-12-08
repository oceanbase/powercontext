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

"""Disposable no-model Server fixture shared by installed-package harnesses."""

from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast
from urllib.parse import quote

import httpx
from fixture_qualification import fixture_profile
from real_server import HarnessFailure, retained_fixture_server


def saved_reference(saved: dict[str, object]) -> dict[str, object]:
    records = saved.get("records")
    if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
        raise HarnessFailure("installed_saved_atomic_record_count")
    artifact = records[0].get("artifact")
    if not isinstance(artifact, dict):
        raise HarnessFailure("installed_saved_atomic_record_missing")
    return cast(dict[str, object], artifact)


def exact_memory_text(server: httpx.Client, scope: str, reference: dict[str, object]) -> str:
    if reference.get("family") != "atomic-memory":
        raise HarnessFailure("installed_unsupported_memory_reference")
    response = server.get(
        f"/v1/scopes/{quote(scope, safe='')}/artifacts/atomic-memory/"
        f"{quote(str(reference['artifact_id']), safe='')}/revisions/{reference['revision']}"
    )
    response.raise_for_status()
    value = response.json()
    if value.get("scope_id") != scope or any(
        value.get(key) != reference.get(key) for key in ("family", "artifact_id", "revision")
    ):
        raise HarnessFailure("installed_independent_exact_read_mismatch")
    content = value.get("content")
    if not isinstance(content, dict) or content.get("schema") != "powercontext.atomic-memory.v1":
        raise HarnessFailure("installed_exact_atomic_content_mismatch")
    text = content.get("text")
    if not isinstance(text, str):
        raise HarnessFailure("installed_exact_atomic_text_missing")
    return text


def wait_ready(client: httpx.Client, process: subprocess.Popen[bytes]) -> None:
    for _ in range(150):
        if process.poll() is not None:
            raise HarnessFailure("installed_server_exited")
        try:
            if client.get("/health/ready").is_success:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise HarnessFailure("installed_server_readiness_timeout")


@contextmanager
def isolated_server(
    *, qualified_wheel: Path | None = None, expected_sha256: str | None = None
) -> Iterator[tuple[httpx.Client, str, str]]:
    desktop = Path(__file__).resolve().parents[1]
    if qualified_wheel is None:
        wheels = list((desktop / ".artifacts/server-wheel").glob("*.whl"))
        if len(wheels) != 1:
            raise HarnessFailure("installed_server_wheel_count")
        wheel = wheels[0]
        expected_digest = fixture_profile(desktop)["artifactSha256"]
    else:
        if not qualified_wheel.is_file() or qualified_wheel.is_symlink() or expected_sha256 is None:
            raise HarnessFailure("installed_qualified_server_wheel_missing")
        wheel = qualified_wheel
        expected_digest = expected_sha256
    wheel_bytes = wheel.read_bytes()
    wheel_digest = hashlib.sha256(wheel_bytes).hexdigest()
    if wheel_digest != expected_digest:
        raise HarnessFailure("installed_server_qualification_mismatch")
    with tempfile.TemporaryDirectory(prefix="desktop-installed-server-") as directory:
        temp = Path(directory)
        wheel_root = temp / "wheel"
        with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as archive:
            archive.extractall(wheel_root)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        config = {
            "wheel_root": str(wheel_root),
            "workspace": str(temp),
            "database": f"sqlite+aiosqlite:///{temp / 'data.db'}",
            "token": None,
            "prefix": "",
            "port": port,
            "tls": False,
            "uvicorn_log_level": "warning",
            "response_loss_path": None,
            "statistics_usage_path": None,
            "provider": False,
            "identity_change_path": str(temp / "identity-changed"),
            "reader_token": "unused",
            "key": "",
            "certificate": "",
        }
        config_path = temp / "server.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        environment = {
            key: value
            for key, value in os.environ.items()
            if key.upper()
            in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}
        }
        log_path = temp / "server.log"
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(  # noqa: S603 - fixed local fixture executable
                [sys.executable, "-I", str(desktop / "tests/real_server.py"), "--serve", str(config_path)],
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=log,
                env=environment,
            )
            with (
                retained_fixture_server(
                    process,
                    log,
                    log_path,
                    desktop / ".artifacts",
                    label="installed-ui-server",
                    port=port,
                    wheel_sha256=wheel_digest,
                ),
                httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10) as client,
            ):
                wait_ready(client, process)
                response = client.post(
                    "/v1/scopes",
                    json={
                        "title": "Desktop installed CI",
                        "summary": "Synthetic installed UI acceptance",
                        "idempotency_key": "desktop-installed-ui-scope",
                    },
                )
                response.raise_for_status()
                yield client, response.json()["scope_id"], wheel_digest
