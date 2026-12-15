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

"""Install and diagnose the DeepSeek Harness PowerContext plugin."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from shutil import which
from typing import Any

from powercontext.cli.dsh_runtime import DshProfile, DshTarget, dsh_home
from powercontext.cli.guidance import SKILL_DIRECTORY, refresh_skill
from powercontext.cli.installation import publish
from powercontext.cli.memory_protocol import installed_memory_protocol
from powercontext.cli.system import Diagnostic, DiagnosticStatus, SetupError
from powercontext.cli.transport import configure_connection, remove_connection
from powercontext.paths import powercontext_data_dir

DSH_PLUGIN_NAME = "powercontext-dsh"
# Provider key of the model route that the plugin registers in the profile patch.
GATEWAY_ROUTE = "powercontext-gateway"
DSH_PLUGIN_RELATIVE = Path("integrations") / "dsh" / "plugins" / "powercontext"
DSH_BUNDLE = Path("lib") / "index.js"
DSH_CLIENT_BUNDLE = Path("lib") / "client.js"
DSH_ASSETS = Path("lib") / "assets"


@dataclass(frozen=True, slots=True)
class PluginCapabilities:
    """Installation and browser-entry capabilities reported separately from connectivity."""

    name: str
    version: str
    host_bundle: str
    browser_client: str
    client_declaration: str
    asset_export: str

    @property
    def browser_ui(self) -> bool:
        """Return whether the package can contribute a browser entry."""

        return self.browser_client == "present" and self.client_declaration == "present"

    def checks(self) -> dict[str, str]:
        """Return stable, non-secret capability checks for ``doctor`` output."""

        return {
            "package": self.name,
            "version": self.version,
            "host_bundle": self.host_bundle,
            "browser_client": self.browser_client,
            "client_declaration": self.client_declaration,
            "asset_export": self.asset_export,
        }

    def as_json(self) -> dict[str, str]:
        """Return the install-result representation."""

        return self.checks()


def _export_target(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        target = value.get("default")
        return target if isinstance(target, str) else None
    return None


def inspect_plugin_package(path: Path) -> PluginCapabilities:
    """Read a built package without executing it or starting the host."""

    try:
        manifest = json.loads((path / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SetupError(f"PowerContext DSH plugin at {path} has no readable package.json") from error  # noqa: TRY003
    if not isinstance(manifest, dict) or manifest.get("name") != DSH_PLUGIN_NAME:
        raise SetupError(f"PowerContext DSH plugin at {path} is not named {DSH_PLUGIN_NAME}")  # noqa: TRY003
    raw_version = manifest.get("version")
    version = raw_version.strip() if isinstance(raw_version, str) and raw_version.strip() else "unknown"
    exports = manifest.get("exports")
    client_target = _export_target(exports.get("./client")) if isinstance(exports, dict) else None
    declaration = manifest.get("dsh")
    client_declaration = declaration.get("client") if isinstance(declaration, dict) else None
    declared = (
        isinstance(client_declaration, dict)
        and client_declaration.get("platform") == "web"
        and isinstance(client_target, str)
        and client_target.endswith("client.js")
    )
    try:
        assets = (path / DSH_ASSETS).is_dir() and any((path / DSH_ASSETS).iterdir())
    except OSError:
        assets = False
    return PluginCapabilities(
        name=DSH_PLUGIN_NAME,
        version=version,
        host_bundle="present" if (path / DSH_BUNDLE).is_file() else "missing",
        browser_client="present" if (path / DSH_CLIENT_BUNDLE).is_file() else "missing",
        client_declaration="present" if declared else "missing",
        asset_export="present" if isinstance(exports, dict) and "./assets/*" in exports and assets else "missing",
    )


def installed_plugin_path(target: DshTarget) -> Path | None:
    """Locate the package DSH installed into the selected profile, if present."""

    candidate = target.directory / "node_modules" / DSH_PLUGIN_NAME
    return candidate if (candidate / "package.json").is_file() else None


def capability_checks(target: DshTarget) -> dict[str, str]:
    """Report installed browser-entry capability without claiming host execution."""

    path = installed_plugin_path(target)
    if path is None:
        return {
            "host_bundle": "not_observed",
            "browser_client": "not_observed",
            "client_declaration": "not_observed",
            "asset_export": "not_observed",
        }
    try:
        return inspect_plugin_package(path).checks()
    except SetupError:
        return {
            "host_bundle": "invalid",
            "browser_client": "invalid",
            "client_declaration": "invalid",
            "asset_export": "invalid",
        }


def _profile_dependencies(directory: Path) -> dict[str, str]:
    """Read the packages a profile registers; ``dsh plugin add`` records each one as a dependency."""
    path = directory / "package.json"
    if not path.exists():
        return {}
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SetupError(f"Cannot read DSH profile manifest at {path}") from error  # noqa: TRY003
    # A manifest that parses but has another shape may still register packages; treat it as unreadable too.
    dependencies = manifest.get("dependencies", {}) if isinstance(manifest, dict) else None
    if not isinstance(dependencies, dict):
        raise SetupError(f"Cannot read DSH profile manifest at {path}")  # noqa: TRY003
    return {name: value for name, value in dependencies.items() if isinstance(value, str)}


def _package_links(directory: Path, dependencies: dict[str, str]) -> dict[str, Path]:
    """Map each package of a profile to the path it links to; ``dsh plugin add`` records a local package as ``link:``."""
    return {
        name: directory / source.removeprefix("link:")
        for name, source in dependencies.items()
        if source.startswith("link:")
    }


def checkout_links() -> tuple[list[tuple[str, Path]], list[str]]:
    """Name each DSH profile with the paths its packages link to, and the manifests that can't be read.

    The selected home's profiles are named as removal names them; every other home that the saved connection
    records is read too, because setup there may link into the same checkout.
    """
    from powercontext.cli.dsh_runtime import saved_dsh_homes
    from powercontext.client.transport_policy import load_client_settings

    links: list[tuple[str, Path]] = []
    unreadable: list[str] = []
    current = dsh_home()
    homes = [(current, "")]
    try:
        saved = load_client_settings("dsh")
    except ValueError:
        unreadable.append("the saved DSH homes could not be read")
    else:
        homes += [
            (home, f" in DSH home {home}") for home in saved_dsh_homes(saved) if home.resolve() != current.resolve()
        ]
    for home, where in homes:
        for manifest in sorted((home / "profiles").glob("*/package.json")):
            try:
                dependencies = _profile_dependencies(manifest.parent)
            except SetupError:
                unreadable.append(f"the DSH profile manifest {manifest} could not be read")
                continue
            user = f"DSH profile {manifest.parent.name}{where}"
            links.extend((user, path) for path in _package_links(manifest.parent, dependencies).values())
    return links, unreadable


def _registered_profiles(excluded: str) -> tuple[list[str], list[Path]]:
    """Other profiles that register the plugin, and the manifests that can't be read and so may register it too."""
    profiles: list[str] = []
    unreadable: list[Path] = []
    for manifest in sorted((dsh_home() / "profiles").glob("*/package.json")):
        if manifest.parent.name == excluded:
            continue
        try:
            registered = DSH_PLUGIN_NAME in _profile_dependencies(manifest.parent)
        except SetupError:
            unreadable.append(manifest)
            continue
        if registered:
            profiles.append(manifest.parent.name)
    return profiles, unreadable


