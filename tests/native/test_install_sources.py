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

"""Installer source acceptance with real uv and a loopback package index."""

from __future__ import annotations

import csv
import functools
import hashlib
import http.server
import io
import os
import platform
import shutil
import ssl
import subprocess
import sys
import tarfile
import urllib.parse
import zipfile
from pathlib import Path
from threading import Event, Thread
from typing import ClassVar

import pytest

ROOT = Path(__file__).resolve().parents[2]
BASH = shutil.which("bash")
UV = os.environ.get("POWERCONTEXT_INSTALL_UV") or shutil.which("uv")
pytestmark = pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"} or not UV or not BASH,
    reason="requires Linux or macOS, Bash, and real uv",
)


@functools.cache
def build_wheel(version: str) -> bytes:
    data = io.BytesIO()
    metadata = f"powercontext-{version}.dist-info"
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(
            "fixture_cli.py",
            "from importlib.metadata import version\ndef main():\n    print(version('powercontext'))\n",
        )
        archive.writestr(
            f"{metadata}/METADATA",
            f"Metadata-Version: 2.1\nName: powercontext\nVersion: {version}\nProvides-Extra: cli\nProvides-Extra: server\n",
        )
        archive.writestr(f"{metadata}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(f"{metadata}/entry_points.txt", "[console_scripts]\npowercontext = fixture_cli:main\n")
        record = io.StringIO()
        writer = csv.writer(record)
        writer.writerows((name, "", "") for name in archive.namelist())
        writer.writerow((f"{metadata}/RECORD", "", ""))
        archive.writestr(f"{metadata}/RECORD", record.getvalue())
    return data.getvalue()


@pytest.fixture(scope="module")
def tls_certificate(tmp_path_factory: pytest.TempPathFactory):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("HTTPS download acceptance requires openssl")
    tmp_path = tmp_path_factory.mktemp("install-sources-tls")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    config = tmp_path / "openssl.cnf"
    config.write_text(
        "[req]\n"
        "distinguished_name = subject\n"
        "x509_extensions = server\n"
        "[subject]\n"
        "[server]\n"
        "subjectAltName = DNS:localhost\n"
        "basicConstraints = critical,CA:FALSE\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-config",
            str(config),
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


@pytest.fixture
def installation(tmp_path, tls_certificate):  # noqa: C901 - one fixture owns the server and subprocess environment
    assert BASH
    bash_command: str = BASH
    wheels = {version: build_wheel(version) for version in ("1.0.0", "1.1.0", "1.2.0rc1")}

    class Index(http.server.BaseHTTPRequestHandler):
        base_url: ClassVar[str]
        mirror_status = 200
        mirror_versions: ClassVar[list[str]] = ["1.0.0", "1.1.0", "1.2.0rc1"]
        requests: ClassVar[list[str]] = []
        gateway_files: ClassVar[dict[str, bytes]] = {}

        # Keep this controlled fixture compatible with standalone Python 3.11.
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            self.requests.append(self.path)
            path = urllib.parse.unquote(self.path)
            if path.startswith("/cn/") and self.mirror_status != 200:
                self.send_error(self.mirror_status)
                return
            if path.endswith("/powercontext/"):
                versions = self.mirror_versions if path.startswith("/cn/") else list(wheels)
                source = path.split("/")[1]
                links = []
                for version in versions:
                    name = f"powercontext-{version}-py3-none-any.whl"
                    # Valid URL encoding and opaque anchor text reproduce the filename-probe defect.
                    href = f"/{source}/files/{name}".replace(".", "%2E")
                    digest = hashlib.sha256(wheels[version]).hexdigest()
                    links.append(f'<a href="{href}#sha256={digest}">download</a>')
                payload = ("<!doctype html>" + "\n".join(links)).encode()
                content_type = "text/html"
            elif path in self.gateway_files:
                payload = self.gateway_files[path]
                content_type = "application/octet-stream"
            elif path.endswith(".whl"):
                payload = wheels[path.rsplit("/", 1)[-1].split("-")[1]]
                content_type = "application/octet-stream"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Index)
    cert, key = tls_certificate
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"https://localhost:{server.server_port}"
    Index.base_url = base
    utilities = tmp_path / "utilities"
    utilities.mkdir()
    # Translate only distribution endpoints to fixtures; run the real downloader and uv.
    mappings = {
        "https://pypi.tuna.tsinghua.edu.cn/simple": base + "/cn/simple",
        "https://pypi.org/simple": base + "/global/simple",
        "https://explicit.invalid/simple": base + "/cn/simple",
        "https://github.com/oceanbase/powercontext/releases/download": base + "/github",
        "https://gateway-mirror.invalid/powercontext": base + "/mirror",
    }
    for name, executable in (("uv", UV), ("curl", shutil.which("curl"))):
        assert executable
        wrapper = utilities / name
        wrapper.write_text(
            f"#!{sys.executable}\nimport os, sys\nmapping={mappings!r}\n"
            "args=[mapping.get(value, value) for value in sys.argv[1:]]\n"
            "args=[next((target + value[len(source):] for source,target in mapping.items() "
            "if value.startswith(source)), value) for value in args]\n"
            "for key in ('UV_DEFAULT_INDEX','UV_INDEX','UV_INDEX_URL'):\n"
            "    if key in os.environ: os.environ[key]=mapping.get(os.environ[key],os.environ[key])\n"
            f"os.execv({executable!r}, [{executable!r}, *args])\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    env = {
        "PATH": str(utilities) + os.pathsep + os.environ["PATH"],
        "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path),
        "LANG": "C.UTF-8",
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_CONFIG_DIRS": str(tmp_path / "system-config"),
        "UV_TOOL_DIR": str(tmp_path / "tools"),
        "UV_TOOL_BIN_DIR": str(tmp_path / "bin"),
        "UV_CACHE_DIR": str(tmp_path / "cache"),
        "UV_PYTHON_INSTALL_DIR": str(tmp_path / "python"),
        "UV_HTTP_RETRIES": "0",
        "NO_PROXY": "localhost,127.0.0.1",
        "CURL_CA_BUNDLE": str(cert),
        "SSL_CERT_FILE": str(cert),
        "UV_NATIVE_TLS": "true",
    }
    Path(env["HOME"]).mkdir()

    def install(*arguments, success=True, extra=None):
        completed = subprocess.run(
            [bash_command, str(ROOT / "website/public/install.sh"), "--no-hosts", *arguments],
            cwd=tmp_path,
            env=env | (extra or {}),
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert (completed.returncode == 0) == success, completed.stdout + completed.stderr
        return completed.stdout + completed.stderr

    def version():
        return subprocess.check_output([str(tmp_path / "bin/powercontext"), "--version"], env=env, text=True).strip()

    try:
        yield install, version, Index, env
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


@pytest.mark.parametrize("region", ["global", "cn"])
def test_encoded_release_installs_through_public_script(installation, region):
    install, version, _index, _env = installation
    output = install("--region", region, "--version", "1.0.0")
    assert version() == "1.0.0"
    assert "Runtime installed: 1.0.0" in output


@pytest.mark.parametrize("region", ["global", "cn"])
def test_latest_stable_and_explicit_prerelease(installation, region):
    install, version, _index, _env = installation
    install("--region", region)
    assert version() == "1.1.0"
    install("--region", region, "--version", "1.2.0rc1")
    assert version() == "1.2.0rc1"
    install("--region", region)
    assert version() == "1.1.0"


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("uv.toml", 'resolution = "lowest-direct"\n'),
        ("pyproject.toml", '[tool.uv]\nresolution = "lowest-direct"\n'),
    ],
)
@pytest.mark.parametrize("explicit_project", [False, True])
def test_latest_ignores_calling_project_configuration(installation, filename, content, explicit_project):
    install, version, _index, env = installation
    project = Path(env["HOME"]).parent
    config = project / filename
    config.write_text(content, encoding="utf-8")

    install("--region", "global", extra={"UV_PROJECT": str(project)} if explicit_project else {})

    assert version() == "1.1.0"
    assert config.read_text(encoding="utf-8") == content


