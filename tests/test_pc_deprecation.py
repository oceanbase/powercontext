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

"""Terminal notes pointing agent connection commands to `pc link`, and installer handling of the `pc` name."""

import os
import shutil
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from powercontext.cli.app import create_cli

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "website/public/install.sh"
NOTICE_VARIABLE = "POWERCONTEXT_NO_DEPRECATION_NOTICE"
ENTRY_POINT = "from powercontext.cli.app import main; main()"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="pseudo-terminals and install.sh are POSIX-only")


def run_entry_point(arguments: list[str], *, terminal: bool, environment: dict[str, str] | None = None):
    """Run the console entry point with stderr attached to a pseudo-terminal or a pipe."""
    env = {key: value for key, value in os.environ.items() if key != NOTICE_VARIABLE} | (environment or {})
    command = [sys.executable, "-c", ENTRY_POINT, *arguments]
    if not terminal:
        result = subprocess.run(command, capture_output=True, text=True, env=env, timeout=120, check=False)
        return result.returncode, result.stdout, result.stderr
    import pty

    primary, secondary = pty.openpty()
    chunks: list[bytes] = []

    def read_terminal() -> None:
        # Drain while the child runs: macOS discards unread terminal output once the child exits.
        while True:
            try:
                chunk = os.read(primary, 4096)
            except OSError:
                return
            if not chunk:
                return
            chunks.append(chunk)

    reader = threading.Thread(target=read_terminal, daemon=True)
    reader.start()
    try:
        with subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=secondary, env=env
        ) as process:
            os.close(secondary)
            secondary = -1
            stdout, _ = process.communicate(timeout=120)
            returncode = process.returncode
        reader.join(timeout=10)
    finally:
        if secondary != -1:
            os.close(secondary)
        os.close(primary)
    stdout = stdout.decode()
    return returncode, stdout, b"".join(chunks).decode().replace("\r\n", "\n")


PC_LINK_NOTICE = (
    "Note: for Codex, Claude Code and Antigravity, 'pc link <agent>' prints standard settings without "
    "installing plugins (other agents and plugin features still use 'powercontext setup'). "
    f"Set {NOTICE_VARIABLE}=1 to hide this note."
)


@posix_only
@pytest.mark.parametrize(
    "arguments",
    [
        ["setup", "--help"],
        ["setup", "codex", "--help"],
        ["setup", "claude-code", "antigravity", "--help"],
        ["config", "agent", "--help"],
        ["config", "agent", "codex", "--help"],
        ["--timeout", "5", "config", "agent", "--help"],
    ],
)
def test_terminal_users_see_pc_link_note_on_stderr(arguments: list[str]) -> None:
    returncode, stdout, stderr = run_entry_point(arguments, terminal=True)

    assert returncode == 0
    assert stderr.strip() == PC_LINK_NOTICE
    assert stderr.count("\n") == 1
    assert PC_LINK_NOTICE not in stdout
    assert "Usage:" in stdout


@posix_only
@pytest.mark.parametrize(
    ("arguments", "environment"),
    [
        (["setup", "--help"], {NOTICE_VARIABLE: "1"}),
        (["config", "agent", "--help"], {NOTICE_VARIABLE: "1"}),
        (["setup", "--json", "--help"], {}),
        (["--json", "config", "agent", "--help"], {}),
        # `pc unlink` cannot remove plugins and hooks that setup installed.
        (["setup", "--remove", "codex", "--help"], {}),
        (["setup", "--remove", "--help"], {}),
        # `pc link` does not cover these agents.
        (["setup", "kimi-code", "--help"], {}),
        (["setup", "dsh", "--help"], {}),
        (["setup", "codex", "hermes", "--help"], {}),
        (["config", "agent", "zcode", "--help"], {}),
        (["server", "--help"], {}),
        (["service", "--help"], {}),
        (["doctor", "--help"], {}),
        (["source-agent", "--help"], {}),
        (["config", "--help"], {}),
        (["config", "init", "--help"], {}),
        (["capabilities", "--help"], {}),
    ],
)
def test_terminal_notice_stays_silent_when_suppressed_or_command_is_kept(
    arguments: list[str], environment: dict[str, str]
) -> None:
    returncode, stdout, stderr = run_entry_point(arguments, terminal=True, environment=environment)

    assert returncode == 0
    assert stderr == ""
    assert "Usage:" in stdout


