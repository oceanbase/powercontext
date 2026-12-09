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

"""Test the static Linux Debian package contract used by the optional build."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from desktop_linux_package import (
    EXECUTABLE_PATH,
    REQUIRED_DEPENDENCIES,
    dependency_names,
    package_contents,
    package_metadata,
)

ROOT = Path(__file__).resolve().parents[1]


def control(**overrides: str) -> dict[str, str]:
    value = {
        "Package": "power-context-desktop",
        "Version": "0.1.0",
        "Architecture": "amd64",
        "Section": "utils",
        "Priority": "optional",
        "Depends": ", ".join(sorted(REQUIRED_DEPENDENCIES)),
        "Description": "PowerContext Desktop\n A desktop control center",
    }
    value.update(overrides)
    return value


def contents() -> set[str]:
    return {
        EXECUTABLE_PATH,
        "usr/share/applications/com.powercontext.desktop.desktop",
        "usr/share/icons/hicolor/128x128/apps/com.powercontext.desktop.png",
    }


def test_linux_bundle_config_declares_normal_product_and_runtime_contract() -> None:
    config = json.loads((ROOT / "desktop/src-tauri/tauri.linux.conf.json").read_bytes())
    assert config["productName"] == "PowerContext Desktop"
    assert config["identifier"] == "com.powercontext.desktop"
    assert config["bundle"]["targets"] == ["deb"]
    assert set(config["bundle"]["linux"]["deb"]["depends"]) == REQUIRED_DEPENDENCIES
    assert config["bundle"]["linux"]["deb"]["section"] == "utils"
    assert config["bundle"]["linux"]["deb"]["priority"] == "optional"


def test_dependency_names_ignore_versions_and_alternatives() -> None:
    assert dependency_names("libgtk-3-0 (>= 3.24), libfoo | libbar, libssl3") == {
        "libgtk-3-0",
        "libfoo",
        "libssl3",
    }


def test_package_contents_normalizes_dpkg_prefix_and_ignores_directories() -> None:
    raw = "\n".join([
        "drwxr-xr-x root/root 0 2026-11-30 06:08 ./",
        "drwxr-xr-x root/root 0 2026-11-30 06:08 ./usr/bin/",
        "-rwxr-xr-x root/root 17 2026-11-30 06:08 ./usr/bin/powercontext-desktop",
        "-rw-r--r-- root/root 12 2026-11-30 06:08 ./usr/share/applications/PowerContext.desktop",
    ])
    assert package_contents(raw) == {
        "usr/bin/powercontext-desktop",
        "usr/share/applications/PowerContext.desktop",
    }


def test_linux_package_metadata_accepts_the_normal_amd64_contract() -> None:
    metadata = package_metadata(control(), contents(), "0.1.0")
    assert metadata["package"] == "power-context-desktop"
    assert metadata["architecture"] == "amd64"
    assert metadata["executable"] == EXECUTABLE_PATH
    assert len(metadata["desktop_entry"]) == 1


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("Package", "power-context-desktop-preview", "product identity"),
        ("Architecture", "arm64", "amd64"),
        ("Depends", "libgtk-3-0", "runtime dependencies"),
    ],
)
def test_linux_package_metadata_rejects_invalid_identity_or_dependencies(field: str, value: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        package_metadata(control(**{field: value}), contents(), "0.1.0")


def test_linux_package_metadata_rejects_system_units() -> None:
    with pytest.raises(ValueError, match="system unit"):
        package_metadata(control(), contents() | {"etc/systemd/system/powercontext.service"}, "0.1.0")
