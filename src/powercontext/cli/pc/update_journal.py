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

"""Bookkeeping for ``pc update``: how PowerContext was installed, the update lock and the per-update journal.

``pc update`` only replaces what ``uv tool install`` put on this machine. Homebrew, PowerContext Desktop, container,
pip and source installs keep their own upgrade path, so for them ``pc update`` prints the matching command and
changes nothing. The method comes from ``<data_dir>/install.json`` when an installer wrote one, and is otherwise
inferred from where this Python environment lives.

Every update gets an id such as ``1.7.0-20261215T153000`` and a private directory ``<data_dir>/updates/<id>/``.
``journal.json`` (``0600``) in it is rewritten after each step, so an interrupted update can be continued with
``pc update --resume`` or undone with ``pc update --rollback <id>``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

from powercontext.cli.pc import paths, profiles
from powercontext.service.environment import (
    ProtectedEnvironmentFileError,
    protect_directory,
    read_protected_file,
    write_protected_file,
)

INSTALL_RECORD_FILE = "install.json"
UPDATES_DIR = "updates"
UPDATE_LOCK_FILE = "update.lock"
JOURNAL_FILE = "journal.json"
JOURNAL_FORMAT = 1
INSTALL_RECORD_FORMAT = 1
DEFAULT_EXTRAS = ("cli", "server")
# Filesystem markers of a container runtime; tests point these elsewhere.
CONTAINER_MARKERS = (Path("/.dockerenv"), Path("/run/.containerenv"))
HOMEBREW_PREFIXES = ("/opt/homebrew/", "/usr/local/Cellar/", "/home/linuxbrew/.linuxbrew/")
_UPDATE_ID = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_]{0,47}-\d{8}T\d{6}(?:-\d{1,3})?")
_EXTRA = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


class InstallMethod(StrEnum):
    UV_TOOL = "uv-tool"
    HOMEBREW = "homebrew"
    DESKTOP = "desktop"
    CONTAINER = "container"
    PIP = "pip"
    SOURCE = "source"


class Status(StrEnum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    ABORTED = "aborted"
    ROLLED_BACK = "rolled_back"
    MIGRATION_FAILED = "migration_failed"
    START_FAILED = "start_failed"
    ROLLBACK_FAILED = "rollback_failed"
    # Going back from a failed update started; the old release may not run yet.
    ROLLING_BACK = "rolling_back"


# Statuses that leave the machine in a state the user still has to finish or undo.
UNFINISHED = frozenset({
    Status.IN_PROGRESS,
    Status.MIGRATION_FAILED,
    Status.START_FAILED,
    Status.ROLLBACK_FAILED,
    Status.ROLLING_BACK,
})
# Steps in the order an update takes them; an interrupted update continues after the last one recorded.
PHASES = ("prepared", "stopped", "checked", "snapshot", "swapped", "database", "core_started", "completed")


class JournalError(Exception):
    """The update journal cannot be read or written; the message never quotes its contents."""


# Install method


@dataclass(frozen=True)
class Installation:
    method: InstallMethod
    python: str
    tool_bin: Path | None
    extras: tuple[str, ...]
    index_url: str | None
    source: str
    detail: str

    def requirement(self, release: str) -> str:
        extras = ",".join(self.extras)
        return f"powercontext[{extras}]=={release}" if extras else f"powercontext=={release}"

    def as_json(self) -> dict[str, object]:
        return {
            "method": self.method.value,
            "source": self.source,
            "python": self.python,
            "tool_bin": str(self.tool_bin) if self.tool_bin is not None else None,
            "extras": list(self.extras),
            "index_url": redact_url(self.index_url),
            "detail": self.detail,
        }


def install_record_path() -> Path:
    return paths.data_dir() / INSTALL_RECORD_FILE


def detect_installation(*, prefix: str | None = None, environ: Mapping[str, str] | None = None) -> Installation:
    """Return how this ``powercontext`` was installed; a recorded ``install.json`` wins over inference."""

    environment = os.environ if environ is None else environ
    root = Path(prefix or sys.prefix)
    recorded = _recorded_installation(root)
    return recorded if recorded is not None else _inferred_installation(root, environment)


def _recorded_installation(root: Path) -> Installation | None:
    try:
        payload = json.loads(install_record_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    record = paths.as_dict(payload)
    method = record.get("method")
    if record.get("format") != INSTALL_RECORD_FORMAT or method not in {item.value for item in InstallMethod}:
        return None
    core = paths.as_dict(record.get("core"))
    receipt = _receipt(root)
    python = core.get("python")
    tool_bin = core.get("tool_bin")
    index_url = record.get("index_url")
    return Installation(
        method=InstallMethod(str(method)),
        python=python if isinstance(python, str) and python else receipt.python or _base_python(),
        tool_bin=Path(tool_bin) if isinstance(tool_bin, str) and tool_bin else receipt.tool_bin,
        extras=_extras(core.get("extras")) or receipt.extras or DEFAULT_EXTRAS,
        index_url=index_url if isinstance(index_url, str) and index_url else receipt.index_url,
        source=INSTALL_RECORD_FILE,
        detail=f"recorded in {install_record_path()}",
    )


def _inferred_installation(root: Path, environment: Mapping[str, str]) -> Installation:
    text = str(root) + os.sep
    parts = root.parts
    base = {"python": _base_python(), "tool_bin": None, "extras": DEFAULT_EXTRAS, "index_url": None}
    if any(marker.exists() for marker in CONTAINER_MARKERS) or (
        environment.get("POWERCONTEXT_HOME") == "/data" and text.startswith("/app/")
    ):
        return Installation(InstallMethod.CONTAINER, source="inferred", detail="running inside a container", **base)
    if "PowerContextManaged" in parts:
        return Installation(InstallMethod.DESKTOP, source="inferred", detail="managed by PowerContext Desktop", **base)
    homebrew = environment.get("HOMEBREW_PREFIX")
    if "Cellar" in parts or text.startswith(HOMEBREW_PREFIXES) or (homebrew and text.startswith(homebrew + os.sep)):
        return Installation(InstallMethod.HOMEBREW, source="inferred", detail=f"Homebrew prefix {root}", **base)
    receipt = _receipt(root)
    if receipt.found:
        return Installation(
            InstallMethod.UV_TOOL,
            python=receipt.python or _base_python(),
            tool_bin=receipt.tool_bin,
            extras=receipt.extras or DEFAULT_EXTRAS,
            index_url=receipt.index_url,
            source="inferred",
            detail=f"uv tool environment {root}",
        )
    if _editable():
        return Installation(InstallMethod.SOURCE, source="inferred", detail="editable source checkout", **base)
    return Installation(InstallMethod.PIP, source="inferred", detail=f"Python environment {root}", **base)


@dataclass(frozen=True)
class _Receipt:
    found: bool = False
    python: str | None = None
    tool_bin: Path | None = None
    extras: tuple[str, ...] = ()
    index_url: str | None = None


def _receipt(root: Path) -> _Receipt:
    """Read uv's ``uv-receipt.toml`` beside a tool environment; unknown fields are ignored."""

    try:
        tool = paths.as_dict(tomllib.loads((root / "uv-receipt.toml").read_text(encoding="utf-8")).get("tool"))
    except (OSError, ValueError):
        return _Receipt()
    extras: tuple[str, ...] = ()
    for requirement in _dicts(tool.get("requirements")):
        if requirement.get("name") == "powercontext":
            extras = _extras(requirement.get("extras"))
    tool_bin = None
    for entrypoint in _dicts(tool.get("entrypoints")):
        location = entrypoint.get("install-path")
        if isinstance(location, str) and location:
            tool_bin = Path(location).parent
            break
    python = tool.get("python")
    index_url = None
    for index in _dicts(paths.as_dict(tool.get("options")).get("index")):
        url = index.get("url")
        if isinstance(url, str) and (index_url is None or index.get("default") is True):
            index_url = url
    return _Receipt(
        found=True,
        python=python if isinstance(python, str) and Path(python).is_absolute() else None,
        tool_bin=tool_bin,
        extras=extras,
        index_url=index_url,
    )