@pytest.mark.parametrize(
    "arguments", [["setup", "--help"], ["setup", "codex", "--help"], ["config", "agent", "--help"]]
)
def test_piped_entry_point_output_is_unchanged(arguments: list[str]) -> None:
    returncode, stdout, stderr = run_entry_point(arguments, terminal=False)

    assert returncode == 0
    assert stderr == ""
    assert "Usage:" in stdout


@pytest.mark.parametrize(
    "arguments",
    [["setup", "--help"], ["setup", "codex", "--help"], ["config", "--help"], ["config", "agent", "--help"]],
)
def test_cli_runner_output_has_no_notice(arguments: list[str]) -> None:
    result = CliRunner().invoke(create_cli(), arguments)

    assert result.exit_code == 0, result.output
    assert "Usage:" in result.output
    assert "pc link" not in result.output
    assert NOTICE_VARIABLE not in result.output


CLI_MODULE = """import sys


def main():
    arguments = sys.argv[1:]
    if arguments == ["--version"]:
        print("{version}")
        return 0
    if arguments and arguments[-1] == "--help":
        if arguments[:-1] == ["server", "run"]:
            import contract_server
        print("Synthetic PowerContext CLI")
        return 0
    return 2
"""
PC_MODULE = """def main():
    print("pc {version} (python; powercontext {version})")
"""
FOREIGN_PC = "#!/bin/sh\necho foreign pc\n"
# Commands install.sh runs before uv provides Python; the test PATH exposes nothing else.
INSTALLER_UTILITIES = ("curl", "wget", "uname", "mktemp", "rm", "dirname", "cat", "sh", "readlink")