def _removal_command(target: DshTarget) -> str | None:
    """Return the command that can unregister plugins from ``target``, or None when DSH is no longer installed."""
    from powercontext.cli.dsh_runtime import resolve_dsh_target

    try:
        return resolve_dsh_target(target.profile, Path(target.command) if target.command else None).command or (
            dsh_executable()
        )
    except SetupError:
        if target.command:  # A command named on this run must work; only a missing install is tolerated.
            raise
        return None


def _unregister_note(profile: str, registered: list[str]) -> str:
    """Tell how to unregister PowerContext from ``profile`` after removal could not run its DSH command."""
    commands = " and ".join(f"`dsh plugin --profile {profile} remove {name}`" for name in registered)
    if profile == DshProfile.DESKTOP:
        # npm/pnpm dsh cannot manage the Desktop profile, so point at the command Desktop installs.
        return (
            "The Desktop-installed dsh command is unavailable, so the Desktop plugin registration was not removed; "
            f"if DSH Desktop is still installed, run {commands} with that command, or rerun "
            "`powercontext setup dsh --remove --profile desktop --dsh-command "
            "/path/to/Desktop/resources/runtime/cli/bin/dsh` (dsh.cmd on Windows)."
        )
    return (
        f"The DSH command for profile {profile} is unavailable, so its plugin registration was not removed; if DSH "
        f"is still installed, run {commands}, or rerun `powercontext setup dsh --remove --profile {profile}` once "
        "the command is available."
    )


