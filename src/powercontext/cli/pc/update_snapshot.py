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

"""What ``pc update`` saves after stopping the services, and how ``pc update --rollback`` puts it back.

A snapshot always holds the Core and Gateway settings, Core's service registration, the old ``pc-gateway`` as
``pc-gateway.prev`` and ``manifest.json`` with the size of every saved item. The database part depends on the backend:

* SQLite: the database itself is saved by ``db-migrate --backup auto``; the snapshot adds a copy of the migration
  record directory ``<db>.pc-migration-state``, which ``--backup auto`` leaves out but a rollback needs.
* Embedded seekdb: ``db-migrate`` cannot back it up, so the snapshot is a cold copy of the whole ``<seekdb>``
  directory and ``<seekdb>.pc-migration-state``, checked by file count and size, taken while Core is stopped.
* OceanBase and shared databases: never migrated automatically; ``oceanbase_steps`` lists what a DBA does instead.

Restoring never deletes first: what is in place is renamed to ``<name>.pc-update-<id>.replaced`` and the saved copy
is staged beside it, checked, and only then renamed into place.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from collections.abc import Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path

from powercontext.service.environment import ProtectedEnvironmentFileError, read_protected_file, write_protected_file

MANIFEST_FILE = "manifest.json"
CORE_ENV_COPY = "core.env"
GATEWAY_ENV_COPY = "gateway.env"
CORE_SERVICE_COPY = "core-service.json"
GATEWAY_SERVICE_COPY = "gateway-service.bin"
GATEWAY_PREVIOUS = "pc-gateway.prev"
DATABASE_DIR = "database"
STATE_SUFFIX = ".pc-migration-state"
BACKUPS_SUFFIX = ".pc-migration-backups"
SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
DATABASE_KIND_ENV = "POWERCONTEXT_SERVER_DATABASE_KIND"
DATABASE_JSON_ENV = "POWERCONTEXT_SERVER_DATABASE"


class SnapshotError(Exception):
    """A snapshot could not be taken, verified or restored; the message names paths, never file contents."""


@dataclass(frozen=True)
class DatabaseTarget:
    """Where Core keeps its data; ``location`` is the SQLite file or the seekdb directory."""

    kind: str
    location: Path | None = None

    @property
    def state_dir(self) -> Path | None:
        return self.location.with_name(self.location.name + STATE_SUFFIX) if self.location is not None else None

    @property
    def backups_dir(self) -> Path | None:
        if self.kind != "sqlite" or self.location is None:
            return None
        return self.location.with_name(self.location.name + BACKUPS_SUFFIX)

    @property
    def local(self) -> bool:
        return self.kind in {"sqlite", "seekdb"} and self.location is not None

    def has_data(self) -> bool:
        if self.kind == "oceanbase":
            return True
        location = self.location
        if location is None:
            return False
        if location.is_dir():
            return any(location.iterdir())
        return location.is_file() and location.stat().st_size > 0

    def size(self) -> int:
        total = 0
        for item in (self.location, self.state_dir):
            if item is not None:
                total += tree_size(item)[1]
        if self.kind == "sqlite" and self.location is not None:
            total += sum(tree_size(Path(str(self.location) + suffix))[1] for suffix in SQLITE_SIDECARS)
        return total


def database_target(environment: Mapping[str, str], data_dir: Path) -> DatabaseTarget:
    """Resolve the database Core's settings point at, the same way Core does; nothing is opened."""

    try:
        from powercontext.server.configuration import server_settings_context
        from powercontext.server.settings import OceanBaseConfig, SeekDBConfig, SQLiteConfig

        with server_settings_context(environment=dict(environment), data_dir=data_dir) as settings:
            database = settings.database
    except Exception:
        return DatabaseTarget(_declared_kind(environment))
    if isinstance(database, SQLiteConfig):
        location = _sqlite_file(database.url)
        return DatabaseTarget("sqlite", location) if location is not None else DatabaseTarget("unsupported")
    if isinstance(database, SeekDBConfig):
        return DatabaseTarget("seekdb", database.path.expanduser().resolve())
    if isinstance(database, OceanBaseConfig):
        return DatabaseTarget("oceanbase")
    return DatabaseTarget("unsupported")


