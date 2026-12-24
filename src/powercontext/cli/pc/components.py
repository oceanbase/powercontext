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

# ruff: noqa: TRY003 - errors carry their own guidance.

"""Optional parts of Core that ``pc up`` sets up: the database and the knowledge-base plugin.

The database is chosen once, on the first ``pc up``: embedded seekdb on Linux and macOS, SQLite with
``--without seekdb`` or where seekdb cannot be installed. After that the existing database is always kept; moving to
the other one needs ``--switch-database`` and an explicit confirmation, because nothing is migrated.

The knowledge-base plugin is not part of the Python package yet, so ``--add knowledge-base`` takes the plugin folder
from ``--plugin-source``. It is copied next to the Server plugin directory first and then renamed into place, so the
Server's plugin scanner never sees a half-copied plugin. Python dependencies of either part are installed into the
Python that runs ``pc`` from this release's own metadata, so the ``powercontext`` package itself is never replaced.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, requires, version
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from powercontext.cli.pc import paths

DATABASE_KIND_ENV = "POWERCONTEXT_SERVER_DATABASE_KIND"
# The whole database configuration as one JSON object, and the prefix of its individual settings.
DATABASE_JSON_ENV = "POWERCONTEXT_SERVER_DATABASE"
DATABASE_SETTING_PREFIX = "POWERCONTEXT_SERVER_DATABASE_"
PLUGINS_DIR_ENV = "POWERCONTEXT_SERVER_PLUGINS_DIR"
KNOWLEDGE_BASE = "knowledge-base"
KNOWLEDGE_BASE_EXTRAS = ("knowledge-base", "knowledge-base-formats")
SEEKDB_EXTRAS = ("seekdb",)
SEEKDB_PLATFORMS = frozenset({"linux", "darwin"})
INSTALL_TIMEOUT = 900.0
# Build output and version control are never part of an installed plugin.
_SKIPPED = ("node_modules", ".git")


class ComponentError(Exception):
    """An optional component could not be prepared; nothing in the services was changed yet."""


class Database(StrEnum):
    SQLITE = "sqlite"
    SEEKDB = "seekdb"


@dataclass(frozen=True)
class DatabaseState:
    """What Core uses now. ``kind`` is ``None`` only before the first ``pc up``."""

    kind: Database | None
    has_data: bool
    location: Path | None = None
    other_kind: str | None = None

    def describe(self) -> str:
        if self.kind is None:
            return "no database yet"
        if not self.has_data or self.location is None:
            return f"{self.kind.value} (empty)"
        return f"{self.kind.value} with existing data at {self.location} ({_size_text(self.location)})"


@dataclass(frozen=True)
class DatabasePlan:
    kind: Database | None
    switching: bool = False
    install_extras: bool = False
    notice: str | None = None


Installer = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def _run_installer(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed uv command with package requirements as arguments.
        list(command), capture_output=True, text=True, timeout=INSTALL_TIMEOUT, check=False
    )


def database_state(core_values: Mapping[str, str], *, profile_exists: bool, data_dir: Path) -> DatabaseState:
    """Read which database Core uses and whether it already holds data, without opening it."""

    configured = core_values.get(DATABASE_KIND_ENV) or _implicit_kind(core_values)
    sqlite_path = data_dir / "powercontext.db"
    seekdb_path = data_dir / "seekdb"
    if configured is not None and configured not in {Database.SQLITE.value, Database.SEEKDB.value}:
        return DatabaseState(None, True, other_kind=configured)
    if configured == Database.SEEKDB.value:
        return DatabaseState(Database.SEEKDB, _has_entries(seekdb_path), seekdb_path)
    if configured == Database.SQLITE.value or profile_exists:
        return DatabaseState(Database.SQLITE, _has_bytes(sqlite_path), sqlite_path)
    if _has_bytes(sqlite_path):
        return DatabaseState(Database.SQLITE, True, sqlite_path)
    if _has_entries(seekdb_path):
        return DatabaseState(Database.SEEKDB, True, seekdb_path)
    return DatabaseState(None, False)


def _implicit_kind(core_values: Mapping[str, str]) -> str | None:
    """The database kind Core settings name without ``DATABASE_KIND``, or ``None`` when they name none.

    The explicit kind wins over these, as it does in Core. A JSON configuration without a kind is SQLite, like Core's
    own default; unreadable JSON counts as SQLite too, so no conflicting kind is added and Core reports the error.

    >>> _implicit_kind({"POWERCONTEXT_SERVER_DATABASE": '{"kind": "seekdb", "path": "/x"}'})
    'seekdb'
    >>> _implicit_kind({"POWERCONTEXT_SERVER_DATABASE_URL": "sqlite+aiosqlite:////x.db"})
    'sqlite'
    >>> _implicit_kind({}) is None
    True
    """

    raw = core_values.get(DATABASE_JSON_ENV)
    if raw is not None:
        try:
            parsed = json.loads(raw)
        except ValueError:
            return Database.SQLITE.value
        kind = parsed.get("kind", Database.SQLITE.value) if isinstance(parsed, dict) else None
        return kind if isinstance(kind, str) else Database.SQLITE.value
    if f"{DATABASE_SETTING_PREFIX}URL" in core_values:
        return Database.SQLITE.value
    if f"{DATABASE_SETTING_PREFIX}PATH" in core_values:
        return Database.SEEKDB.value
    return None


def plan_database(
    state: DatabaseState,
    *,
    without_seekdb: bool,
    switch_to: Database | None,
    platform: str | None = None,
) -> DatabasePlan:
    """Decide the database for this run; a switch that needs confirmation is returned with ``switching=True``."""

    system = platform or sys.platform
    if state.other_kind is not None:
        if switch_to is not None:
            raise ComponentError(
                f"Core uses the {state.other_kind} database, which pc does not switch; change it in the Core settings"
            )
        return DatabasePlan(None)
    if state.kind is None:
        return _first_database(switch_to or (Database.SQLITE if without_seekdb else Database.SEEKDB), switch_to, system)
    wanted = switch_to or (Database.SQLITE if without_seekdb else None)
    if wanted is None or wanted is state.kind:
        return DatabasePlan(state.kind)
    if switch_to is None:
        # `--without seekdb` on an existing seekdb install is a request to switch; it must be explicit.
        raise ComponentError(_switch_guidance(state, wanted))
    if wanted is Database.SEEKDB and system not in SEEKDB_PLATFORMS:
        raise ComponentError("embedded seekdb runs on Linux and macOS only")
    # Already installed dependencies are not installed again, so a switch also works offline.
    return DatabasePlan(
        wanted, switching=True, install_extras=wanted is Database.SEEKDB and not extras_installed(SEEKDB_EXTRAS)
    )


def _first_database(wanted: Database, explicit: Database | None, system: str) -> DatabasePlan:
    """Pick the database of a first install, falling back to SQLite unless seekdb was asked for by name."""

    if wanted is Database.SQLITE:
        return DatabasePlan(Database.SQLITE)
    if system not in SEEKDB_PLATFORMS:
        if explicit is Database.SEEKDB:
            raise ComponentError("embedded seekdb runs on Linux and macOS only")
        return DatabasePlan(Database.SQLITE, notice="embedded seekdb runs on Linux and macOS only; using SQLite")
    if extras_installed(SEEKDB_EXTRAS):
        return DatabasePlan(Database.SEEKDB)
    if shutil.which("uv") is None:
        if explicit is Database.SEEKDB:
            raise ComponentError("installing seekdb needs uv; install uv or choose --switch-database sqlite")
        return DatabasePlan(Database.SQLITE, notice="seekdb needs uv to install; using SQLite instead")
    return DatabasePlan(Database.SEEKDB, install_extras=True)


def switch_warning(state: DatabaseState, wanted: Database, removed: Sequence[str] = ()) -> str:
    """Explain what a confirmed switch does, so the user knows the old data stays behind.

    ``removed`` names the settings of the current database that the switch deletes from the Core settings.
    """

    back = "Switching back later shows it again."
    if removed:
        back = (
            f"The switch removes {', '.join(removed)} from the Core settings, so switching back later uses the "
            "default location; restore those settings to see the existing data again."
        )
    return (
        f"Core uses {state.describe()}. Switching to {wanted.value} does not migrate anything: the existing data is "
        f"left untouched on disk but is not visible from {wanted.value}. {back}"
    )


def _switch_guidance(state: DatabaseState, wanted: Database) -> str:
    return (
        f"{switch_warning(state, wanted)} To switch anyway, run `pc up --switch-database {wanted.value}` and confirm."
    )


def switch_removals(core_values: Mapping[str, str], wanted: Database) -> list[str]:
    """The database settings that the ``wanted`` database does not accept, which a switch must remove.

    Raises :class:`ComponentError` for a JSON database configuration, which ``pc`` does not rewrite.
    """

    if DATABASE_JSON_ENV in core_values:
        raise ComponentError(
            f"the Core settings configure the database as JSON in {DATABASE_JSON_ENV}, which pc does not rewrite; "
            f"change it to {wanted.value} in the Core settings by hand"
        )
    from powercontext.builtin.persistence.seekdb.profile import SeekDBConfig
    from powercontext.builtin.persistence.sqlite.profile import SQLiteConfig

    accepted = {Database.SQLITE: set(SQLiteConfig.model_fields), Database.SEEKDB: set(SeekDBConfig.model_fields)}
    foreign = (accepted[Database.SQLITE] | accepted[Database.SEEKDB]) - accepted[wanted]
    return sorted(
        name
        for name in core_values
        if name.startswith(DATABASE_SETTING_PREFIX) and name.removeprefix(DATABASE_SETTING_PREFIX).lower() in foreign
    )


def extra_requirements(extras: Sequence[str]) -> list[str]:
    """Return this release's requirements for ``extras``, excluding ``powercontext`` itself."""

    try:
        declared = [Requirement(value) for value in requires("powercontext") or ()]
    except PackageNotFoundError as error:
        raise ComponentError("the powercontext package metadata is missing") from error
    selected: list[str] = []
    for requirement in declared:
        if requirement.marker is None or canonicalize_name(requirement.name) == "powercontext":
            continue
        # Evaluated for this machine, so platform markers such as seekdb's `sys_platform` are already applied.
        if any(requirement.marker.evaluate({"extra": extra}) for extra in extras):
            selected.append(str(requirement).split(";", 1)[0].strip())
    if not selected:
        raise ComponentError(f"this powercontext release declares no {'/'.join(extras)} dependencies")
    return sorted(set(selected))


