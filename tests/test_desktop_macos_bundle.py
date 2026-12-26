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

"""Check macOS packaging recovery and the deployment metadata of app bundles."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FAKE_TOOL = r"""import json
import os
import plistlib
import sys
from pathlib import Path

if sys.argv[1:] == ["--version"]:
    print("fixture version")
    sys.exit(0)

root = Path.cwd()
case = os.environ["DMG_TEST_CASE"]
calls = root / "calls.jsonl"
with calls.open("a") as output:
    output.write(json.dumps([Path(sys.argv[0]).name, *sys.argv[1:]]) + "\n")
image = root / "src-tauri/target/release/bundle/macos/rw.123.Preview.dmg"
if case == "foreign":
    image = root / "outside/rw.123.Preview.dmg"
if Path(sys.argv[0]).name == "pnpm":
    if sys.argv[2] == "bundle":
        assert not image.exists(), "stale image would be included in the next DMG"
        if case in {"recover", "create", "detach-busy"}:
            print("Finished DMG packaging")
            sys.exit(0)
    if case == "compiler":
        print("error: could not compile application")
        sys.exit(23)
    if case == "create":
        print("hdiutil: create failed - Resource busy")
        print("failed to bundle project: error running bundle_dmg.sh")
        sys.exit(1)
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"disposable raw image")
    print("created: " + str(image))
    print('hdiutil: couldn\'t eject "disk2" - Resource busy')
    print("failed to bundle project: error running bundle_dmg.sh")
    sys.exit(1)
if sys.argv[1] == "info":
    sys.stdout.buffer.write(plistlib.dumps({"images": [
        {"image-path": str(root / "unrelated.dmg"), "system-entities": [{"dev-entry": "/dev/disk9"}]},
        {"image-path": str(image), "system-entities": [{"dev-entry": "/dev/disk2"}, {"dev-entry": "/dev/disk2s1"}]}
    ]}))
else:
    assert sys.argv[1:] == ["detach", "-force", "/dev/disk2"]
    if case == "detach-busy":
        print('hdiutil: couldn\'t eject "disk2" - Resource busy', file=sys.stderr)
        sys.exit(16)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="macOS packaging uses POSIX executables")
