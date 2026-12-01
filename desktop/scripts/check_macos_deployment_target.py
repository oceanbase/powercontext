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

"""Check the macOS deployment target of a built Tauri app without changing it."""

from __future__ import annotations

import argparse
import json
import plistlib
import re
import subprocess
import sys
from pathlib import Path

DESKTOP = Path(__file__).resolve().parents[1]


def macos_versions(build: str) -> list[str]:
    versions = []
    for command in re.split(r"^Load command \d+[ \t]*$", build, flags=re.MULTILINE)[1:]:
        fields = dict(re.findall(r"^[ \t]*(cmd|platform|minos|version)[ \t]+(\S+)[ \t]*$", command, re.MULTILINE))
        if fields.get("cmd") == "LC_BUILD_VERSION" and fields.get("platform", "").upper() == "MACOS":
            versions.append(fields["minos"])
        elif fields.get("cmd") == "LC_VERSION_MIN_MACOSX":
            versions.append(fields["version"])
    return versions


def version_parts(version: str) -> tuple[int, ...]:
    parts = tuple(int(part) for part in version.split("."))
    return parts + (0,) * (3 - len(parts))


def check_bundle(bundle: Path) -> None:
    config = json.loads((DESKTOP / "src-tauri/tauri.macos.conf.json").read_bytes())
    minimum = config["bundle"]["macOS"]["minimumSystemVersion"]
    contents = bundle / "Contents"
    info = plistlib.loads((contents / "Info.plist").read_bytes())
    declared_minimum = info.get("LSMinimumSystemVersion")
    if declared_minimum != minimum:
        message = f"{bundle.name} LSMinimumSystemVersion is {declared_minimum!r}, expected {minimum!r}"
        raise ValueError(message)

    executables = [
        path
        for path in sorted(contents.rglob("*"))
        if not path.is_symlink()
        and path.is_file()
        and path.stat().st_mode & 0o111
        and subprocess.check_output(["/usr/bin/file", "-b", path], text=True).startswith("Mach-O ")  # noqa: S603
    ]
    main_executable = contents / "MacOS" / info["CFBundleExecutable"]
    if main_executable not in executables:
        message = f"{main_executable} is missing or is not an executable Mach-O"
        raise ValueError(message)

    floor = version_parts(minimum)
    for executable in executables:
        primary = executable == main_executable
        arches = subprocess.check_output(["/usr/bin/xcrun", "lipo", "-archs", executable], text=True).split()  # noqa: S603
        if not arches:
            message = f"{executable.relative_to(bundle)} has no Mach-O architectures"
            raise ValueError(message)
        for arch in arches:
            build = subprocess.check_output(  # noqa: S603 -- Fixed tool and read-only arguments, no shell.
                ["/usr/bin/xcrun", "vtool", "-arch", arch, "-show-build", executable], text=True
            )
            label = f"{executable.relative_to(bundle)} ({arch})"
            versions = macos_versions(build)
            targets = {version_parts(version) for version in versions}
            if not targets:
                message = f"{label} has no macOS deployment version:\n{build}"
                raise ValueError(message)
            if (primary and targets != {floor}) or (not primary and max(targets) > floor):
                requirement = f"exactly {minimum}" if primary else f"{minimum} or earlier"
                message = f"{label} must target macOS {requirement}:\n{build}"
                raise ValueError(message)
            print(f"{label} targets macOS {', '.join(versions)}")
    print(f"{bundle.name} LSMinimumSystemVersion {minimum}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()
    try:
        check_bundle(args.bundle.resolve())
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"macOS deployment target check failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