def extras_installed(extras: Sequence[str]) -> bool:
    """Whether every dependency of ``extras`` is already installed in a matching version."""

    try:
        requirements = [Requirement(value) for value in extra_requirements(extras)]
    except ComponentError:
        return False
    for requirement in requirements:
        try:
            installed = version(requirement.name)
        except PackageNotFoundError:
            return False
        if not requirement.specifier.contains(installed, prereleases=True):
            return False
    return True


def install_extras(extras: Sequence[str], *, python: str | None = None, run: Installer | None = None) -> list[str]:
    """Install the dependencies of ``extras`` with uv into ``python``; return the command that ran."""

    uv = shutil.which("uv")
    if uv is None:
        raise ComponentError(f"installing {'/'.join(extras)} needs uv (https://docs.astral.sh/uv/)")
    command = [uv, "pip", "install", "--python", python or sys.executable, "--no-progress", *extra_requirements(extras)]
    result = (run or _run_installer)(command)
    if result.returncode != 0:
        detail = " ".join(result.stderr.strip().splitlines()[-3:])[:400]
        raise ComponentError(f"installing {'/'.join(extras)} failed" + (f": {detail}" if detail else ""))
    return command


@dataclass(frozen=True)
class PluginPlan:
    source: Path | None
    target: Path
    changed: bool