def build_wheel(directory: Path, name: str, version: str, files: dict[str, str], metadata: str = "") -> None:
    """Write a minimal pure-Python wheel that uv can install offline."""
    info = f"{name}-{version}.dist-info"
    entries = files | {
        f"{info}/METADATA": f"Metadata-Version: 2.3\nName: {name}\nVersion: {version}\n{metadata}",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: pc-deprecation-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    entries[f"{info}/RECORD"] = "".join(f"{path},,\n" for path in [*entries, f"{info}/RECORD"])
    with zipfile.ZipFile(directory / f"{name}-{version}-py3-none-any.whl", "w") as archive:
        for path, content in entries.items():
            archive.writestr(path, content)


class Installer:
    """Run website/public/install.sh offline against synthetic releases and real uv."""

    def __init__(self, tmp_path: Path, *, tool_bin_name: str = "bin") -> None:
        uv = shutil.which("uv")
        bash = shutil.which("bash")
        if not uv or not bash:
            pytest.skip("installer checks require real uv and bash")
        self.bash = bash
        self.root = tmp_path
        self.tool_bin = tmp_path / tool_bin_name
        self.other = tmp_path / "other"
        self.packages = tmp_path / "packages"
        self.packages.mkdir()
        tools = tmp_path / "tools"
        tools.mkdir()
        (tools / "uv").symlink_to(uv)
        (tools / "python").symlink_to(sys.executable)
        for name in INSTALLER_UTILITIES:
            executable = shutil.which(name)
            if executable:
                (tools / name).symlink_to(executable)
        self.directories = {"tools": tools, "bin": self.tool_bin, "other": self.other}
        # The local profile verifies `server run --help`, which imports the Server extra.
        build_wheel(self.packages, "contract_server", "1.0.0", {"contract_server.py": ""})

    def publish(self, version: str, *, provides_pc: bool) -> None:
        scripts = "powercontext = powercontext_contract:main\n"
        files = {"powercontext_contract.py": CLI_MODULE.replace("{version}", version)}
        if provides_pc:
            scripts += "pc = pc_contract:main\n"
            files["pc_contract.py"] = PC_MODULE.replace("{version}", version)
        files[f"powercontext-{version}.dist-info/entry_points.txt"] = f"[console_scripts]\n{scripts}"
        metadata = (
            "Provides-Extra: cli\nProvides-Extra: server\nRequires-Dist: contract-server==1.0.0; extra == 'server'\n"
        )
        build_wheel(self.packages, "powercontext", version, files, metadata)

    def place_foreign_pc(self, directory: Path) -> Path:
        directory.mkdir(exist_ok=True)
        path = directory / "pc"
        path.write_text(FOREIGN_PC)
        path.chmod(0o755)
        return path

    def run(self, *arguments: str, path: tuple[str, ...] = ("tools",)) -> subprocess.CompletedProcess[str]:
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("UV_", "POWERCONTEXT_", "PIP_", "PYTHON")) and key != "VIRTUAL_ENV"
        }
        environment.update({
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "PATH": os.pathsep.join(str(self.directories[name]) for name in path),
            "UV_TOOL_DIR": str(self.root / "tool"),
            "UV_TOOL_BIN_DIR": str(self.tool_bin),
            "UV_CACHE_DIR": str(self.root / "cache"),
            "UV_NO_CONFIG": "1",
            "UV_NO_INDEX": "1",
            "UV_FIND_LINKS": str(self.packages),
            "UV_PYTHON_DOWNLOADS": "never",
            "UV_OFFLINE": "1",
        })
        return subprocess.run(
            [self.bash, str(INSTALLER), "--region", "global", "--no-hosts", *arguments],
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def place_foreign_pc_link(self) -> Path:
        # Another program's tree can end in the same path suffix that uv uses for PowerContext.
        target = self.root / "other-package" / "powercontext" / "bin" / "pc"
        target.parent.mkdir(parents=True)
        target.write_text(FOREIGN_PC)
        target.chmod(0o755)
        self.tool_bin.mkdir(exist_ok=True)
        (self.tool_bin / "pc").symlink_to(target)
        return target

    def pc_is_powercontext(self) -> bool:
        try:
            return os.path.samefile(self.tool_bin / "pc", self.root / "tool" / "powercontext" / "bin" / "pc")
        except OSError:
            return False


@posix_only
def test_install_sh_parses() -> None:
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash is unavailable")
    subprocess.run([bash, "-n", str(INSTALLER)], check=True)


@posix_only
def test_release_without_pc_installs_quietly(tmp_path: Path) -> None:
    installer = Installer(tmp_path)
    installer.publish("1.2.0", provides_pc=False)

    result = installer.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert (installer.tool_bin / "powercontext").exists()
    assert not (installer.tool_bin / "pc").exists()
    assert "Note:" not in result.stdout + result.stderr


@posix_only
@pytest.mark.parametrize("provides_pc", [True, False])
def test_other_pc_in_tool_directory_stops_before_installing(tmp_path: Path, provides_pc: bool) -> None:
    installer = Installer(tmp_path)
    installer.publish("1.2.0", provides_pc=provides_pc)
    foreign = installer.place_foreign_pc(installer.tool_bin)

    result = installer.run()

    assert result.returncode != 0
    assert foreign.read_text() == FOREIGN_PC
    assert not (installer.tool_bin / "powercontext").exists()
    assert f"{foreign} already belongs to another program" in result.stderr
    assert "PowerContext was not installed" in result.stderr
    assert "--replace-pc" in result.stderr
    assert "works without it" not in result.stdout + result.stderr


@posix_only
@pytest.mark.parametrize("version_arguments", [(), ("--version", "1.2.0")], ids=["latest", "exact"])
def test_replace_pc_installs_over_other_program(tmp_path: Path, version_arguments: tuple[str, ...]) -> None:
    installer = Installer(tmp_path)
    installer.publish("1.2.0", provides_pc=True)
    foreign = installer.place_foreign_pc(installer.tool_bin)

    result = installer.run(*version_arguments, "--replace-pc")

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Replacing {foreign} from another program" in result.stdout
    assert installer.pc_is_powercontext()
    assert (installer.tool_bin / "powercontext").exists()


@posix_only
@pytest.mark.parametrize("version_arguments", [(), ("--version", "1.2.0")], ids=["latest", "exact"])
def test_other_pc_link_with_same_suffix_stops_before_installing(
    tmp_path: Path, version_arguments: tuple[str, ...]
) -> None:
    installer = Installer(tmp_path)
    installer.publish("1.2.0", provides_pc=True)
    target = installer.place_foreign_pc_link()
    link = installer.tool_bin / "pc"

    result = installer.run(*version_arguments)

    assert result.returncode != 0
    assert os.readlink(link) == str(target)
    assert target.read_text() == FOREIGN_PC
    assert not (installer.tool_bin / "powercontext").exists()
    assert f"{link} already belongs to another program" in result.stderr


@posix_only
@pytest.mark.parametrize("version_arguments", [(), ("--version", "1.2.0")], ids=["latest", "exact"])
def test_replace_pc_installs_over_other_pc_link_with_same_suffix(
    tmp_path: Path, version_arguments: tuple[str, ...]
) -> None:
    installer = Installer(tmp_path)
    installer.publish("1.2.0", provides_pc=True)
    target = installer.place_foreign_pc_link()

    result = installer.run(*version_arguments, "--replace-pc")

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Replacing {installer.tool_bin / 'pc'} from another program" in result.stdout
    assert installer.pc_is_powercontext()
    assert target.read_text() == FOREIGN_PC
    assert (installer.tool_bin / "powercontext").exists()


@posix_only
def test_pc_elsewhere_on_path_installs_and_reports_shadowing(tmp_path: Path) -> None:
    installer = Installer(tmp_path)
    installer.publish("1.2.0", provides_pc=True)
    foreign = installer.place_foreign_pc(installer.other)

    result = installer.run(path=("other", "tools", "bin"))

    assert result.returncode == 0, result.stdout + result.stderr
    assert foreign.read_text() == FOREIGN_PC
    assert installer.pc_is_powercontext()
    assert f"Note: pc in a new terminal runs {foreign}, another program earlier in PATH" in result.stdout
    assert "Use the powercontext command instead" in result.stdout


@posix_only
def test_pc_first_on_path_needs_no_note(tmp_path: Path) -> None:
    installer = Installer(tmp_path)
    installer.publish("1.2.0", provides_pc=True)
    installer.place_foreign_pc(installer.other)

    result = installer.run(path=("bin", "tools", "other"))

    assert result.returncode == 0, result.stdout + result.stderr
    assert installer.pc_is_powercontext()
    assert "Note:" not in result.stdout + result.stderr


@posix_only
def test_own_pc_upgrades_with_spaces_in_path(tmp_path: Path) -> None:
    installer = Installer(tmp_path, tool_bin_name="bin with spaces")
    installer.publish("1.2.0", provides_pc=True)
    first = installer.run(path=("bin", "tools"))
    assert first.returncode == 0, first.stdout + first.stderr
    installer.publish("1.3.0", provides_pc=True)

    result = installer.run(path=("bin", "tools"))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Runtime installed: 1.3.0" in result.stdout
    assert installer.pc_is_powercontext()
    reported = subprocess.run([str(installer.tool_bin / "pc"), "--version"], capture_output=True, text=True, check=True)
    assert reported.stdout.strip() == "pc 1.3.0 (python; powercontext 1.3.0)"
    assert "Note:" not in result.stdout + result.stderr
    assert "another program" not in result.stdout + result.stderr