@pytest.mark.parametrize("configuration", ["user", "explicit"])
def test_latest_ignores_pip_resolution(installation, configuration):
    install, version, index, env = installation
    project = Path(env["HOME"]).parent
    config = Path(env["XDG_CONFIG_HOME"]) / "uv/uv.toml" if configuration == "user" else project / "selected.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        f'[[index]]\nurl = "{index.base_url}/global/simple"\ndefault = true\n\n[pip]\nresolution = "lowest-direct"\n',
        encoding="utf-8",
    )

    install("--region", "global", extra={"UV_CONFIG_FILE": config.name} if configuration == "explicit" else {})

    assert version() == "1.1.0"


@pytest.mark.parametrize("configuration", ["user", "explicit"])
@pytest.mark.parametrize("generate_hashes", [False, True])
def test_latest_preserves_configured_index_over_project_index(installation, configuration, generate_hashes):
    install, version, index, env = installation
    project = Path(env["HOME"]).parent
    (project / "uv.toml").write_text(
        f'[[index]]\nurl = "{index.base_url}/global/simple"\ndefault = true\n', encoding="utf-8"
    )
    index.mirror_versions = ["1.0.0"]
    config = Path(env["XDG_CONFIG_HOME"]) / "uv/uv.toml" if configuration == "user" else project / "selected.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    content = f'[[index]]\nurl = "{index.base_url}/cn/simple"\ndefault = true\n'
    if generate_hashes:
        content += "\n[pip]\ngenerate-hashes = true\n"
    config.write_text(content, encoding="utf-8")

    install("--region", "global", extra={"UV_CONFIG_FILE": config.name} if configuration == "explicit" else {})

    assert version() == "1.0.0"
    assert not any(path.startswith("/global/") for path in index.requests)
    assert config.read_text(encoding="utf-8") == content