def plan_knowledge_base(source: Path | None, plugins_root: Path | None = None) -> PluginPlan:
    """Check the plugin folder and whether the installed copy differs, without copying anything."""

    target = (plugins_root or paths.plugins_dir()) / KNOWLEDGE_BASE
    if source is None:
        if (target / "plugin.py").is_file():
            return PluginPlan(None, target, changed=False)
        raise ComponentError(
            "the knowledge-base plugin is not published with the package yet; pass the plugin folder with "
            "`--plugin-source PATH` (for example `plugins/knowledge-base` from a PowerContext checkout)"
        )
    resolved = source.expanduser().resolve()
    if not resolved.is_dir() or not (resolved / "plugin.py").is_file():
        raise ComponentError(f"--plugin-source {source} is not a plugin folder (it has no plugin.py)")
    _reject_links(resolved)
    digest = tree_digest(resolved)
    installed = tree_digest(target) if target.is_dir() and not target.is_symlink() else None
    return PluginPlan(resolved, target, changed=digest != installed)


def install_plugin(plan: PluginPlan) -> None:
    """Copy the plugin next to the plugin directory and rename it into place."""

    if plan.source is None or not plan.changed:
        return
    # Staging sits beside the scanned directory (same file system, so the final rename is atomic).
    plugins_root = plan.target.parent
    staging_root = (
        paths.plugins_staging_dir()
        if plugins_root == paths.plugins_dir()
        else plugins_root.with_name(f"{plugins_root.name}-staging")
    )
    staging_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    plan.target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f"{KNOWLEDGE_BASE}-", dir=staging_root))
    retired = staging_root / f"{staging.name}.old"
    try:
        copied = staging / KNOWLEDGE_BASE
        shutil.copytree(plan.source, copied, symlinks=True, ignore=shutil.ignore_patterns(*_SKIPPED))
        _reject_links(copied)
        if plan.target.exists() or plan.target.is_symlink():
            os.replace(plan.target, retired)
        os.replace(copied, plan.target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(retired, ignore_errors=True)


def tree_digest(root: Path) -> str:
    """Hash file names and contents below ``root``; ``node_modules`` and ``.git`` are not part of a plugin."""

    digest = hashlib.sha256()
    for path in _walk(root):
        digest.update(str(path.relative_to(root)).encode() + b"\0")
        if path.is_symlink():
            digest.update(b"link:" + os.readlink(path).encode())
        elif path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _walk(root: Path) -> list[Path]:
    found: list[Path] = []
    for directory, folders, files in os.walk(root):
        folders[:] = sorted(name for name in folders if name not in _SKIPPED)
        base = Path(directory)
        found.extend(base / name for name in folders)
        found.extend(base / name for name in files)
    return sorted(found)


def _reject_links(root: Path) -> None:
    for path in _walk(root):
        if stat.S_ISLNK(path.lstat().st_mode):
            raise ComponentError(f"the plugin folder contains a symbolic link ({path.relative_to(root)}); copy it out")


def _has_bytes(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _has_entries(path: Path) -> bool:
    try:
        return path.is_dir() and any(path.iterdir())
    except OSError:
        return False


def _size_text(path: Path) -> str:
    try:
        size = (
            path.stat().st_size
            if path.is_file()
            else sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
        )
    except OSError:
        return "size unknown"
    return f"{size / (1024 * 1024):.1f} MB"


__all__ = [
    "DATABASE_KIND_ENV",
    "KNOWLEDGE_BASE",
    "KNOWLEDGE_BASE_EXTRAS",
    "PLUGINS_DIR_ENV",
    "SEEKDB_EXTRAS",
    "ComponentError",
    "Database",
    "DatabasePlan",
    "DatabaseState",
    "PluginPlan",
    "database_state",
    "extra_requirements",
    "extras_installed",
    "install_extras",
    "install_plugin",
    "plan_database",
    "plan_knowledge_base",
    "switch_warning",
    "tree_digest",
]