def _declared_kind(environment: Mapping[str, str]) -> str:
    kind = environment.get(DATABASE_KIND_ENV)
    if kind is None:
        with suppress(ValueError, AttributeError):
            kind = json.loads(environment.get(DATABASE_JSON_ENV, "{}")).get("kind")
    return kind if kind in {"sqlite", "seekdb", "oceanbase"} else "unknown"


def _sqlite_file(url: str) -> Path | None:
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    if not parsed.database or parsed.database == ":memory:" or parsed.query:
        return None
    return Path(os.path.abspath(parsed.database))


def oceanbase_steps(env_file: str | None, current: str, target: str, install_command: str) -> list[str]:
    """What an operator does by hand for OceanBase or a shared database; ``pc update`` changes nothing for them."""

    env = f" --env-file {env_file}" if env_file else ""
    return [
        "OceanBase and shared databases are not migrated by `pc update`; ask the DBA to run these steps:",
        "1. stop every Server, Worker and SDK client that writes to this database (all hosts), "
        "and stop this machine's services with `pc down --all`",
        "2. take a backup with the OceanBase tools and keep its reference",
        f"3. upgrade the program: {install_command}",
        "4. on one fixed maintenance host: "
        f"powercontext server db-migrate plan{env} --evidence-dir <dir> --lock-coordination single-host "
        "--backup manual --shared-database",
        "5. apply that exact plan: "
        f"powercontext server db-migrate apply{env} --evidence-dir <dir> --lock-coordination single-host "
        "--backup manual --backup-confirmed --backup-ref <backup> --shared-database "
        "--maintenance-confirmed --plan-id <plan_id> --yes",
        f"6. check `powercontext server db-migrate verify{env} ...` reports server_ready=true, then `pc up`",
        f"(PowerContext {current} -> {target}; see docs/operate/database-migrations.md)",
    ]


# Copying and checking


def tree_size(path: Path) -> tuple[int, int]:
    """Return the number of entries and the bytes of regular files under ``path`` (or of the file itself)."""

    try:
        status = path.lstat()
    except OSError:
        return 0, 0
    if not path.is_dir() or path.is_symlink():
        return 1, status.st_size if path.is_file() and not path.is_symlink() else 0
    files = size = 0
    for directory, directories, names in os.walk(path, followlinks=False):
        for name in [*names, *(item for item in directories if (Path(directory) / item).is_symlink())]:
            item = Path(directory) / name
            files += 1
            with suppress(OSError):
                if item.is_file() and not item.is_symlink():
                    size += item.lstat().st_size
    return files, size


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _copy(source: Path, target: Path) -> dict[str, object]:
    """Copy a file or directory (links stay links) and check the copy has the same entries and bytes."""

    if source.is_dir() and not source.is_symlink():
        shutil.copytree(source, target, symlinks=True)
    else:
        shutil.copy2(source, target, follow_symlinks=False)
    expected, copied = tree_size(source), tree_size(target)
    if expected != copied:
        raise SnapshotError(f"the copy of {source} is incomplete ({copied[0]}/{expected[0]} entries)")
    entry: dict[str, object] = {"source": str(source), "entries": copied[0], "bytes": copied[1]}
    if target.is_file() and not target.is_symlink():
        entry["sha256"] = _sha256(target)
    return entry


@dataclass(frozen=True)
class SnapshotRequest:
    core_env: Path | None
    gateway_env: Path | None
    core_service: Mapping[str, object] | None
    gateway_service: bytes | None
    gateway_binary: Path | None
    database: DatabaseTarget
    copy_database: bool


def take(directory: Path, request: SnapshotRequest) -> dict[str, dict[str, object]]:
    """Save everything a rollback needs into ``directory``; on any failure the partial snapshot is removed."""

    saved: list[Path] = []
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        items = _save(directory, request, saved)
        write_protected_file(directory / MANIFEST_FILE, json.dumps(items, indent=2, sort_keys=True).encode())
    except (OSError, ProtectedEnvironmentFileError, shutil.Error, SnapshotError) as error:
        for path in saved:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        if isinstance(error, SnapshotError):
            raise
        raise SnapshotError(f"the snapshot in {directory} could not be written ({type(error).__name__})") from error
    return items


