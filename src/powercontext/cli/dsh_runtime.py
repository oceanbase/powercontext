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

"""Select a DSH profile and its installation-owned command/runtime."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any


class DshProfile(StrEnum):
    """Profiles with their own setup rules; any other valid name is set up the way Web is."""

    WEB = "web"
    DESKTOP = "desktop"


_PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def dsh_profile_name(value: str) -> str:
    """Accept a DSH profile name that is one directory under ``$DSH_HOME/profiles`` and cannot read as a flag."""
    if not _PROFILE_NAME.fullmatch(value):
        raise ValueError(  # noqa: TRY003 - CLI input validation.
            "DSH profile names start with a letter or digit and contain only letters, digits, '.', '_' and '-'"
        )
    if value.lower() == DshProfile.DESKTOP and value != DshProfile.DESKTOP:
        # A case-insensitive file system maps this name onto the Desktop-managed profile.
        raise ValueError("Select the Desktop profile as desktop")  # noqa: TRY003 - CLI input validation.
    return value


def dsh_home() -> Path:
    """Use the same home for profile configuration and URL-bound credentials."""
    configured = os.environ.get("DSH_HOME", "")
    return Path(configured if configured.strip() else Path.home() / ".dsh").expanduser()


def dsh_home_key() -> str | None:
    """Name the selected home in saved ``hosts.dsh`` settings; None selects the default ``~/.dsh``.

    The default home keeps the top-level record that earlier releases wrote; every other home is keyed by its
    resolved absolute path, so a home reached through ``DSH_HOME`` and a symlink shares one record.
    """
    home = dsh_home().resolve()
    return None if home == (Path.home() / ".dsh").resolve() else str(home)


def saved_dsh_target(saved: dict[str, Any]) -> dict[str, Any]:
    """Select the selected home's ``profile`` and ``dsh_command`` from saved ``hosts.dsh`` settings."""
    key = dsh_home_key()
    record = saved if key is None else saved.get("homes", {}).get(key, {})
    return {name: record[name] for name in ("profile", "dsh_command") if record.get(name) is not None}


def record_dsh_target(entry: dict[str, Any], target: DshTarget) -> None:
    """Save ``target`` as the selected home's record in a ``hosts.dsh`` entry, keeping every other home's."""
    key = dsh_home_key()
    if key is None:
        entry.update(profile=target.profile, dsh_command=target.command)
        return
    if entry and "profile" not in entry and "homes" not in entry:
        # Releases before profile selection saved only the endpoint, which always meant the default home's Web
        # profile; name it so that removing this home later cannot mistake the default home's connection for unused.
        entry["profile"] = DshProfile.WEB
    homes = entry.setdefault("homes", {})
    if not isinstance(homes, dict):
        raise ValueError("Saved DSH homes must be an object")  # noqa: TRY003, TRY004 - callers report invalid settings.
    homes[key] = {"profile": target.profile, "dsh_command": target.command}