def _gateway_route_note(patch: Path) -> list[str]:
    """Say when the profile still declares the plugin's gateway model route; removal keeps the user's patch as it is."""
    try:
        lines = patch.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    # The plugin writes the route as a key of the llm-pi-ai providers mapping.
    if not any(line.strip() == f"{GATEWAY_ROUTE}:" and line[:1].isspace() for line in lines):
        return []
    return [
        f"{patch} still declares the {GATEWAY_ROUTE} model provider that the plugin registered. Delete that provider "
        "from the file, or it stays in the DSH model selector without a plugin behind it."
    ]


def require_built_plugin(path: Path) -> None:
    """Reject a plugin directory that cannot be loaded by DeepSeek Harness."""

    if not (path / DSH_BUNDLE).is_file():
        raise SetupError(f"PowerContext DSH plugin at {path} is missing lib/index.js. Build the plugin before setup.")  # noqa: TRY003


def _desktop_diagnostics(target: DshTarget) -> dict[str, Diagnostic]:
    """Compose registration with Desktop's parser without booting its reserved profile."""
    from powercontext.cli.dsh_transport import read_dsh_settings

    try:
        settings = read_dsh_settings(profile=target.profile, executable=target.command, require_installed=True)
        protocol = installed_memory_protocol(settings.get("memoryProtocol"), "dsh")
    except ValueError as error:
        plugin = Diagnostic(status=DiagnosticStatus.FAILED, detail=str(error))
        protocol = Diagnostic(DiagnosticStatus.SKIPPED, "installed plugin could not be inspected")
    else:
        capabilities = capability_checks(target)
        browser_ui = (
            capabilities.get("browser_client") == "present" and capabilities.get("client_declaration") == "present"
        )
        detail = (
            "powercontext-dsh is registered in the Desktop profile. Reopen Desktop and run /pc doctor "
            "inside that session to check the running host and Server. "
            + (
                "Browser client assets are installed; the running host must load the plugin entry "
                "before the sidebar status appears."
                if browser_ui
                else "No browser client is installed; headless tools remain available and the sidebar "
                "status is disabled."
            )
        )
        plugin = Diagnostic(
            status=DiagnosticStatus.OK,
            detail=detail,
            checks={
                "registration": "present",
                "running_host_configuration": "not_observed",
                "server_liveness": "not_checked",
                "server_readiness": "not_checked",
                "route_compatibility": "not_checked",
                "session_scope": "not_checked",
                **capabilities,
            },
        )
    return {
        "dsh": Diagnostic(status=DiagnosticStatus.OK, detail=target.command or "Desktop-installed dsh"),
        "plugin": plugin,
        "plugin_memory_protocol": protocol,
    }


def dsh_executable() -> str:
    """Return a subprocess-launchable DeepSeek Harness CLI path."""

    if os.name == "nt":
        cmd = which("dsh.cmd")
        if cmd is not None:
            return cmd
    executable = which("dsh")
    if executable is None:
        raise SetupError("DeepSeek Harness CLI is not installed or is not on PATH.")  # noqa: TRY003
    return executable


def plugin_id_installed(output: str) -> bool:
    """Return True when dump-config lists the plugin id, not just the package name."""

    expected = {
        f"id: {DSH_PLUGIN_NAME}",
        f'id: "{DSH_PLUGIN_NAME}"',
        f"id: '{DSH_PLUGIN_NAME}'",
    }
    return any(raw.strip().lstrip("-").strip() in expected for raw in output.splitlines())