def _save(directory: Path, request: SnapshotRequest, saved: list[Path]) -> dict[str, dict[str, object]]:
    items: dict[str, dict[str, object]] = {}

    def private(name: str, content: bytes, source: str) -> None:
        target = directory / name
        saved.append(target)
        write_protected_file(target, content)
        items[name] = {"source": source, "entries": 1, "bytes": len(content), "sha256": _sha256(target)}

    for name, source in ((CORE_ENV_COPY, request.core_env), (GATEWAY_ENV_COPY, request.gateway_env)):
        if source is not None and source.exists():
            private(name, read_protected_file(source).content, str(source))
    if request.core_service is not None:
        private(CORE_SERVICE_COPY, json.dumps(dict(request.core_service), sort_keys=True).encode(), "core service")
    if request.gateway_service is not None:
        private(GATEWAY_SERVICE_COPY, request.gateway_service, "gateway service")
    if request.gateway_binary is not None:
        target = directory / GATEWAY_PREVIOUS
        saved.append(target)
        items[GATEWAY_PREVIOUS] = _copy(request.gateway_binary, target)
    items.update(_save_database(directory, request, saved))
    return items


def _save_database(directory: Path, request: SnapshotRequest, saved: list[Path]) -> dict[str, dict[str, object]]:
    database = request.database
    if not database.local or database.location is None:
        return {}
    root = directory / DATABASE_DIR
    saved.append(root)
    root.mkdir(mode=0o700, exist_ok=True)
    sources = [database.state_dir]
    if request.copy_database and database.kind == "seekdb":
        sources.insert(0, database.location)
    return {
        f"{DATABASE_DIR}/{source.name}": _copy(source, root / source.name)
        for source in sources
        if source is not None and source.exists()
    }


def verify(directory: Path) -> dict[str, dict[str, object]]:
    """Re-check every saved item against ``manifest.json`` before anything is restored from it."""

    try:
        raw = json.loads(read_protected_file(directory / MANIFEST_FILE, max_bytes=4 * 1024 * 1024).content)
    except (OSError, ValueError, ProtectedEnvironmentFileError) as error:
        raise SnapshotError(f"the snapshot in {directory} has no readable manifest") from error
    if not isinstance(raw, dict):
        raise SnapshotError(f"the snapshot manifest in {directory} is not valid")
    items: dict[str, dict[str, object]] = {}
    for name, entry in raw.items():
        if (
            not isinstance(entry, dict)
            or not isinstance(name, str)
            or ".." in Path(name).parts
            or Path(name).is_absolute()
        ):
            raise SnapshotError(f"the snapshot manifest in {directory} is not valid")
        path = directory / name
        if tree_size(path) != (entry.get("entries"), entry.get("bytes")):
            raise SnapshotError(f"{path} is missing or changed since the snapshot was taken")
        digest = entry.get("sha256")
        if isinstance(digest, str) and _sha256(path) != digest:
            raise SnapshotError(f"{path} changed since the snapshot was taken")
        items[name] = entry
    return items


# Restoring


def preserved_name(target: Path, update_id: str) -> Path:
    """Return a free ``<name>.pc-update-<id>.replaced`` path beside ``target``."""

    candidate = target.with_name(f"{target.name}.pc-update-{update_id}.replaced")
    counter = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = target.with_name(f"{target.name}.pc-update-{update_id}.replaced-{counter}")
        counter += 1
    return candidate


def restore(saved: Path, target: Path, update_id: str) -> Path | None:
    """Put ``saved`` at ``target``: stage a checked copy beside it, rename what is there aside, then rename in.

    Returns where the previous content was moved (``None`` when there was none).
    """

    staging = target.with_name(f".{target.name}.pc-update-{update_id}.restoring")
    if staging.exists() or staging.is_symlink():
        _remove(staging)
    _copy(saved, staging)
    preserved = None
    if target.exists() or target.is_symlink():
        preserved = preserved_name(target, update_id)
        os.replace(target, preserved)
    os.replace(staging, target)
    return preserved


def set_aside(target: Path, update_id: str) -> Path | None:
    """Rename ``target`` out of the way (never delete it); return the new name."""

    if not (target.exists() or target.is_symlink()):
        return None
    preserved = preserved_name(target, update_id)
    os.replace(target, preserved)
    return preserved


