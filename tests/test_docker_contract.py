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

"""Smoke test that the documented container image starts under its own environment.

The published image binds ``0.0.0.0`` with authentication disabled, so the unauthenticated-bind
guard would refuse to start unless the image also declares the opt-in. This test reads the real
``POWERCONTEXT_SERVER_*`` environment straight from ``docker/Dockerfile`` and drives the documented
``server run`` invocation (no CLI overrides, as ``docker run ... powercontext-server:local`` uses),
so a Dockerfile that drops the opt-in fails here instead of only in a Compose file that sets its own.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from powercontext.cli.app import create_cli
from powercontext.server.cli import app as server_app
from powercontext.server.settings import ServerSettings

_DOCKERFILE = Path(__file__).resolve().parent.parent / "docker" / "Dockerfile"
_SERVER_ENV_PATTERN = re.compile(r"(POWERCONTEXT_SERVER_[A-Z0-9_]+)=([^\s\\]+)")


def _dockerfile_server_environment() -> dict[str, str]:
    """Extract the image's ``POWERCONTEXT_SERVER_*`` ENV assignments from the Dockerfile."""

    return {
        name: shlex.split(value)[0]
        for name, value in _SERVER_ENV_PATTERN.findall(_DOCKERFILE.read_text(encoding="utf-8"))
    }


@pytest.mark.parametrize(("status", "expected_exit"), [(200, 0), (503, 1)])
def test_container_healthcheck_probes_the_configured_port(status: int, expected_exit: int) -> None:
    class ReadinessHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status if self.path == "/health/ready" else 404)
            self.end_headers()

    dockerfile = _DOCKERFILE.read_text(encoding="utf-8")
    healthcheck = re.search(r"^HEALTHCHECK [^\n]*\\\n\s*CMD (\[[^\n]+\])", dockerfile, re.MULTILINE)
    assert healthcheck is not None
    _, *args = json.loads(healthcheck[1])
    with HTTPServer(("127.0.0.1", 0), ReadinessHandler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            result = subprocess.run(
                [sys.executable, *args],
                env={**os.environ, "POWERCONTEXT_SERVER_HTTP_PORT": str(server.server_port), "no_proxy": "*"},
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        finally:
            server.shutdown()
            worker.join()
    assert result.returncode == expected_exit, result.stderr
    if status == 503:
        assert "HTTP Error 503" in result.stderr


@pytest.mark.parametrize("override", [None, "sqlite"])
def test_container_database_default_and_sqlite_override(monkeypatch: pytest.MonkeyPatch, override: str | None) -> None:
    for name in list(os.environ):
        if name.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(name, raising=False)
    for name, value in _dockerfile_server_environment().items():
        monkeypatch.setenv(name, value)
    home = re.search(r"POWERCONTEXT_HOME=([^\s\\]+)", _DOCKERFILE.read_text(encoding="utf-8"))
    assert home is not None
    monkeypatch.setenv("POWERCONTEXT_HOME", home[1])
    if override is not None:
        monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", override)

    database = ServerSettings().database

    assert database.kind == (override or "seekdb")
    if database.kind == "seekdb":
        assert database.path == Path("/data/seekdb")
    else:
        assert database.url == "sqlite+aiosqlite:////data/powercontext.db"


@pytest.mark.parametrize(
    ("backend", "url"),
    [
        ("sqlite", "sqlite+aiosqlite:////data/custom.db"),
        ("oceanbase", "mysql+aoceanbase://test:test@localhost:2881/powercontext?charset=utf8mb4"),
    ],
)
def test_container_preserves_json_database_override(monkeypatch: pytest.MonkeyPatch, backend: str, url: str) -> None:
    for name in list(os.environ):
        if name.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(name, raising=False)
    for name, value in _dockerfile_server_environment().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE", json.dumps({"kind": backend, "url": url}))

    database = ServerSettings().database

    assert database.kind == backend
    if database.kind == "oceanbase":
        assert database.url.get_secret_value() == url
    else:
        assert database.kind == "sqlite"
        assert database.url == url


def test_documented_container_invocation_starts_out_of_the_box(monkeypatch: pytest.MonkeyPatch) -> None:
    run_server = Mock()
    tracing = Mock()
    monkeypatch.setattr("powercontext.server.cli._run_server", run_server)
    monkeypatch.setattr("powercontext.server.logging.configure_server_logging", lambda _config, **_kwargs: None)
    monkeypatch.setattr("powercontext.server.tracing.configure_server_tracing", lambda _config, **_kwargs: tracing)
    # Reproduce the container's environment exactly, with no ambient POWERCONTEXT_SERVER_* leaking in.
    for name in list(os.environ):
        if name.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(name, raising=False)
    for name, value in _dockerfile_server_environment().items():
        monkeypatch.setenv(name, value)

    # The documented `docker run` passes no CLI overrides; the image's CMD is `server run`.
    result = CliRunner().invoke(create_cli([server_app]), ["server", "run"])

    assert result.exit_code == 0, result.output
    run_server.assert_called_once()
    assert run_server.call_args.kwargs["host"] == "0.0.0.0"  # noqa: S104 - the image's documented bind.