@pytest.mark.parametrize("case", ["recover", "create", "compiler", "persistent", "foreign", "detach-busy"])
def test_macos_packaging_recovery(tmp_path: Path, case: str) -> None:
    desktop = tmp_path / "desktop"
    scripts = desktop / "scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(ROOT / "desktop/scripts/build_macos.py", scripts / "build_macos.py")
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("pnpm", "hdiutil"):
        executable = tools / name
        executable.write_text(f"#!{sys.executable}\n" + FAKE_TOOL, encoding="utf-8")
        executable.chmod(0o700)
    result = subprocess.run(
        [sys.executable, str(scripts / "build_macos.py")],
        cwd=desktop,
        env={
            **os.environ,
            "PATH": str(tools) + os.pathsep + os.environ["PATH"],
            "DMG_TEST_CASE": case,
            "GITHUB_OUTPUT": str(tmp_path / "step-output"),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    calls = [json.loads(line) for line in (desktop / "calls.jsonl").read_text().splitlines()]
    packages = [call[2] for call in calls if call[0] == "pnpm"]
    detach = [call for call in calls if call[0:2] == ["hdiutil", "detach"]]
    log = (desktop / ".artifacts/macos-build.log").read_text()
    if case in {"recover", "create", "detach-busy"}:
        assert result.returncode == 0, result.stderr
        assert packages == ["build", "bundle"]
        assert detach == ([] if case == "create" else [["hdiutil", "detach", "-force", "/dev/disk2"]])
        assert "Resource busy" in log and "Finished DMG packaging" in log
        assert (tmp_path / "step-output").read_text() == "retried=true\n"
        assert "Resource busy" in (desktop / ".artifacts/macos-build-attempt-1.log").read_text()
        assert (desktop / ".artifacts/macos-build-attempt-1-state.log").is_file()
        if case == "detach-busy":
            images = list((desktop / ".artifacts").glob("busy-dmg-*/rw.*.dmg"))
            assert len(images) == 1 and images[0].read_bytes() == b"disposable raw image"
            assert "exit 16" in log
    elif case == "compiler":
        assert result.returncode == 23
        assert packages == ["build"]
        assert detach == []
        assert "could not compile" in log
    elif case == "persistent":
        assert result.returncode != 0
        assert packages == ["build", "bundle", "bundle"]
        assert len(detach) == 2
        assert log.count("Resource busy") == 3
    else:
        assert result.returncode != 0
        assert packages == ["build"]
        assert detach == []
        assert (desktop / "outside/rw.123.Preview.dmg").exists()


@pytest.fixture(scope="module")
def _macos_test_executables(tmp_path_factory: pytest.TempPathFactory) -> dict[tuple[str, str], Path]:
    if sys.platform != "darwin":
        return {}
    work = tmp_path_factory.mktemp("macos-macho")
    source = work / "main.c"
    source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    specs = (
        ("arm64", "13.3"),
        ("x86_64", "13.3"),
        ("x86_64", "13.2"),
        ("arm64", "12.6"),
        ("arm64", "14.0"),
        ("x86_64", "10.13"),
    )
    compiled: dict[tuple[str, str], Path] = {}
    for arch, minimum in specs:
        output = work / f"{arch}-{minimum}"
        subprocess.run(
            ["/usr/bin/xcrun", "clang", "-arch", arch, f"-mmacosx-version-min={minimum}", source, "-o", output],
            check=True,
            timeout=30,
        )
        compiled[(arch, minimum)] = output
    return compiled


@pytest.mark.skipif(sys.platform != "darwin", reason="requires native clang, lipo, and vtool")
@pytest.mark.parametrize(
    ("bad_metadata", "expected_error"),
    [
        (None, None),
        ("plist", "LSMinimumSystemVersion"),
        ("helper", "Bundle Helper (arm64) must target macOS 13.3 or earlier"),
        ("intel", "Desktop Test (x86_64) must target macOS exactly 13.3"),
        ("missing-intel", "Desktop Test (x86_64) has no macOS deployment version"),
        ("non-macos", "Desktop Test (x86_64) has no macOS deployment version"),
    ],
)
def test_macos_release_bundle_deployment_target(
    tmp_path: Path,
    _macos_test_executables: dict[tuple[str, str], Path],
    bad_metadata: str | None,
    expected_error: str | None,
) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    name = "check_macos_deployment_target.py"
    shutil.copyfile(ROOT / "desktop/scripts" / name, scripts / name)
    tauri = tmp_path / "src-tauri"
    tauri.mkdir()
    (tauri / "tauri.macos.conf.json").write_text(json.dumps({"bundle": {"macOS": {"minimumSystemVersion": "13.3"}}}))

    app = tauri / "target/release/bundle/macos/Desktop Test.app"
    contents = app / "Contents"
    macos = contents / "MacOS"
    macos.mkdir(parents=True)
    (contents / "Info.plist").write_bytes(
        plistlib.dumps({
            "CFBundleExecutable": "Desktop Test",
            "LSMinimumSystemVersion": "14.0" if bad_metadata == "plist" else "13.3",
        })
    )

    arm = _macos_test_executables[("arm64", "13.3")]
    intel = _macos_test_executables[("x86_64", "13.2" if bad_metadata == "intel" else "13.3")]
    if bad_metadata in {"missing-intel", "non-macos"}:
        stripped = tmp_path / "intel-without-build-version"
        subprocess.run(
            ["/usr/bin/xcrun", "vtool", "-remove-build-version", "macos", "-output", stripped, intel],
            check=True,
            timeout=30,
        )
        intel = stripped
    if bad_metadata == "non-macos":
        ios = tmp_path / "intel-ios"
        subprocess.run(
            ["/usr/bin/xcrun", "vtool", "-set-build-version", "ios", "13.3", "17.0", "-output", ios, intel],
            check=True,
            timeout=30,
        )
        intel = ios
    subprocess.run(["/usr/bin/xcrun", "lipo", "-create", arm, intel, "-output", macos / "Desktop Test"], check=True)
    helpers = contents / "Resources" / "runtime"
    helpers.mkdir(parents=True)
    shutil.copy2(
        _macos_test_executables[("arm64", "14.0" if bad_metadata == "helper" else "12.6")],
        helpers / "Bundle Helper",
    )
    shutil.copy2(_macos_test_executables[("x86_64", "10.13")], helpers / "Legacy Helper")
    script = helpers / "shell-script"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)

    result = subprocess.run(
        [sys.executable, str(scripts / name), str(app)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if expected_error is None:
        assert result.returncode == 0, result.stderr
        assert "Desktop Test (arm64) targets macOS 13.3" in result.stdout
        assert "Desktop Test (x86_64) targets macOS 13.3" in result.stdout
        assert "Bundle Helper (arm64) targets macOS 12.6" in result.stdout
        assert "Legacy Helper (x86_64) targets macOS 10.13" in result.stdout
    else:
        assert result.returncode != 0
        assert expected_error in result.stderr