def test_latest_without_a_stable_release_preserves_installed_prerelease(installation):
    install, version, index, _env = installation
    install("--region", "cn", "--version", "1.2.0rc1")
    index.mirror_versions = ["1.2.0rc1"]

    output = install("--region", "cn", success=False)

    assert "Could not select the latest stable PowerContext release" in output
    assert version() == "1.2.0rc1"


def test_unavailable_automatic_mirror_falls_back_before_tool_install(installation):
    install, version, index, _env = installation
    index.mirror_status = 503
    output = install("--region", "cn", "--version", "1.0.0")
    assert version() == "1.0.0"
    assert "Automatic package mirror unavailable; using PyPI." in output
    assert any(path.startswith("/global/") for path in index.requests)


def test_reachable_stale_mirror_preserves_request_and_installed_runtime(installation):
    install, version, index, _env = installation
    install("--region", "global", "--version", "1.1.0")
    index.requests.clear()
    index.mirror_versions = ["1.0.0"]
    output = install("--region", "cn", "--version", "1.2.0rc1", success=False)
    assert "Installation failed" in output
    assert version() == "1.1.0"
    assert not any(path.startswith("/global/") for path in index.requests)


def test_explicit_failed_index_has_no_automatic_fallback(installation):
    install, _version, index, _env = installation
    index.mirror_status = 403
    install("--region", "cn", "--index-url", "https://explicit.invalid/simple", "--version", "1.0.0", success=False)
    assert not any(path.startswith("/global/") for path in index.requests)


def test_unrelated_config_preserved_and_region_does_not_override_index(installation):
    install, version, index, env = installation
    config = Path(env["XDG_CONFIG_HOME"]) / "uv/uv.toml"
    config.parent.mkdir(parents=True)
    config.write_text("compile-bytecode = false\n", encoding="utf-8")
    original = config.read_bytes()
    # Existing uv settings provide the local source while conservative suppression preserves config.
    output = install("--region", "cn", "--version", "1.0.0", extra={"UV_DEFAULT_INDEX": "https://pypi.org/simple"})
    assert version() == "1.0.0"
    assert "Using existing uv configuration" in output
    assert config.read_bytes() == original
    assert not any(path.startswith("/cn/") for path in index.requests)