def _dicts(value: object) -> list[dict[str, object]]:
    return [paths.as_dict(item) for item in value] if isinstance(value, list) else []


def _extras(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(sorted({item for item in value if isinstance(item, str) and _EXTRA.fullmatch(item)}))


def _base_python() -> str:
    # The interpreter a virtual environment was created from; uv rebuilds the tool environment on top of it.
    return str(getattr(sys, "_base_executable", None) or sys.executable)


def _editable() -> bool:
    from importlib.metadata import PackageNotFoundError, distribution

    try:
        content = distribution("powercontext").read_text("direct_url.json")
    except PackageNotFoundError:
        return False
    try:
        info = paths.as_dict(paths.as_dict(json.loads(content or "{}")).get("dir_info"))
    except ValueError:
        return False
    return info.get("editable") is True


def upgrade_command(installation: Installation, release: str | None) -> str:
    """Return the command that upgrades an installation ``pc update`` does not manage itself."""

    pinned = release or "<version>"
    method = installation.method
    if method is InstallMethod.HOMEBREW:
        return "brew update && brew upgrade powercontext"
    if method is InstallMethod.DESKTOP:
        return "update PowerContext from PowerContext Desktop (it manages its own Core)"
    if method is InstallMethod.CONTAINER:
        return f"set PC_VERSION={pinned} in the compose .env, then `docker compose pull && docker compose up -d`"
    if method is InstallMethod.SOURCE:
        return "git pull && uv sync  (in your PowerContext checkout)"
    if method is InstallMethod.PIP:
        return f'python -m pip install --upgrade "{installation.requirement(pinned)}"'
    return uv_install_command(installation, pinned)


def uv_install_command(installation: Installation, release: str) -> str:
    index = installation.index_url
    suffix = f" --default-index {redact_url(index)}" if index else ""
    return f'uv tool install --force --python "{installation.python}" "{installation.requirement(release)}"{suffix}'


def redact_url(url: str | None) -> str | None:
    """Drop the user name and password from a URL, so an index with credentials can be shown."""

    if not url:
        return url
    parsed = urlsplit(url)
    if parsed.username is None and parsed.password is None:
        return url
    host = parsed.hostname or ""
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    return urlunsplit((parsed.scheme, f"***@{netloc}", parsed.path, parsed.query, parsed.fragment))


# Locks


def update_lock_path() -> Path:
    return paths.config_dir() / UPDATE_LOCK_FILE


@contextmanager
def update_lock() -> Iterator[None]:
    """Hold ``update.lock`` and then ``pc-up.lock``, so no other update, ``pc up`` or ``pc down`` runs meanwhile."""

    with (
        profiles.exclusive_lock(
            update_lock_path(), timeout=0, busy="another `pc update` is running; wait for it to finish"
        ),
        profiles.exclusive_lock(
            paths.orchestration_lock_path(), timeout=0, busy="`pc up` or `pc down` is running; wait for it and retry"
        ),
    ):
        yield


# Journal


def updates_dir() -> Path:
    return paths.data_dir() / UPDATES_DIR


def new_update_id(release: str, *, now: datetime | None = None) -> str:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%S")
    candidate = f"{release}-{stamp}"
    for attempt in range(1, 1000):
        if not (updates_dir() / candidate).exists():
            return candidate
        candidate = f"{release}-{stamp}-{attempt}"
    raise JournalError("cannot choose a new update id")


def valid_update_id(value: str) -> bool:
    return _UPDATE_ID.fullmatch(value) is not None


@dataclass
class DatabaseRecord:
    kind: str = "none"
    location: str | None = None
    migration: str = "not_required"
    backup: str | None = None
    backup_ref: str | None = None
    recovery_point: str | None = None
    migration_started: bool = False
    # Set by `pc update --rollback` once the database and its migration records are back, so a rerun keeps them.
    restored: bool = False
    # The stopped SQLite files just before `db-migrate apply`; a rollback compares them when no recovery point exists.
    pre_migration_digest: str | None = None


@dataclass
class GatewayRecord:
    registered: bool = False
    was_running: bool = False
    url: str | None = None
    old_binary: str | None = None
    old_sha256: str | None = None
    old_version: str | None = None
    new_binary: str | None = None
    new_sha256: str | None = None
    new_version: str | None = None


@dataclass
class UpdateRecord:
    update_id: str
    from_version: str
    to_version: str
    python: str
    tool_bin: str
    extras: list[str]
    snapshot_dir: str
    index_url: str | None = None
    core_registered: bool = False
    core_was_running: bool = False
    core_env_file: str | None = None
    core_endpoint: str | None = None
    # Core's persisted observability profile; registering Core again must keep it.
    core_observability_home: str | None = None
    migration_consented: bool = False
    database: DatabaseRecord = field(default_factory=DatabaseRecord)
    gateway: GatewayRecord = field(default_factory=GatewayRecord)
    status: str = Status.IN_PROGRESS.value
    phase: str = "prepared"
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    error: str | None = None
    steps: list[dict[str, str]] = field(default_factory=list)
    format: int = JOURNAL_FORMAT

    @property
    def directory(self) -> Path:
        return updates_dir() / self.update_id

    @property
    def unfinished(self) -> bool:
        return self.status in UNFINISHED

    def reached(self, phase: str) -> bool:
        return PHASES.index(self.phase) >= PHASES.index(phase)

    def save(self) -> None:
        directory = self.directory
        directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with suppress(OSError):
            directory.parent.chmod(0o700)
        try:
            protect_directory(directory, create=True)
            content = json.dumps(asdict(self), indent=2, sort_keys=True).encode() + b"\n"
            write_protected_file(directory / JOURNAL_FILE, content)
        except (OSError, ProtectedEnvironmentFileError) as error:
            raise JournalError(f"cannot write the update journal in {directory} ({type(error).__name__})") from error

    def advance(self, phase: str, *, status: Status | None = None, error: str | None = None) -> None:
        """Record that ``phase`` finished (and optionally a new status), then write the journal at once."""

        if phase in PHASES and PHASES.index(phase) > PHASES.index(self.phase):
            self.phase = phase
        if status is not None:
            self.status = status.value
        if error is not None:
            self.error = error
        self.steps.append({"step": phase, "status": self.status, "at": datetime.now(UTC).isoformat()})
        self.save()


def load_record(update_id: str) -> UpdateRecord:
    if not valid_update_id(update_id):
        raise JournalError(f"{update_id!r} is not an update id; `pc update --check --json` lists them")
    path = updates_dir() / update_id / JOURNAL_FILE
    try:
        payload = json.loads(read_protected_file(path).content)
    except FileNotFoundError as error:
        raise JournalError(f"there is no update {update_id} in {updates_dir()}") from error
    except (OSError, ValueError, ProtectedEnvironmentFileError) as error:
        raise JournalError(f"the journal of update {update_id} cannot be read ({type(error).__name__})") from error
    return _record_from(payload, update_id)


def _record_from(payload: object, update_id: str) -> UpdateRecord:
    data = paths.as_dict(payload)
    if data.get("format") != JOURNAL_FORMAT or data.get("update_id") != update_id:
        raise JournalError(f"the journal of update {update_id} has an unknown format")
    try:
        values = cast(dict[str, Any], dict(data))
        values["database"] = DatabaseRecord(**cast(dict[str, Any], paths.as_dict(values.get("database"))))
        values["gateway"] = GatewayRecord(**cast(dict[str, Any], paths.as_dict(values.get("gateway"))))
        record = UpdateRecord(**values)
    except TypeError as error:
        raise JournalError(f"the journal of update {update_id} is incomplete") from error
    if record.phase not in PHASES or record.status not in {item.value for item in Status}:
        raise JournalError(f"the journal of update {update_id} names an unknown step")
    return record


def list_records() -> list[UpdateRecord]:
    """Return every readable update journal, oldest first."""

    records: list[UpdateRecord] = []
    with suppress(OSError):
        for directory in updates_dir().iterdir():
            if directory.is_symlink() or not directory.is_dir() or not valid_update_id(directory.name):
                continue
            with suppress(JournalError):
                records.append(load_record(directory.name))
    return sorted(records, key=lambda record: record.created_at)


def unfinished_records() -> list[UpdateRecord]:
    return [record for record in list_records() if record.unfinished]


def prune(*, keep_latest_completed: bool = True) -> list[str]:
    """Remove finished updates and their snapshots; the newest completed one stays for ``--rollback``.

    Unfinished updates are never removed: they hold the only way back.
    """

    records = list_records()
    completed = [record for record in records if record.status == Status.COMPLETED.value]
    keep = {completed[-1].update_id} if completed and keep_latest_completed else set()
    removed: list[str] = []
    for record in records:
        if record.unfinished or record.update_id in keep:
            continue
        snapshot = Path(record.snapshot_dir)
        if snapshot != record.directory and snapshot.name == record.update_id and not snapshot.is_symlink():
            shutil.rmtree(snapshot, ignore_errors=True)
        shutil.rmtree(record.directory, ignore_errors=True)
        removed.append(record.update_id)
    return removed


__all__ = [
    "CONTAINER_MARKERS",
    "INSTALL_RECORD_FILE",
    "PHASES",
    "UNFINISHED",
    "DatabaseRecord",
    "GatewayRecord",
    "InstallMethod",
    "Installation",
    "JournalError",
    "Status",
    "UpdateRecord",
    "detect_installation",
    "install_record_path",
    "list_records",
    "load_record",
    "new_update_id",
    "prune",
    "redact_url",
    "unfinished_records",
    "update_lock",
    "update_lock_path",
    "updates_dir",
    "upgrade_command",
    "uv_install_command",
    "valid_update_id",
]
