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

"""Native real-Server harness rejects contract drift and unverified probe output."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def real_server():
    specification = importlib.util.spec_from_file_location("desktop_real_server", ROOT / "desktop/tests/real_server.py")
    assert specification is not None and specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


@pytest.fixture
def desktop(tmp_path: Path) -> Path:
    desktop = tmp_path / "desktop"
    (desktop / ".artifacts/server-wheel").mkdir(parents=True)
    (desktop / ".artifacts/server-wheel/powercontext-fixture.whl").write_bytes(b"synthetic fixture artifact")
    (tmp_path / "openapi").mkdir()
    contract = tmp_path / "openapi/powercontext.yaml"
    contract.write_bytes(b"openapi: 3.0.3\n# Synthetic current contract\n")
    transport = desktop / "src-tauri/src/transport"
    transport.mkdir(parents=True)
    (transport / "operations.json").write_text(
        json.dumps({
            "contractSha256": hashlib.sha256(contract.read_bytes()).hexdigest(),
            "operations": {"remember_memory": {"method": "POST", "path": "/v1/memory/remember"}},
        }),
        encoding="utf-8",
    )
    return desktop


def test_real_server_harness_verifies_wheel_and_contract_digest(desktop: Path, real_server) -> None:
    wheel, wheel_bytes, wheel_sha256, contract_sha256 = real_server.verify_contract_and_wheel(desktop)
    assert wheel.name == "powercontext-fixture.whl"
    assert wheel_bytes == b"synthetic fixture artifact"
    assert wheel_sha256 == hashlib.sha256(b"synthetic fixture artifact").hexdigest()
    assert contract_sha256 == hashlib.sha256(b"openapi: 3.0.3\n# Synthetic current contract\n").hexdigest()


def test_real_server_harness_rejects_stale_generated_contract(desktop: Path, real_server) -> None:
    (desktop.parent / "openapi/powercontext.yaml").write_bytes(b"changed contract")
    with pytest.raises(real_server.HarnessFailure, match="generated_contract_drift"):
        real_server.verify_contract_and_wheel(desktop)


def test_real_server_probe_requires_discovery_source_and_scoped_authorization(real_server) -> None:
    old_probe = {"result": "passed", "performance": {"samples": []}}
    with pytest.raises(real_server.HarnessFailure, match="native_probe_compatibility_source"):
        real_server.probe_measurement(json.dumps(old_probe))
    discovered_probe = {
        **old_probe,
        "compatibilitySource": "server discovery",
    }
    assert real_server.probe_measurement(json.dumps(discovered_probe)) == {"samples": []}
    with pytest.raises(real_server.HarnessFailure, match="scoped_authorization_probe_required"):
        real_server.probe_measurement(json.dumps(discovered_probe), require_scoped_authorization=True)
    discovered_probe["scopedAuthorizationWithoutObservation"] = True
    assert real_server.probe_measurement(json.dumps(discovered_probe), require_scoped_authorization=True) == {
        "samples": []
    }


def test_fixture_server_rejects_wheel_without_server_package(tmp_path: Path) -> None:
    config = tmp_path / "server.json"
    config.write_text(json.dumps({"wheel_root": str(tmp_path)}), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-I", str(ROOT / "desktop/tests/real_server.py"), "--serve", str(config)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "Desktop isolated fixture failed (server_package_missing_from_wheel)" in result.stderr