GATEWAY_ARCH = "aarch64" if platform.machine() in {"aarch64", "arm64"} else "x86_64"
GATEWAY_TARGET = f"{GATEWAY_ARCH}-{'apple-darwin' if sys.platform == 'darwin' else 'unknown-linux-gnu'}"


def publish_gateway(
    index,
    directory: str,
    version: str,
    *,
    reported: str | None = None,
    corrupt: bool = False,
    script: str | None = None,
) -> None:
    """Serve a release-shaped Gateway archive whose executable reports its identity."""
    line = reported or f"pc-gateway {version} ({'0' * 40}; {GATEWAY_TARGET})"
    executable = script or f"#!/bin/sh\nprintf '%s\\n' '{line}'\n"
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as packaged:
        for name, content, mode in (
            ("LICENSE", b"license\n", 0o644),
            ("README.md", b"readme\n", 0o644),
            ("manifest.json", b"{}\n", 0o644),
            ("pc-gateway", executable.encode(), 0o755),
        ):
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(content), mode
            packaged.addfile(member, io.BytesIO(content))
    name = f"powercontext-gateway-{version}-{GATEWAY_TARGET}.tar.gz"
    payload = archive.getvalue()
    digest = hashlib.sha256(b"other" if corrupt else payload).hexdigest()
    index.gateway_files[f"/{directory}/{name}"] = payload
    index.gateway_files[f"/{directory}/{name}.sha256"] = f"{digest}  {name}\n".encode()


@pytest.mark.parametrize(
    ("directory", "extra"),
    [
        ("github/powercontext-v1.1.0", {}),
        ("mirror", {"POWERCONTEXT_GATEWAY_DOWNLOAD_URL": "https://gateway-mirror.invalid/powercontext/"}),
    ],
)
def test_gateway_matches_the_installed_release(installation, directory, extra):
    install, version, index, env = installation
    publish_gateway(index, directory, "1.1.0")

    output = install("--region", "global", "--gateway", extra=extra)

    assert version() == "1.1.0"
    gateway = Path(env["UV_TOOL_BIN_DIR"]) / "pc-gateway"
    assert subprocess.check_output([str(gateway), "--version"], text=True).startswith("pc-gateway 1.1.0 (")
    assert "Configure and start pc-gateway" in output


@pytest.mark.parametrize(
    ("script", "diagnostic"),
    [
        (
            "#!/bin/sh\nprintf '%s\\n' 'gateway-secret=do-not-print' >&2\nexit 42\n",
            "Downloaded Gateway does not run on this system (exit status 42).",
        ),
        (
            "#!/bin/sh\nprintf '%s\\n' 'gateway-secret=do-not-print' >&2\nkill -TERM $$\n",
            "Downloaded Gateway does not run on this system "
            "(exit status 143; possible signal 15: TERM via 128+signal convention).",
        ),
        (
            "#!/bin/sh\nprintf '%s\\n' 'gateway-secret=do-not-print' >&2\nexit 143\n",
            "Downloaded Gateway does not run on this system "
            "(exit status 143; possible signal 15: TERM via 128+signal convention).",
        ),
        (
            "#!/bin/sh\nprintf '%s\\n' 'gateway-secret=do-not-print'\nexit 0\n",
            "Downloaded Gateway reports a different release.",
        ),
    ],
)
def test_gateway_version_failure_reports_safe_diagnostics(installation, script, diagnostic):
    install, version, index, env = installation
    publish_gateway(index, "github/powercontext-v1.1.0", "1.1.0", script=script)

    output = install("--region", "global", "--version", "1.1.0", "--gateway", success=False)

    assert diagnostic in output
    assert "gateway-secret=do-not-print" not in output
    assert version() == "1.1.0"
    assert not (Path(env["UV_TOOL_BIN_DIR"]) / "pc-gateway").exists()


