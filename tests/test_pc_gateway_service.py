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

"""The Gateway service files, their locks, and the launcher that replaces itself with ``pc-gateway``."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from powercontext.cli.pc import gateway_launcher, gateway_release, gateway_service
from powercontext.cli.pc.gateway_service import (
    GatewayDefinition,
    GatewayService,
    LaunchdGatewayAdapter,
    RegistrationState,
    SystemdGatewayAdapter,
)
from powercontext.service.adapters.launchd import LaunchdUserAdapter
from powercontext.service.adapters.systemd import SystemdUserAdapter
from powercontext.service.environment import write_protected_file

ACCESS_KEY = "gw-access-SECRET-4f2a9c"
UPSTREAM_KEY = "sk-upstream-SECRET-81be0d"
CORE_TOKEN = "core-token-SECRET-77aa"  # noqa: S105 - a test value.

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the Gateway service exists on macOS and Linux only")


def _profile(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "config" / "revisions" / "gateway-0123456789abcdef.env"
    write_protected_file(
        path,
        (
            "PC_GATEWAY_LISTEN=127.0.0.1:8799\n"
            f"PC_GATEWAY_API_KEY={ACCESS_KEY}\n"
            f"PC_GATEWAY_UPSTREAM_API_KEY={UPSTREAM_KEY}\n"
            f"PC_GATEWAY_CORE_TOKEN={CORE_TOKEN}\n"
            "PC_GATEWAY_CORE_BASE=http://127.0.0.1:8000\n"
            "NOT_FOR_THE_GATEWAY=leak\n"
            f"{extra}"
        ).encode(),
    )
    return path


def _fake_gateway(tmp_path: Path) -> Path:
    """A stand-in pc-gateway that records its PID and environment, then exits."""

    binary = tmp_path / "bin" / "pc-gateway"
    binary.parent.mkdir(parents=True)
    binary.write_text(
        "#!/bin/sh\n"
        f'echo "$$" > "{tmp_path}/gateway.pid"\n'
        f'env > "{tmp_path}/gateway.env.out"\n'
        'echo "gateway stderr line" >&2\n'
    )
    binary.chmod(0o755)
    return binary


def _definition(tmp_path: Path, profile: Path, binary: Path) -> GatewayDefinition:
    from powercontext.service.environment import read_protected_file

    return GatewayDefinition(
        python_executable=sys.executable,
        binary=str(binary),
        binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
        version="1.2.3",
        env_file=read_protected_file(profile).identity,
        log_dir=str(tmp_path / "logs"),
    )


@pytest.mark.parametrize("adapter_kind", ["launchd", "systemd"])
def test_service_files_hold_no_settings_or_keys(tmp_path: Path, adapter_kind: str) -> None:
    adapter = (
        LaunchdGatewayAdapter(home=tmp_path, uid=501)
        if adapter_kind == "launchd"
        else SystemdGatewayAdapter(config_home=tmp_path)
    )
    content = adapter.render(_definition(tmp_path, _profile(tmp_path), _fake_gateway(tmp_path)))

    for forbidden in (ACCESS_KEY, UPSTREAM_KEY, CORE_TOKEN, "PC_GATEWAY_API_KEY", "PC_GATEWAY_UPSTREAM_API_KEY"):
        assert forbidden.encode() not in content
    assert b"powercontext.cli.pc.gateway_launcher" in content


def test_launchd_waits_for_the_drain_and_keeps_logs(tmp_path: Path) -> None:
    adapter = LaunchdGatewayAdapter(home=tmp_path, uid=501)
    payload = plistlib.loads(adapter.render(_definition(tmp_path, _profile(tmp_path), _fake_gateway(tmp_path))))

    assert payload["Label"] == "com.oceanbase.powercontext.gateway"
    assert payload["ExitTimeOut"] >= 35
    assert payload["StandardErrorPath"] == str(tmp_path / "logs" / "gateway.stderr.log")
    assert payload["ProgramArguments"][1:5] == ["-I", "-B", "-m", "powercontext.cli.pc.gateway_launcher"]


def test_systemd_waits_for_the_drain_and_stops_retrying_configuration_errors(tmp_path: Path) -> None:
    adapter = SystemdGatewayAdapter(config_home=tmp_path)
    unit = adapter.render(_definition(tmp_path, _profile(tmp_path), _fake_gateway(tmp_path))).decode()

    assert adapter.artifact_path.name == "powercontext-gateway.service"
    timeout = next(line for line in unit.splitlines() if line.startswith("TimeoutStopSec="))
    assert int(timeout.removeprefix("TimeoutStopSec=").removesuffix("s")) >= 35
    for line in ("Restart=on-failure", "StartLimitBurst=3", "RestartPreventExitStatus=2"):
        assert line in unit.splitlines()


def test_the_gateway_has_its_own_lock_beside_its_own_service_file(tmp_path: Path) -> None:
    launchd = LaunchdGatewayAdapter(home=tmp_path, uid=501)
    systemd = SystemdGatewayAdapter(config_home=tmp_path)

    assert launchd.lock_path.name == ".com.oceanbase.powercontext.gateway.lock"
    assert systemd.lock_path.name == ".powercontext-gateway.service.lock"
    assert launchd.lock_path != LaunchdUserAdapter(home=tmp_path, uid=501).lock_path
    assert systemd.lock_path != SystemdUserAdapter(config_home=tmp_path).lock_path


def test_a_service_file_pc_did_not_write_is_reported_as_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = SystemdGatewayAdapter(config_home=tmp_path)
    monkeypatch.setattr(adapter, "support", lambda: (True, "test"))
    monkeypatch.setattr(adapter, "state", lambda: gateway_service.ManagerState.INACTIVE)
    service = GatewayService(adapter)
    definition = _definition(tmp_path, _profile(tmp_path), _fake_gateway(tmp_path))

    adapter.artifact_path.parent.mkdir(parents=True)
    adapter.artifact_path.write_bytes(adapter.render(definition))
    owned = service.inspect()
    assert owned.state is RegistrationState.INSTALLED
    assert owned.definition == definition

    adapter.artifact_path.write_bytes(adapter.render(definition).replace(b"Restart=on-failure", b"Restart=always"))
    assert service.inspect().state is RegistrationState.FOREIGN


def _launch(tmp_path: Path, profile: Path, binary: Path, *, digest: str | None = None) -> tuple[int, int, str]:
    definition = _definition(tmp_path, profile, binary)
    arguments = definition.launcher_arguments()
    if digest is not None:
        arguments[arguments.index("--binary-sha256") + 1] = digest
    outer = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "OUTER_SECRET": "outer-leak",
        "PC_GATEWAY_TARGET_BINDING": "required",
    }
    process = subprocess.Popen(arguments, env=outer, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    _stdout, stderr = process.communicate(timeout=60)
    return process.returncode, process.pid, stderr


def test_the_launcher_becomes_the_gateway_with_only_its_settings(tmp_path: Path) -> None:
    profile, binary = _profile(tmp_path), _fake_gateway(tmp_path)

    returncode, pid, stderr = _launch(tmp_path, profile, binary)

    assert returncode == 0, stderr
    # The same PID proves execve: the service manager's SIGTERM reaches pc-gateway itself.
    assert int((tmp_path / "gateway.pid").read_text()) == pid
    received = dict(
        line.split("=", 1) for line in (tmp_path / "gateway.env.out").read_text().splitlines() if "=" in line
    )
    assert received["PC_GATEWAY_LISTEN"] == "127.0.0.1:8799"
    assert received["PC_GATEWAY_API_KEY"] == ACCESS_KEY
    assert received["PC_GATEWAY_TARGET_BINDING"] == "required"
    assert received["HOME"] == str(tmp_path)
    assert "NOT_FOR_THE_GATEWAY" not in received
    assert "OUTER_SECRET" not in received


def test_the_launcher_refuses_a_changed_profile_or_binary(tmp_path: Path) -> None:
    profile, binary = _profile(tmp_path), _fake_gateway(tmp_path)
    definition = _definition(tmp_path, profile, binary)

    returncode, _pid, stderr = _launch(tmp_path, profile, binary, digest="0" * 64)
    assert returncode == 2
    assert "changed since it was registered" in stderr

    # The registered identity no longer matches once the profile is rewritten.
    write_protected_file(profile, b"PC_GATEWAY_LISTEN=0.0.0.0:9\n")
    changed = subprocess.run(definition.launcher_arguments(), capture_output=True, text=True, timeout=60, check=False)
    assert changed.returncode == 2
    assert not (tmp_path / "gateway.pid").exists()


def test_the_launcher_rotates_a_large_log_once(tmp_path: Path) -> None:
    log = tmp_path / "gateway.stderr.log"
    log.write_bytes(b"x" * 2048)
    saved = os.dup(2)
    try:
        gateway_launcher.rotate_log(log, limit=1024)
    finally:
        os.dup2(saved, 2)
        os.close(saved)

    assert (tmp_path / "gateway.stderr.log.1").stat().st_size == 2048
    assert log.exists()
    assert log.stat().st_size == 0


def test_launchd_restarts_stop_after_the_start_limit(tmp_path: Path) -> None:
    record = tmp_path / "starts.json"

    results = [gateway_launcher.start_limit_reached(record, burst=3, interval=60, now=100 + n) for n in range(4)]

    assert results == [False, False, False, True]
    assert gateway_launcher.start_limit_reached(record, burst=3, interval=60, now=1000) is False
    assert json.loads(record.read_text()) == [1000]


# Release download and verification


def _archive(
    tmp_path: Path,
    overrides: dict[str, object] | None = None,
    *,
    version: str = "1.2.3",
    target: str = "x86_64-unknown-linux-gnu",
) -> bytes:
    import io
    import tarfile

    binary = f'#!/bin/sh\necho "pc-gateway {version} (0123abc; {target})"\n'.encode()
    manifest = {"format": 1, "version": version, "target": target, "binary_sha256": hashlib.sha256(binary).hexdigest()}
    options = overrides or {}
    manifest.update({key: value for key, value in options.items() if key in manifest})
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        members = [("pc-gateway", binary), ("manifest.json", json.dumps(manifest).encode())]
        for name, content in members[:1] if options.get("no_manifest") else members:
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(content), 0o755
            archive.addfile(member, io.BytesIO(content))
        if options.get("link"):
            link = tarfile.TarInfo("evil")
            link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
            archive.addfile(link)
    return buffer.getvalue()


@pytest.fixture
def release_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, bytes]]:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    files: dict[str, bytes] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = files.get(self.path.rsplit("/", 1)[-1])
            self.send_response(200 if body is not None else 404)
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - BaseHTTPRequestHandler signature.
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    monkeypatch.setenv(gateway_release.DOWNLOAD_URL_ENV, f"http://127.0.0.1:{server.server_address[1]}/release")
    try:
        yield files
    finally:
        server.shutdown()
        server.server_close()


def _publish(files: dict[str, bytes], archive: bytes, *, digest: str | None = None) -> None:
    name = "powercontext-gateway-1.2.3-x86_64-unknown-linux-gnu.tar.gz"
    files[name] = archive
    files[f"{name}.sha256"] = f"{digest or hashlib.sha256(archive).hexdigest()}  {name}\n".encode()


def test_a_verified_release_is_installed_under_its_version(tmp_path: Path, release_server: dict[str, bytes]) -> None:
    _publish(release_server, _archive(tmp_path))

    installed = gateway_release.download("1.2.3", "x86_64-unknown-linux-gnu")

    assert installed.path == tmp_path / "data" / "gateway" / "1.2.3" / "pc-gateway"
    assert installed.sha256 == hashlib.sha256(installed.path.read_bytes()).hexdigest()
    assert [path.name for path in (tmp_path / "data" / "gateway").iterdir()] == ["1.2.3"]


@pytest.mark.parametrize(
    ("archive_options", "digest", "message"),
    [
        ({}, "0" * 64, "does not match its published SHA-256"),
        ({"link": True}, None, "only plain files"),
        ({"binary_sha256": "f" * 64}, None, "binary_sha256"),
        ({"version": "9.9.9"}, None, "version"),
        ({"no_manifest": True}, None, "has no manifest.json"),
    ],
)
def test_a_release_that_does_not_verify_installs_nothing(
    tmp_path: Path,
    release_server: dict[str, bytes],
    archive_options: dict[str, object],
    digest: str | None,
    message: str,
) -> None:
    _publish(release_server, _archive(tmp_path, archive_options), digest=digest)

    with pytest.raises(gateway_release.GatewayReleaseError, match=message):
        gateway_release.download("1.2.3", "x86_64-unknown-linux-gnu")

    assert not (tmp_path / "data" / "gateway" / "1.2.3").exists()


def test_platforms_without_a_gateway_build_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(gateway_release.GatewayPlatformError, match="WSL2"):
        gateway_release.platform_target(system="win32", machine="x86_64")
    monkeypatch.setattr(gateway_release.platform, "mac_ver", lambda: ("14.6", ("", "", ""), "arm64"))
    with pytest.raises(gateway_release.GatewayPlatformError, match="macOS 15"):
        gateway_release.platform_target(system="darwin", machine="arm64")
    monkeypatch.setattr(gateway_release, "_glibc_version", lambda: None)
    with pytest.raises(gateway_release.GatewayPlatformError, match="musl"):
        gateway_release.platform_target(system="linux", machine="x86_64")
    monkeypatch.setattr(gateway_release, "_glibc_version", lambda: (2, 27))
    with pytest.raises(gateway_release.GatewayPlatformError, match=r"2\.28"):
        gateway_release.platform_target(system="linux", machine="aarch64")
    monkeypatch.setattr(gateway_release, "_glibc_version", lambda: (2, 31))
    assert gateway_release.platform_target(system="linux", machine="aarch64") == "aarch64-unknown-linux-gnu"


def test_pc_gateway_never_prunes_the_profile_the_gateway_service_runs_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from powercontext.cli.pc import gateway as gateway_module
    from powercontext.cli.pc import paths
    from powercontext.cli.pc.app import app

    monkeypatch.setenv("POWERCONTEXT_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(gateway_module, "_interactive", lambda: False)
    monkeypatch.setattr(gateway_module, "_typed_in_terminal", lambda: False)
    monkeypatch.setattr(
        gateway_module, "_inspect_core", lambda: gateway_module.CoreService(gateway_module.CoreOwner.NONE)
    )
    adapter = SystemdGatewayAdapter(config_home=tmp_path / "systemd-home")
    monkeypatch.setattr(gateway_service, "native_gateway_adapter", lambda: adapter)

    def configure(key: str) -> Path:
        monkeypatch.setenv("TEST_KEY", key)
        arguments = ["gateway", "--base-url", "https://api.example.com/v1", "--api-key-env", "TEST_KEY"]
        result = CliRunner().invoke(app, [*arguments, "--no-share-with-core", "--no-check"])
        assert result.exit_code == 0, result.output
        active = paths.active_revision("gateway")
        assert active is not None
        return active

    running = configure("key-0")
    # The Gateway service was registered with this revision, as `pc up` does.
    adapter.artifact_path.parent.mkdir(parents=True)
    adapter.artifact_path.write_bytes(adapter.render(_definition(tmp_path, running, _fake_gateway(tmp_path))))

    for number in range(1, 7):
        configure(f"key-{number}")

    assert running.is_file()
    # Ordinary backups are still limited.
    assert len(list((tmp_path / "config" / "revisions").glob("gateway-*.env"))) <= 5
