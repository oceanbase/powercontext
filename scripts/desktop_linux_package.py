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

"""Verify the Ubuntu Desktop Debian package boundary and write build evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, cast

PACKAGE_NAME = "power-context-desktop"
PACKAGE_ARCHITECTURE = "amd64"
REQUIRED_DEPENDENCIES = frozenset({
    "libgtk-3-0",
    "libwebkit2gtk-4.1-0",
    "libayatana-appindicator3-1",
    "librsvg2-2",
})
EXECUTABLE_PATH = "usr/bin/powercontext-desktop"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def parse_control(raw: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    current: str | None = None
    for line in raw.splitlines():
        if line.startswith((" ", "\t")):
            require(current is not None, "Debian control continuation has no field")
            fields[cast(str, current)] += "\n" + line[1:]
            continue
        if not line:
            continue
        key, separator, value = line.partition(":")
        require(bool(separator) and bool(key) and bool(value), f"malformed Debian control field: {line!r}")
        current = key
        fields[key] = value.lstrip()
    return fields


def dependency_names(value: str) -> set[str]:
    names: set[str] = set()
    for item in value.split(","):
        alternative = item.split("|")[0].strip()
        name = alternative.split("(", 1)[0].strip()
        if name:
            names.add(name)
    return names


def package_metadata(control: dict[str, str], contents: set[str], expected_version: str | None) -> dict[str, Any]:
    require(control.get("Package") == PACKAGE_NAME, "Debian package has an unexpected product identity")
    require(control.get("Architecture") == PACKAGE_ARCHITECTURE, "Debian package must target amd64")
    require(control.get("Section") == "utils", "Debian package must use the utils section")
    require(control.get("Priority") == "optional", "Debian package must use optional priority")
    require(control.get("Description", "").startswith("PowerContext Desktop"), "missing product description")
    if expected_version is not None:
        require(control.get("Version") == expected_version, "Debian package version does not match the build input")
    dependencies = dependency_names(control.get("Depends", ""))
    missing = REQUIRED_DEPENDENCIES - dependencies
    require(not missing, f"Debian package is missing runtime dependencies: {sorted(missing)}")
    require(EXECUTABLE_PATH in contents, "Debian package is missing the PowerContext Desktop executable")
    desktop_entries = {
        path for path in contents if path.startswith("usr/share/applications/") and path.endswith(".desktop")
    }
    require(len(desktop_entries) == 1, "Debian package must contain one desktop entry")
    icons = {path for path in contents if path.startswith("usr/share/icons/hicolor/") and "/apps/" in path}
    require(bool(icons), "Debian package is missing its hicolor application icon")
    require(
        not any(path.startswith("etc/systemd/") for path in contents),
        "Desktop package must not install a system unit",
    )
    return {
        "package": control["Package"],
        "version": control["Version"],
        "architecture": control["Architecture"],
        "depends": sorted(dependencies),
        "desktop_entry": sorted(desktop_entries),
        "icons": sorted(icons),
        "executable": EXECUTABLE_PATH,
    }


def dpkg_deb(package: Path, *arguments: str) -> str:
    result = subprocess.run(  # noqa: S603 - executable and arguments are fixed below
        ["dpkg-deb", *arguments, str(package)],  # noqa: S607 - dpkg-deb is the fixed system package tool
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def package_contents(raw: str) -> set[str]:
    """Return normalized non-directory paths from ``dpkg-deb --contents``."""
    contents: set[str] = set()
    for line in raw.splitlines():
        if not line.strip():
            continue
        columns = line.split(maxsplit=5)
        require(len(columns) == 6, f"malformed Debian contents line: {line!r}")
        if columns[0].startswith("d"):
            continue
        contents.add(columns[5].removeprefix("./"))
    return contents


def verify(package: Path, output: Path | None = None, expected_version: str | None = None) -> dict[str, Any]:
    require(package.is_file() and not package.is_symlink(), "Debian package must be a regular file")
    control = parse_control(dpkg_deb(package, "--field"))
    contents = package_contents(dpkg_deb(package, "--contents"))
    metadata = package_metadata(control, contents, expected_version)
    with package.open("rb") as stream:
        package_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    evidence = {
        "format_version": 1,
        "status": "debian_package_contract_passed",
        "package": metadata,
        "package_file": package.name,
        "package_size": package.stat().st_size,
        "package_sha256": package_sha256,
        "content_file_count": len(contents),
    }
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(evidence, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return evidence


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--version")
    args = parser.parse_args()
    try:
        evidence = verify(args.package, args.output, args.version)
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        parser.exit(1, f"Debian package rejected: {error}\n")
    print(json.dumps(evidence, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
