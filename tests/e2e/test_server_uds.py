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

"""Formal CLI UDS listener, authentication, and restart behavior in real processes."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import token_urlsafe
from threading import Thread
from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="UDS supports Linux and macOS")

_TOKEN = "disposable-uds-test-token"  # noqa: S105
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}
_CLI = [
    sys.executable,
    "-c",
    "import faulthandler, signal; "
    "faulthandler.register(signal.SIGUSR1, all_threads=True); "
    "from powercontext.cli.app import main; main()",
    "server",
    "run",
    "--no-env-file",
]


def _environment(directory: Path) -> dict[str, str]:
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith(("POWERCONTEXT_", "OTEL_", "OPENAI_"))
    }
    environment.update({
        "POWERCONTEXT_HOME": str(directory / "home"),
        "POWERCONTEXT_SERVER_DATABASE_KIND": "sqlite",
        "POWERCONTEXT_SERVER_DATABASE_URL": f"sqlite+aiosqlite:///{directory / 'runtime.db'}",
        "POWERCONTEXT_SERVER_ACCESS_MODE": "enforced",
        "POWERCONTEXT_SERVER_AUTH_TOKEN": _TOKEN,
        "POWERCONTEXT_SERVER_MCP_ENABLED": "false",
        "POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "false",
        "POWERCONTEXT_SERVER_LOGGING_ACCESS": "false",
        "POWERCONTEXT_SERVER_RUNTIME": json.dumps({"artifact_processing_families": []}),
        "POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET": "disposable-uds-signing-secret-32-bytes",
    })
    return environment


@contextmanager
def _running_server(
    directory: Path,
    socket_path: Path,
    environment: dict[str, str],
    *,
    from_environment: bool = False,
) -> Iterator[tuple[subprocess.Popen[bytes], httpx.Client]]:
    command = _CLI if from_environment else [*_CLI, "--uds", str(socket_path)]
    log_path = directory / "server.log"
    with log_path.open("a", encoding="utf-8") as output:
        process = subprocess.Popen(
            command,
            cwd=directory,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(
                transport=httpx.HTTPTransport(uds=str(socket_path), retries=0),
                base_url="http://localhost",
                headers=_HEADERS,
                trust_env=False,
                timeout=httpx.Timeout(3, read=10),
            ) as client:
                deadline = time.monotonic() + 45
                while True:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        pytest.fail(f"UDS CLI did not become ready: {log_path.read_text()}")
                    try:
                        ready = client.get("/health/ready", timeout=3)
                        if ready.status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.05)
                yield process, client
        except httpx.ReadTimeout:
            if process.poll() is None:
                with suppress(OSError, subprocess.TimeoutExpired):
                    process.send_signal(signal.SIGUSR1)
                    # Let the signal handler write its traceback before cleanup kills the CLI.
                    process.wait(timeout=1)
            raise
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)


def _rejected_launch(
    directory: Path, socket_path: Path, environment: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [*_CLI, "--uds", str(socket_path)],
        cwd=directory,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    return result


def _prepare(client: httpx.Client, scope_id: str) -> dict[str, Any]:
    response = client.post(
        "/v1/context/prepare",
        json={
            "scope_id": scope_id,
            "query": "UDS",
            "assembly": {"sections": [{"family": "memory", "limit": 8}]},
        },
    )
    assert response.status_code == 200, response.text
    prepared = response.json()
    assert "8123" in prepared["content"]
    return prepared


def _check_mcp(client: httpx.Client) -> None:
    request = {
        "jsonrpc": "2.0",
        "id": "uds-initialize",
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "uds-acceptance", "version": "1"},
        },
    }
    headers = {"Accept": "application/json, text/event-stream"}
    refused = client.post("/mcp", json=request, headers=headers | {"Authorization": ""}, follow_redirects=True)
    assert refused.status_code == 401, refused.text
    response = client.post("/mcp", json=request, headers=headers, follow_redirects=True)
    assert response.status_code == 200, response.text
    initialized = (
        response.json()
        if response.headers["content-type"].startswith("application/json")
        else next(json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: "))
    )
    assert initialized["id"] == "uds-initialize"
    assert initialized["result"]["protocolVersion"]
    assert "capabilities" in initialized["result"]
    assert initialized["result"]["serverInfo"]["name"]


def test_cli_uds_authorization_context_and_process_restarts(tmp_path, short_tmp_path):
    socket_path = short_tmp_path / "private" / "core.sock"
    environment = _environment(tmp_path)
    environment["POWERCONTEXT_SERVER_MCP_ENABLED"] = "true"
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        reserved.listen()
        # A successful UDS start while this address is occupied proves it never binds the configured TCP listener.
        environment["POWERCONTEXT_SERVER_HTTP_HOST"] = "127.0.0.1"
        environment["POWERCONTEXT_SERVER_HTTP_PORT"] = str(reserved.getsockname()[1])
        with _running_server(tmp_path, socket_path, environment) as (process, client):
            assert stat.S_IMODE(socket_path.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
            assert client.get("/v1/capabilities", headers={"Authorization": ""}).status_code == 401
            assert client.get("/v1/capabilities", headers={"Authorization": "Bearer invalid"}).status_code == 401
            assert client.get("/v1/capabilities").status_code == 200
            assert client.get("/metrics").status_code == 200
            _check_mcp(client)
            created = client.post(
                "/v1/scopes",
                json={"title": "UDS", "summary": "Gateway listener acceptance", "idempotency_key": "uds-scope"},
            )
            assert created.status_code == 201, created.text
            scope_id = created.json()["scope_id"]
            granted = client.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": "service", "id": "server-token"},
                    "resource": {"type": "scope", "scope_id": scope_id},
                    "role": "scope.contributor",
                    "idempotency_key": "uds-contributor",
                },
            )
            assert granted.status_code == 201, granted.text
            remembered = client.post(
                "/v1/memory/remember",
                json={"scope_id": scope_id, "kind": "fact", "text": "UDS 中文网关保留端口 8123。"},
            )
            assert remembered.status_code == 200, remembered.text
            _prepare(client, scope_id)

            # Competing launches must leave the first process and its socket usable.
            socket_identity = socket_path.stat().st_ino
            _rejected_launch(tmp_path, socket_path, environment)
            assert socket_path.stat().st_ino == socket_identity
            assert client.get("/v1/capabilities").status_code == 200
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=20) in {0, -signal.SIGTERM}
        assert not socket_path.exists()

        environment["POWERCONTEXT_SERVER_HTTP_UDS"] = str(socket_path)
        with _running_server(tmp_path, socket_path, environment, from_environment=True) as (process, client):
            _prepare(client, scope_id)
            process.kill()
            assert process.wait(timeout=10) == -signal.SIGKILL
        assert socket_path.is_socket()

        # A real crash leaves the tracked socket behind; the next CLI start reclaims it and retains the database.
        with _running_server(tmp_path, socket_path, environment, from_environment=True) as (process, client):
            _prepare(client, scope_id)
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=20) in {0, -signal.SIGTERM}
        assert not socket_path.exists()


def test_cli_shutdown_preserves_replacement_with_reused_inode(tmp_path, short_tmp_path):
    socket_path = short_tmp_path / "drain.sock"
    with _running_server(tmp_path, socket_path, _environment(tmp_path)) as (process, client):
        client.close()
        original = socket_path.lstat()
        process.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + 15
        while True:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(socket_path))
                except ConnectionRefusedError:
                    process.send_signal(signal.SIGSTOP)
                    break
                except FileNotFoundError:
                    pytest.skip("Server completed cleanup before the shutdown window was observed")
            assert time.monotonic() < deadline, "Server did not close its listener during shutdown"
            time.sleep(0.001)
        try:
            _, stopped = os.waitpid(process.pid, os.WUNTRACED)
            if not os.WIFSTOPPED(stopped) or not socket_path.exists():
                pytest.skip("Server completed cleanup before it could be suspended")
            socket_path.unlink()
            for _ in range(128):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as replacement:
                    replacement.bind(str(socket_path))
                    replacement.listen()
                    current = socket_path.lstat()
                    if (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
                        socket_path.unlink()
                        continue
                    assert current.st_ctime_ns != original.st_ctime_ns
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                        probe.connect(str(socket_path))
                        accepted, _ = replacement.accept()
                        accepted.close()
                    process.send_signal(signal.SIGCONT)
                    assert process.wait(timeout=20) in {0, -signal.SIGTERM}
                    assert socket_path.is_socket(), "Old Server cleanup removed a replacement socket"
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                        probe.connect(str(socket_path))
                        accepted, _ = replacement.accept()
                        accepted.close()
                    break
            else:
                pytest.skip("Filesystem did not reuse the released socket inode")
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGCONT)


@pytest.mark.parametrize("occupied_by", ["file", "symlink", "untracked_socket"])
def test_cli_uds_preserves_occupied_paths(tmp_path, short_tmp_path, occupied_by):
    socket_path = short_tmp_path / "occupied.sock"
    protected = short_tmp_path / "protected.txt"
    protected.write_text("leave this file intact", encoding="utf-8")
    with socket.socket(socket.AF_UNIX) as foreign_listener:
        if occupied_by == "file":
            socket_path.write_text("another application's file", encoding="utf-8")
        elif occupied_by == "symlink":
            socket_path.symlink_to(protected)
        else:
            foreign_listener.bind(str(socket_path))
            foreign_listener.listen()
        original = socket_path.lstat()
        _rejected_launch(tmp_path, socket_path, _environment(tmp_path))
        current = socket_path.lstat()
        assert (current.st_ino, current.st_mode) == (original.st_ino, original.st_mode)
        assert protected.read_text(encoding="utf-8") == "leave this file intact"
        if occupied_by == "file":
            assert socket_path.read_text(encoding="utf-8") == "another application's file"
        elif occupied_by == "symlink":
            assert socket_path.readlink() == protected
        else:
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(1)
                connection.connect(str(socket_path))
                accepted, _ = foreign_listener.accept()
                accepted.close()


def test_cli_uds_startup_failure_releases_socket(tmp_path, short_tmp_path):
    socket_path = short_tmp_path / "failed.sock"
    invalid_database = tmp_path / "database-is-a-directory"
    invalid_database.mkdir()
    environment = _environment(tmp_path)
    environment["POWERCONTEXT_SERVER_DATABASE_URL"] = f"sqlite+aiosqlite:///{invalid_database}"
    result = _rejected_launch(tmp_path, socket_path, environment)
    assert "Application startup failed" in result.stdout + result.stderr
    assert not socket_path.exists()
    assert invalid_database.is_dir()


@contextmanager
def _https_proxy(directory: Path, socket_path: Path) -> Iterator[tuple[str, ssl.SSLContext]]:
    """Terminate real TLS and relay HTTP to the private socket with the public Host."""
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl is required to generate the disposable TLS proxy certificate")
    certificate, key = directory / "proxy.crt", directory / "proxy.key"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, key)
    with httpx.Client(transport=httpx.HTTPTransport(uds=str(socket_path)), trust_env=False, timeout=5) as upstream:

        class Proxy(BaseHTTPRequestHandler):
            def _forward(self) -> None:
                request = httpx.Request(
                    self.command,
                    f"http://localhost{self.path}",
                    content=self.rfile.read(int(self.headers.get("Content-Length", "0"))),
                    headers={**dict(self.headers), "X-Forwarded-Proto": "https", "X-Forwarded-For": "127.0.0.1"},
                )
                response = upstream.send(request)
                self.send_response(response.status_code)
                for name, value in response.headers.multi_items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(response.content)

            do_GET = do_POST = _forward

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - match the stdlib signature.
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as proxy:
            proxy.socket = tls.wrap_socket(proxy.socket, server_side=True)
            thread = Thread(target=proxy.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"https://127.0.0.1:{proxy.server_port}", ssl.create_default_context(cafile=certificate)
            finally:
                proxy.shutdown()
                thread.join(timeout=5)


def test_member_https_cookie_and_canonical_public_origin(tmp_path, short_tmp_path):
    socket_path = short_tmp_path / "member.sock"
    environment = _environment(tmp_path)
    environment["POWERCONTEXT_SERVER_HTTP_UDS_EXTERNAL_SCHEME"] = "https"
    environment["POWERCONTEXT_SERVER_PUBLIC_URL"] = "https://Accounts.example.test:443"
    origin = "https://accounts.example.test"
    headers = {"Host": "accounts.example.test", "Origin": origin}
    with (
        _running_server(tmp_path, socket_path, environment) as (_, operator),
        _https_proxy(tmp_path, socket_path) as (url, tls),
        httpx.Client(base_url=url, verify=tls, trust_env=False, headers=headers) as browser,
    ):
        email = "owner@example.test"
        invitation = operator.post("/v1/org-bootstrap", json={"slug": "team", "name": "Team", "email": email})
        assert invitation.status_code == 200
        password = token_urlsafe(32)
        joined = browser.post(
            "/v1/org-registration", json={"invitation_code": invitation.json()["invitation_code"], "password": password}
        )
        assert joined.status_code == 200
        assert all(
            item in joined.headers["set-cookie"]
            for item in ("__Host-pc_session=", "Secure", "HttpOnly", "SameSite=lax")
        )
        browser.cookies.clear()
        credentials = {"email": email, "password": password}
        for invalid in (
            "null",
            origin + ":444",
            origin + "/",
            "https://user@accounts.example.test",
            "http://accounts.example.test",
        ):
            blocked = browser.post("/v1/auth/login", headers={"Origin": invalid}, json=credentials)
            assert blocked.status_code == 403 and "set-cookie" not in blocked.headers
        logged_in = browser.post("/v1/auth/login", json=credentials)
        assert logged_in.status_code == 200
        cookie = logged_in.headers["set-cookie"]
        assert cookie.startswith("__Host-pc_session=") and "domain=" not in cookie.lower()
        for attribute in ("Secure", "HttpOnly", "Path=/", "SameSite=lax", "Max-Age=604800"):
            assert attribute in cookie
        assert logged_in.headers["cache-control"] == "no-store"
        session = browser.get("/v1/auth/session")
        assert session.status_code == 200
        csrf = {"X-CSRF-Token": session.json()["csrf_token"]}
        assert browser.post("/v1/auth/logout", headers={**csrf, "Origin": origin + ":444"}).status_code == 403
        assert browser.post("/v1/auth/logout", headers=csrf).status_code == 204
        assert browser.get("/v1/auth/session").status_code == 401


@pytest.mark.parametrize("external_scheme", [None, "https"])
def test_dashboard_login_through_https_uds_proxy(tmp_path, short_tmp_path, external_scheme):
    socket_path = short_tmp_path / "proxy.sock"
    environment = _environment(tmp_path)
    environment["POWERCONTEXT_SERVER_DASHBOARD_ENABLED"] = "true"
    environment["FORWARDED_ALLOW_IPS"] = "*"
    if external_scheme is not None:
        environment["POWERCONTEXT_SERVER_HTTP_UDS_EXTERNAL_SCHEME"] = external_scheme
    with _running_server(tmp_path, socket_path, environment) as (process, direct):
        with _https_proxy(tmp_path, socket_path) as (url, tls), httpx.Client(verify=tls, trust_env=False) as browser:
            response = browser.post(f"{url}/dashboard/session", headers={"Origin": url}, data={"token": _TOKEN})
            if external_scheme is None:
                assert response.status_code == 403
                assert "set-cookie" not in response.headers
                # Neither wildcard forwarding nor claimed loopback/HTTPS headers grants trust.
                response = direct.post(
                    "/dashboard/session", headers={"Origin": "http://localhost"}, data={"token": _TOKEN}
                )
                # A Unix socket is not an explicit loopback HTTP listener.
                assert response.status_code == 403
                assert "set-cookie" not in response.headers
                receiver = direct.post(
                    "/v1/skill/remote/target/enroll",
                    headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "127.0.0.1"},
                    json={"enrollment_code": "x" * 32, "installation_id": "uds-test", "receiver_version": "1"},
                )
                assert receiver.status_code == 422
                assert receiver.json()["error"]["code"] == "invalid_request"
            else:
                assert response.status_code == 303
                cookie = response.headers["set-cookie"]
                assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
                for origin in (url.replace("https:", "http:"), "https://other.example"):
                    rejected = browser.post(
                        f"{url}/dashboard/session", headers={"Origin": origin}, data={"token": _TOKEN}
                    )
                    assert rejected.status_code == 403
                    assert "set-cookie" not in rejected.headers
        process.terminate()
        process.wait(timeout=15)
    assert not socket_path.exists()