def restore_sqlite(recovery_point: Path, database: Path, update_id: str) -> list[Path]:
    """Copy a ``db-migrate`` SQLite recovery point back over the database, keeping the current files aside."""

    if not recovery_point_intact(recovery_point):
        raise SnapshotError(f"the SQLite recovery point {recovery_point} is missing or changed")
    staging = database.with_name(f".{database.name}.pc-update-{update_id}.restoring")
    _remove(staging)
    # Created private before SQLite writes a single page into it.
    os.close(os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600))
    try:
        _copy_sqlite(recovery_point, staging)
    except BaseException:
        _remove(staging)
        raise
    moved = [moved for item in (database, *_sidecars(database)) if (moved := set_aside(item, update_id)) is not None]
    os.replace(staging, database)
    return moved


def _copy_sqlite(recovery_point: Path, staging: Path) -> None:
    source_uri = recovery_point.as_uri() + "?mode=ro&immutable=1"
    try:
        with (
            closing(sqlite3.connect(source_uri, uri=True)) as source,
            closing(sqlite3.connect(staging)) as copy,
        ):
            source.backup(copy)
            if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise SnapshotError(f"the copy of {recovery_point} failed SQLite's integrity check")
    except sqlite3.Error as error:
        raise SnapshotError(f"the SQLite recovery point {recovery_point} cannot be read") from error


def recovery_point_intact(recovery_point: Path) -> bool:
    """Whether a ``db-migrate`` SQLite recovery point still matches the checksum in its ``<id>.json`` manifest."""

    manifest = recovery_point.with_suffix(".json")
    try:
        record = json.loads(manifest.read_text(encoding="utf-8"))
        location = Path(str(record.get("location"))).resolve()
        return (
            recovery_point.is_file()
            and location == recovery_point.resolve()
            and _sha256(recovery_point) == record.get("checksum")
        )
    except (OSError, ValueError, AttributeError):
        return False


def sqlite_digest(database: Path) -> str:
    """Identify the bytes of a stopped SQLite database and which of its sidecar files exist; nothing is opened.

    Raises :class:`SnapshotError` when a file cannot be read.
    """

    combined = hashlib.sha256()
    for path in (database, *_sidecars(database)):
        try:
            content = _sha256(path) if path.is_file() and not path.is_symlink() else None
            present = path.exists() or path.is_symlink()
        except OSError as error:
            raise SnapshotError(f"{path} cannot be read ({type(error).__name__})") from error
        state = content or ("other" if present else "absent")
        combined.update(f"{path.name}\0{state}\n".encode())
    return combined.hexdigest()


def _sidecars(database: Path) -> list[Path]:
    return [Path(str(database) + suffix) for suffix in SQLITE_SIDECARS]


def find_recovery_point(target: DatabaseTarget, *, since_ns: int) -> Path | None:
    """Return the newest SQLite recovery point ``db-migrate --backup auto`` wrote after ``since_ns``.

    Its manifest's checksum must still match the file.
    """

    directory = target.backups_dir
    if directory is None:
        return None
    candidates: list[tuple[int, Path]] = []
    with suppress(OSError):
        for manifest in directory.glob("*.json"):
            status = manifest.stat()
            if status.st_mtime_ns < since_ns:
                continue
            with suppress(OSError, ValueError, AttributeError):
                location = Path(str(json.loads(manifest.read_text(encoding="utf-8")).get("location")))
                if location.with_suffix(".json") == manifest and recovery_point_intact(location):
                    candidates.append((status.st_mtime_ns, location))
    return max(candidates)[1] if candidates else None


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


__all__ = [
    "CORE_ENV_COPY",
    "CORE_SERVICE_COPY",
    "DATABASE_DIR",
    "GATEWAY_ENV_COPY",
    "GATEWAY_PREVIOUS",
    "GATEWAY_SERVICE_COPY",
    "MANIFEST_FILE",
    "DatabaseTarget",
    "SnapshotError",
    "SnapshotRequest",
    "database_target",
    "find_recovery_point",
    "oceanbase_steps",
    "preserved_name",
    "recovery_point_intact",
    "restore",
    "restore_sqlite",
    "set_aside",
    "sqlite_digest",
    "take",
    "tree_size",
    "verify",
]