def forget_dsh_home(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Return a ``hosts.dsh`` entry without the selected home's record: unchanged when it has none, None to drop it.

    The shared endpoint and HTTP consent go with the last home's record. An entry without a top-level ``profile``
    or ``homes`` comes from a release that saved only the default home's endpoint.
    """
    key = dsh_home_key()
    homes = entry.get("homes") or {}
    if not isinstance(homes, dict):
        raise ValueError("Saved DSH homes must be an object")  # noqa: TRY003, TRY004
    homes = dict(homes)
    if key is None:
        if not homes:
            return None
        return {name: value for name, value in entry.items() if name not in {"profile", "dsh_command"}}
    if homes.pop(key, None) is None:
        return entry
    if not homes and "profile" not in entry:
        return None
    remaining = {name: value for name, value in entry.items() if name != "homes"}
    return {**remaining, "homes": homes} if homes else remaining


def _default_home_recorded(saved: dict[str, Any]) -> bool:
    # An entry with neither field comes from a release that saved only the default home's endpoint.
    return bool(saved) and ("profile" in saved or not saved.get("homes"))


def dsh_home_recorded(saved: dict[str, Any]) -> bool:
    """Return whether saved ``hosts.dsh`` settings hold a record for the selected home."""
    homes = saved.get("homes") or {}
    if not isinstance(homes, dict):
        return True  # Let the settings reader report the malformed entry.
    key = dsh_home_key()
    return _default_home_recorded(saved) if key is None else key in homes


def saved_dsh_homes(saved: dict[str, Any]) -> list[Path]:
    """List the DSH homes that saved ``hosts.dsh`` settings name, the default home first when it has a record."""
    default = [Path.home() / ".dsh"] if _default_home_recorded(saved) else []
    return default + [Path(key) for key in saved.get("homes", {})]


@dataclass(frozen=True)
class DesktopRuntime:
    """The signed application supplies both Electron and the ASAR package tree."""

    electron: Path
    anchor: Path


def desktop_runtime(command: str) -> DesktopRuntime | None:
    """Recognize installed Windows/macOS launchers, including command symlinks.

    Do not execute launcher contents or substitute an npm runtime for Desktop.
    Python cannot stat files inside ASAR; the Electron inspection helper validates
    the manifest before importing the installed configuration APIs.
    """
    path = Path(command).expanduser().resolve()
    if not path.is_file() or path.name not in {"dsh", "dsh.cmd"}:
        return None
    if tuple(part.lower() for part in path.parts[-5:-1]) != ("resources", "runtime", "cli", "bin"):
        return None
    resources = path.parents[3]
    electron = (
        resources.parent / "DeepSeek Harness.exe"
        if path.suffix == ".cmd"
        else resources.parent / "MacOS" / "DeepSeek Harness"
    )
    archive = resources / "app.asar"
    if not electron.is_file() or not archive.is_file():
        return None
    return DesktopRuntime(electron, archive / "dsh/node_modules/@deepseek-ai/dsh/package.json")


@dataclass(frozen=True)
class DshTarget:
    profile: str
    command: str | None = None

    @property
    def directory(self) -> Path:
        return dsh_home() / "profiles" / self.profile


def resolve_dsh_target(profile: str | None = None, command: Path | None = None) -> DshTarget:
    """Resolve the requested profile, or the one saved for the selected home, and its native carrier."""
    from powercontext.client.transport_policy import load_client_settings

    saved = saved_dsh_target(load_client_settings("dsh"))
    profile = dsh_profile_name(profile or saved.get("profile", DshProfile.WEB))
    if command is None and saved.get("profile") == profile and saved.get("dsh_command"):
        command = Path(saved["dsh_command"])
    from powercontext.cli.system import SetupError

    if command is not None:
        selected = str(command.expanduser().resolve())
        if not Path(selected).is_file():
            raise SetupError(  # noqa: TRY003 - actionable host-specific setup failures.
                f"DSH command does not exist: {selected}"
            )
    elif profile != DshProfile.DESKTOP:
        # Preserve the transport preflight of Web and other npm-managed profiles before requiring a local CLI.
        selected = None
    else:
        filename = "dsh.cmd" if os.name == "nt" else "dsh"
        candidates = [str(Path(directory) / filename) for directory in os.get_exec_path() if directory]
        selected = next((candidate for candidate in candidates if desktop_runtime(candidate)), "")
    if profile == DshProfile.DESKTOP and not desktop_runtime(selected or ""):
        raise SetupError(  # noqa: TRY003 - actionable host-specific setup failures.
            "Desktop setup requires the Desktop-installed dsh command; npm/pnpm dsh cannot manage its profile. "
            "Use Desktop's Manage dsh Command menu, open a new terminal, or pass "
            "--dsh-command /path/to/Desktop/resources/runtime/cli/bin/dsh (dsh.cmd on Windows)."
        )
    target = DshTarget(profile, selected)
    if profile == DshProfile.DESKTOP and not (target.directory / "package.json").is_file():
        raise SetupError(  # noqa: TRY003 - actionable host-specific setup failures.
            f"Desktop profile is not initialized: {target.directory}. "
            "Open Desktop once, then fully quit it before rerunning setup."
        )
    return target