@pytest.mark.parametrize(
    ("published", "message"),
    [
        ({"corrupt": True}, "checksum verification failed"),
        ({"reported": f"pc-gateway 1.0.0 ({'0' * 40}; {GATEWAY_TARGET})"}, "reports a different release"),
        (None, "Could not download the Gateway archive"),
    ],
)
def test_unverified_gateway_is_not_installed(installation, published, message):
    install, version, index, env = installation
    if published is not None:
        publish_gateway(index, "github/powercontext-v1.1.0", "1.1.0", **published)

    output = install("--region", "global", "--version", "1.1.0", "--gateway", success=False)

    assert message in output
    assert "Runtime installed, but Gateway installation did not complete" in output
    assert version() == "1.1.0"
    assert not (Path(env["UV_TOOL_BIN_DIR"]) / "pc-gateway").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="glibc diagnostics are Linux-specific")
@pytest.mark.parametrize(
    ("arguments", "libc", "message"),
    [
        (("--profile", "client"), "glibc 2.39", "--gateway requires --profile local"),
        ((), "glibc 2.17", "requires glibc 2.28 or later (found 2.17)"),
        ((), "", "musl systems such as Alpine are not supported"),
    ],
)
def test_unsupported_gateway_request_changes_nothing(installation, tmp_path, arguments, libc, message):
    install, _version, index, env = installation
    getconf = tmp_path / "utilities/getconf"
    getconf.write_text(f"#!/bin/sh\n[ -n '{libc}' ] || exit 1\necho '{libc}'\n", encoding="utf-8")
    getconf.chmod(0o755)

    output = install("--region", "global", *arguments, "--gateway", success=False)

    assert message in output
    assert not (Path(env["UV_TOOL_BIN_DIR"]) / "powercontext").exists()
    assert not index.requests


def bootstrap_utilities(tmp_path, downloader):
    if not shutil.which(downloader):
        pytest.skip(f"download acceptance requires {downloader}")
    utilities = tmp_path / "utilities"
    utilities.mkdir()
    for name in (downloader, "uname", "mktemp", "rm", "dirname", "cat", "sh", "readlink"):
        tool = shutil.which(name)
        assert tool
        (utilities / name).symlink_to(tool)
    return utilities


def bootstrap_download(
    tmp_path,
    tls_certificate,
    downloader="curl",
    route="direct",
    *,
    statuses=(200,),
    stall_first_tls=False,
    tls_disconnects=0,
):
    utilities = bootstrap_utilities(tmp_path, downloader)
    assert BASH
    requests = []
    responses = iter(statuses)
    release_handshake = Event()

    class Installer(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

        def do_GET(self):
            scheme = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
            requests.append((scheme, self.path))
            if self.path != "/direct":
                target = self.path.removeprefix("/")
                port = secure.server_port if target == "https" else plain.server_port
                self.send_response(302)
                self.send_header("Location", f"{target}://localhost:{port}/direct")
                self.end_headers()
                return
            # Stop before real installation; the marker proves the bootstrap executed the download.
            payload = b'#!/bin/sh\nprintf executed >> "$HOME/download-executed"\nexit 1\n'
            self.send_response(next(responses, statuses[-1]))
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    cert, key = tls_certificate
    plain = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Installer)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)

    class SecureServer(http.server.ThreadingHTTPServer):
        # server_close waits for request threads after the stalled handshake is released.
        daemon_threads = False
        handshake_stalled = False

        def finish_request(self, request, client_address):
            nonlocal tls_disconnects
            if tls_disconnects:
                tls_disconnects -= 1
                # Close after receiving the ClientHello, before sending a TLS response.
                request.recv(4096)
                return
            if stall_first_tls and not self.handshake_stalled:
                self.handshake_stalled = True
                # Leave TCP connected without answering TLS, while accepting the retry separately.
                release_handshake.wait()
                return
            with context.wrap_socket(request, server_side=True) as secured:
                super().finish_request(secured, client_address)

    secure = SecureServer(("127.0.0.1", 0), Installer)
    workers = [Thread(target=server.serve_forever, daemon=True) for server in (plain, secure)]
    wgetrc = tmp_path / "wgetrc"
    wgetrc.write_text(f"ca_certificate = {cert}\n", encoding="utf-8")
    for worker in workers:
        worker.start()
    try:
        completed = subprocess.run(
            [BASH, str(ROOT / "website/public/install.sh"), "--region", "global", "--no-hosts"],
            env={
                "PATH": str(utilities),
                "HOME": str(tmp_path),
                "TMPDIR": str(tmp_path),
                "UV_INSTALL_DIR": str(tmp_path / "bin"),
                "CURL_CA_BUNDLE": str(cert),
                "WGETRC": str(wgetrc),
                "SYSTEM_WGET2RC": str(wgetrc),
                "POWERCONTEXT_UV_INSTALLER_URL": f"https://localhost:{secure.server_port}/{route}",
                **({"POWERCONTEXT_INSTALL_CONNECT_TIMEOUT": "1"} if stall_first_tls else {}),
            },
            text=True,
            capture_output=True,
            timeout=90,
        )
        return completed, requests, (tmp_path / "download-executed").exists()
    finally:
        release_handshake.set()
        for server, worker in zip((plain, secure), workers, strict=True):
            server.shutdown()
            server.server_close()
            worker.join()