def _run_dsh(*arguments: str, executable: str | None = None) -> str:
    command = [executable or dsh_executable(), *arguments]
    try:
        completed = subprocess.run(  # noqa: S603 - arguments are passed directly to the fixed dsh executable.
            command,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SetupError(f"Cannot run {' '.join(command)}: {error}") from error  # noqa: TRY003
    if completed.returncode != 0:
        detail = (
            (completed.stderr or "").strip() or (completed.stdout or "").strip() or f"exit code {completed.returncode}"
        )
        raise SetupError(f"`{' '.join(command)}` failed: {detail}") from subprocess.CalledProcessError(  # noqa: TRY003
            completed.returncode, command
        )
    return completed.stdout or ""


__all__ = [
    "DSH_PLUGIN_NAME",
    "PluginCapabilities",
    "capability_checks",
    "dsh_executable",
    "inspect_plugin_package",
    "installed_plugin_path",
    "plugin_id_installed",
    "require_built_plugin",
]


@dataclass
class DshInstaller:
    dsh_target: DshTarget | None = None

    def install(self, source):
        target = self.dsh_target
        profile = target.profile if target else DshProfile.WEB
        executable = target.command if target and target.command else dsh_executable()
        with source.package("dsh", linked=True) as package:
            require_built_plugin(package)
            skill = dsh_home() / SKILL_DIRECTORY
            skill.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".powercontext-", dir=skill.parent) as temporary:
                staged = Path(temporary) / "skill"
                if skill.exists():
                    shutil.copytree(skill, staged)
                refresh_skill(package / SKILL_DIRECTORY, staged, previous=skill)
                publish(
                    [(staged, skill)],
                    action=lambda: _run_dsh("plugin", "--profile", profile, "add", str(package), executable=executable),
                )
            capabilities = inspect_plugin_package(package)
            return {
                "plugin": DSH_PLUGIN_NAME,
                "plugin_path": str(package),
                "capabilities": capabilities.as_json(),
                "data_dir": str(powercontext_data_dir()),
                "profile": profile,
                "profile_dir": str(dsh_home() / "profiles" / profile),
                "skill_path": str(skill),
            }

    def configure(self, connection):
        from powercontext.cli.dsh_transport import read_dsh_settings, validate_dsh_setup_transport

        settings = read_dsh_settings(
            profile=self.dsh_target.profile if self.dsh_target else DshProfile.WEB,
            executable=self.dsh_target.command if self.dsh_target else None,
            require_installed=True,
        )
        validate_dsh_setup_transport(settings, connection.server_url, connection.allow_insecure_http)
        return {
            "authorization_state": configure_connection(
                connection, dsh_target=self.dsh_target or DshTarget(DshProfile.WEB)
            )
        }

    def remove(self) -> dict[str, Any]:
        """Unregister PowerContext from one profile; drop the shared Skill and connection once no profile uses it."""
        from powercontext.cli.dsh_pet import ADAPTER
        from powercontext.cli.git_source import retained_checkouts
        from powercontext.cli.guidance import guidance_region

        target = self.dsh_target or DshTarget(DshProfile.WEB)
        packages = (ADAPTER, DSH_PLUGIN_NAME)
        dependencies = _profile_dependencies(target.directory)
        removed: list[str] = []
        notes: list[str] = []
        registered = [name for name in packages if name in dependencies]
        # Only a registered profile needs its native carrier; Desktop's must be the Desktop-installed command.
        executable = _removal_command(target) if registered else None
        if registered and executable is None:
            notes.append(_unregister_note(target.profile, registered))
        for name in registered if executable is not None else ():
            _run_dsh("plugin", "--profile", target.profile, "remove", name, executable=executable)
            removed.append(f"{target.directory} {name}")
        writes: dict[Path, bytes | None] = {}
        for name in packages:
            link = target.directory / "node_modules" / name
            if link.is_symlink():  # pnpm leaves the link of a removed linked package behind.
                writes[link] = None
        others, unreadable = _registered_profiles(target.profile)
        shared = bool(others or unreadable)  # The shared Skill, credential, and connection stay for these profiles.
        links = _package_links(target.directory, dependencies)
        unused, kept = retained_checkouts(
            (f"DSH profile {target.profile}", links[name]) for name in packages if name in links
        )
        writes.update(dict.fromkeys(unused))
        notes.extend(kept)
        skill = dsh_home() / SKILL_DIRECTORY
        if not shared and not skill.is_symlink() and (skill / "SKILL.md").is_file():
            try:
                managed = guidance_region((skill / "SKILL.md").read_text(encoding="utf-8")) is not None
            except (OSError, UnicodeError, ValueError):
                managed = False
            if managed:
                writes[skill] = None
        publish(writes=writes)
        removed.extend(str(path) for path in writes)
        notes.extend(_gateway_route_note(target.directory / "cordis.patch.yml"))
        outcome: dict[str, Any] = {"host_registration": "not_checked"} if registered and executable is None else {}
        if not shared:
            return {"removed": removed + remove_connection("dsh"), "notes": notes, **outcome}
        # The saved connection names only the latest profile, so say which ones still need their own removal.
        notes.extend(
            f"PowerContext is still registered in DSH profile {name}; the shared Skill, credential, and connection "
            f"stay until it is removed with `powercontext setup dsh --remove --profile {name}`."
            for name in others
        )
        notes.extend(
            f"Cannot read the DSH profile manifest {manifest}, so the shared Skill, credential, and connection stay; "
            f"fix or delete that profile, then run `powercontext setup dsh --remove --profile {target.profile}` again."
            for manifest in unreadable
        )
        return {"removed": removed, "remaining_profiles": others, "notes": notes, **outcome}

    def verify(self) -> dict[str, Diagnostic]:
        """Collect diagnostics for the optional DeepSeek Harness integration."""
        target = self.dsh_target

        try:
            executable = target.command if target and target.command else dsh_executable()
        except SetupError:
            return {
                "dsh": Diagnostic(
                    status=DiagnosticStatus.FAILED,
                    detail="DeepSeek Harness CLI is not installed or is not on PATH",
                ),
                "plugin": Diagnostic(
                    status=DiagnosticStatus.SKIPPED,
                    detail="not checked because DeepSeek Harness CLI is unavailable",
                ),
            }
        if target and target.profile == DshProfile.DESKTOP:
            return _desktop_diagnostics(target)
        resolved_target = target or DshTarget(DshProfile.WEB)
        profile = resolved_target.profile
        label = "the Web profile" if profile == DshProfile.WEB else f"DSH profile {profile}"
        dump = f"dsh --profile {profile} --dump-config"
        try:
            output = _run_dsh("--profile", profile, "--dump-config", **({"executable": executable} if target else {}))
        except SetupError as error:
            cause = error.__cause__
            checks = {"dump_config": "failed"}
            detail = f"{dump} failed"
            if isinstance(cause, subprocess.TimeoutExpired):
                checks["dump_config"] = "timeout"
                detail = f"{dump} exceeded the 120-second deadline"
            elif isinstance(cause, subprocess.CalledProcessError):
                checks["exit_code"] = str(cause.returncode)
                detail = f"{dump} exited with code {cause.returncode}"
            elif isinstance(cause, OSError):
                checks["dump_config"] = "launch_failed"
                detail = f"could not launch {dump}; verify the executable and its permissions"
            return {
                "dsh": Diagnostic(
                    status=DiagnosticStatus.FAILED,
                    detail=(
                        f"{detail}; inspect {label} locally for configuration "
                        "or plugin-load errors. Raw host output is withheld because it can contain credentials."
                    ),
                    checks=checks,
                ),
                "plugin": Diagnostic(status=DiagnosticStatus.SKIPPED, detail="plugin list is unavailable"),
            }
        installed = plugin_id_installed(output)
        from powercontext.cli.dsh_transport import read_dsh_settings

        try:
            settings = read_dsh_settings(profile=profile, executable=executable, require_installed=True)
            protocol = installed_memory_protocol(settings.get("memoryProtocol"), "dsh")
        except ValueError:
            protocol = installed_memory_protocol(None, "dsh")
        capabilities = capability_checks(resolved_target)
        browser_ui = (
            capabilities.get("browser_client") == "present" and capabilities.get("client_declaration") == "present"
        )
        if installed:
            detail = (
                f"{DSH_PLUGIN_NAME} is registered in {label}. This standalone check cannot observe "
                "the running DSH process environment or overrides; run /pc doctor inside that session. "
                + (
                    "Browser client assets are installed; the running host must load the plugin entry "
                    "before the sidebar status appears."
                    if browser_ui
                    else "No browser client is installed; headless tools remain available and the sidebar "
                    "status is disabled."
                )
            )
        else:
            detail = f"PowerContext DSH plugin is not registered in {label}; run powercontext setup dsh" + (
                "." if profile == DshProfile.WEB else f" --profile {profile}."
            )
        return {
            "dsh": Diagnostic(status=DiagnosticStatus.OK, detail=executable),
            "plugin_memory_protocol": protocol,
            "plugin": Diagnostic(
                status=DiagnosticStatus.OK if installed else DiagnosticStatus.FAILED,
                detail=detail,
                checks={
                    "registration": "present" if installed else "missing",
                    "running_host_configuration": "not_observed",
                    "server_liveness": "not_checked",
                    "server_readiness": "not_checked",
                    "route_compatibility": "not_checked",
                    "session_scope": "not_checked",
                    **capabilities,
                },
            ),
        }
