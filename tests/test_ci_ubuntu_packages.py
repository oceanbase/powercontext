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

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "ci_ubuntu_packages.py"


@pytest.fixture
def installer():
    assert SCRIPT.is_file(), "Shared Ubuntu dependency installer is not implemented"
    spec = importlib.util.spec_from_file_location("ci_ubuntu_packages", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def apt_environment(tmp_path, monkeypatch):
    apt = tmp_path / "apt"
    (apt / "sources.list.d").mkdir(parents=True)
    (apt / "apt.conf.d").mkdir()
    (apt / "sources.list.d/ubuntu.sources").write_text(
        "# Keep distribution and signing policy unchanged.\n"
        "Types: deb\n"
        "URIs: http://archive.ubuntu.com/ubuntu/\n"
        "Suites: noble noble-updates noble-backports\n"
        "Components: main universe restricted multiverse\n"
        "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n\n"
        "Types: deb\n"
        "URIs: http://security.ubuntu.com/ubuntu\n"
        "Suites: noble-security\n"
        "Components: main universe\n"
        "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"
    )
    (apt / "sources.list.d/unrelated.list").write_text(
        "deb [signed-by=/usr/share/keyrings/vendor.gpg] https://packages.example.org/apt stable main\n"
    )
    (apt / "apt.conf.d/20vendor-proxy").write_text('Acquire::https::Proxy "http://proxy.example.org:7890";\n')
    commands = tmp_path / "bin"
    commands.mkdir()
    fake_apt = commands / "apt-get"
    fake_apt.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "root = Path(os.environ['TEST_APT_ROOT'])\n"
        "sources = {str(p.relative_to(root)): p.read_text() for p in root.rglob('*') "
        "if p.is_file() and (p.suffix in {'.sources', '.list'} or p.name == 'sources.list')}\n"
        "proxy = root / 'apt.conf.d/99powercontext-ci-cache'\n"
        "record = {'args': sys.argv[1:], 'sources': sources, 'proxy': proxy.read_text() if proxy.exists() else None}\n"
        "with open(os.environ['TEST_APT_LOG'], 'a') as log:\n"
        "    log.write(json.dumps(record) + '\\n')\n"
        "text = '\\n'.join(sources.values())\n"
        "mirrored = 'cache.example.org' in text or 'mirrors.aliyun.com' in text\n"
        "failed = os.environ.get('TEST_FAIL_APT') == 'all' or "
        "(mirrored and os.environ.get('TEST_FAIL_APT') == 'mirror')\n"
        "raise SystemExit(100 if failed else 0)\n"
    )
    fake_apt.chmod(0o755)
    log = tmp_path / "apt.jsonl"
    monkeypatch.setenv("PATH", str(commands) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("TEST_APT_ROOT", str(apt))
    monkeypatch.setenv("TEST_APT_LOG", str(log))
    return apt, log


def snapshot(directory):
    return {str(p.relative_to(directory)): p.read_bytes() for p in directory.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    ("endpoint", "archive", "security", "direct_host"),
    [
        (
            "http://cache.example.org:8080/",
            "http://cache.example.org:8080/ubuntu/",
            "http://cache.example.org:8080/ubuntu-security/",
            "cache.example.org",
        ),
        (
            "",
            "https://mirrors.aliyun.com/ubuntu/",
            "https://mirrors.aliyun.com/ubuntu/",
            "mirrors.aliyun.com",
        ),
    ],
)
def test_installer_routes_only_ubuntu_and_preserves_distribution_signatures_and_versions(
    installer, apt_environment, endpoint, archive, security, direct_host
):
    apt, log = apt_environment
    before = snapshot(apt)

    assert installer.install_packages(["cmake", "libssl-dev=3.0.13"], apt, endpoint) == 0

    records = [json.loads(line) for line in log.read_text().splitlines()]
    installed = next(record for record in records if "install" in record["args"])
    ubuntu = installed["sources"]["sources.list.d/ubuntu.sources"]
    assert f"URIs: {archive}\n" in ubuntu
    assert f"URIs: {security}\n" in ubuntu
    assert "Suites: noble noble-updates noble-backports\n" in ubuntu
    assert "Suites: noble-security\n" in ubuntu
    assert "Components: main universe restricted multiverse\n" in ubuntu
    assert "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n" in ubuntu
    assert installed["sources"]["sources.list.d/unrelated.list"].encode() == before["sources.list.d/unrelated.list"]
    assert f'Acquire::http::Proxy::{direct_host} "DIRECT";' in installed["proxy"]
    assert f'Acquire::https::Proxy::{direct_host} "DIRECT";' in installed["proxy"]
    assert installed["args"][-2:] == ["cmake", "libssl-dev=3.0.13"]
    assert snapshot(apt) == before


def test_mirror_failure_installs_from_original_sources_and_preserves_existing_configuration(
    installer, apt_environment, monkeypatch
):
    apt, log = apt_environment
    owned_proxy = apt / "apt.conf.d/99powercontext-ci-cache"
    owned_proxy.write_text('Acquire::https::Proxy::existing.example.org "DIRECT";\n')
    before = snapshot(apt)
    monkeypatch.setenv("TEST_FAIL_APT", "mirror")

    assert installer.install_packages(["cmake"], apt, "http://cache.example.org:8080") == 0

    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert "http://cache.example.org:8080/ubuntu/" in records[0]["sources"]["sources.list.d/ubuntu.sources"]
    installed = next(record for record in records if "install" in record["args"])
    assert installed["sources"]["sources.list.d/ubuntu.sources"].encode() == before["sources.list.d/ubuntu.sources"]
    assert installed["proxy"].encode() == before["apt.conf.d/99powercontext-ci-cache"]
    assert snapshot(apt) == before


def test_repeated_installs_keep_the_same_official_fallback(installer, apt_environment, monkeypatch):
    apt, log = apt_environment
    before = snapshot(apt)
    assert installer.install_packages(["cmake"], apt, "http://cache.example.org:8080") == 0
    monkeypatch.setenv("TEST_FAIL_APT", "mirror")

    assert installer.install_packages(["pkg-config"], apt, "http://cache.example.org:8080") == 0

    last = json.loads(log.read_text().splitlines()[-1])
    assert "install" in last["args"]
    assert "pkg-config" in last["args"]
    assert "http://archive.ubuntu.com/ubuntu/" in last["sources"]["sources.list.d/ubuntu.sources"]
    assert snapshot(apt) == before


def test_both_sources_failing_is_not_hidden(installer, apt_environment, monkeypatch):
    apt, _ = apt_environment
    before = snapshot(apt)
    monkeypatch.setenv("TEST_FAIL_APT", "all")

    assert installer.install_packages(["cmake"], apt, "http://cache.example.org:8080") == 100
    assert snapshot(apt) == before


def test_playwright_dependencies_use_the_shared_cache_and_original_source_fallback(
    installer, apt_environment, tmp_path, monkeypatch
):
    apt, log = apt_environment
    before = snapshot(apt)
    playwright = tmp_path / "playwright"
    playwright.mkdir()
    (playwright / "__init__.py").touch()
    (playwright / "__main__.py").write_text(
        "import os, sys\n"
        "assert sys.argv[1:] == ['install-deps', 'chromium']\n"
        "os.execvp('apt-get', ['apt-get', 'install', 'chromium-system-dependencies'])\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("TEST_FAIL_APT", "mirror")

    assert installer.install_playwright_dependencies(Path(sys.executable), apt, "http://cache.example.org:8080") == 0

    mirrored, restored = [json.loads(line) for line in log.read_text().splitlines()]
    ubuntu_sources = "sources.list.d/ubuntu.sources"
    assert "http://cache.example.org:8080/ubuntu/" in mirrored["sources"][ubuntu_sources]
    assert "http://cache.example.org:8080/ubuntu-security/" in mirrored["sources"][ubuntu_sources]
    assert restored["sources"][ubuntu_sources].encode() == before[ubuntu_sources]
    assert snapshot(apt) == before


def test_legacy_ubuntu_list_and_regional_archive_are_supported(installer, apt_environment):
    apt, log = apt_environment
    (apt / "sources.list.d/ubuntu.sources").unlink()
    (apt / "sources.list").write_text(
        "# http://archive.ubuntu.com/ubuntu/ is a comment.\n"
        "deb [arch=amd64 signed-by=/usr/share/keyrings/ubuntu.gpg] "
        "http://azure.archive.ubuntu.com/ubuntu/ jammy main universe\n"
        "deb-src http://security.ubuntu.com/ubuntu jammy-security main\n"
    )
    before = snapshot(apt)

    assert installer.install_packages(["cmake"], apt, "http://cache.example.org:8080") == 0

    actual = json.loads(log.read_text().splitlines()[-1])["sources"]["sources.list"]
    assert "# http://archive.ubuntu.com/ubuntu/ is a comment." in actual
    assert "http://cache.example.org:8080/ubuntu/ jammy main universe" in actual
    assert "http://cache.example.org:8080/ubuntu-security/ jammy-security main" in actual
    assert "signed-by=/usr/share/keyrings/ubuntu.gpg" in actual
    assert snapshot(apt) == before