@pytest.mark.parametrize("downloader", ["curl", "wget"])
@pytest.mark.parametrize("route", ["direct", "https", "http"])
def test_bootstrap_download_transport(tmp_path, tls_certificate, downloader, route):
    completed, requests, executed = bootstrap_download(tmp_path, tls_certificate, downloader, route)
    output = completed.stdout + completed.stderr
    assert completed.returncode != 0, output
    expected_execution = route == "direct" or (route == "https" and downloader == "curl")
    assert executed == expected_execution, output
    assert all(scheme == "https" for scheme, _path in requests), requests
    if downloader == "wget" and route != "direct":
        assert "Install curl" in output


@pytest.mark.parametrize("failure", ["tls-timeout", "http-503"])
def test_bootstrap_recovers_after_transient_download_failure(tmp_path, tls_certificate, failure):
    completed, requests, executed = bootstrap_download(
        tmp_path,
        tls_certificate,
        statuses=(503, 200) if failure == "http-503" else (200,),
        stall_first_tls=failure == "tls-timeout",
    )
    output = completed.stdout + completed.stderr
    assert executed, output
    # The fixture installer deliberately exits after writing the execution marker.
    assert completed.returncode != 0, output
    assert "uv installation failed" in output
    assert ("curl: (28)" if failure == "tls-timeout" else "503") in output
    assert set(requests) == {("https", "/direct")}


@pytest.mark.parametrize("disconnects", [1, 2])
def test_uv_installer_retries_a_dropped_tls_handshake_once(tmp_path, tls_certificate, disconnects):
    completed, requests, executed = bootstrap_download(tmp_path, tls_certificate, tls_disconnects=disconnects)
    output = completed.stdout + completed.stderr
    assert "curl: (35)" in output
    assert completed.returncode != 0, output
    if disconnects == 1:
        assert executed, output
        assert (tmp_path / "download-executed").read_text() == "executed"
        assert requests == [("https", "/direct")]
        assert "uv installation failed" in output  # The fixture installer exits after writing the marker.
    else:
        assert not executed, output
        assert not requests
        assert "Could not download the uv installer" in output


@pytest.mark.parametrize("status", [404, 503])
def test_bootstrap_failed_download_does_not_execute_response(tmp_path, tls_certificate, status):
    completed, requests, executed = bootstrap_download(tmp_path, tls_certificate, statuses=(status,))
    output = completed.stdout + completed.stderr
    assert completed.returncode != 0, output
    assert "Could not download the uv installer" in output
    assert not executed, output
    assert set(requests) == {("https", "/direct")}
