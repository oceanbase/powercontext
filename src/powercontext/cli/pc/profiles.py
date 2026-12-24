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

"""The two private profiles ``pc`` writes: one for Core and one for the Gateway.

They stay separate because Core copies every non-``POWERCONTEXT_SERVER_*`` assignment of its environment file into
its own process environment, so a shared file would hand the Gateway's upstream key to Core and its child processes.

Every change is published as a new immutable ``0600`` file, ``revisions/<kind>-<sha16>.env``, and ``state.json``
names the active one. A registered Core service pins the identity of its environment file and refuses to start once
that file changes, so Core only ever moves to a new revision through ``ServiceController.configure``, which can roll
back. The previous three revisions of each kind are kept as backups.

``pc`` owns only the lines between ``# >>> pc managed >>>`` and ``# <<< pc managed <<<``. Comments and assignments
outside the block are carried into each revision unchanged; a managed setting that already appears outside the block
is rewritten where it is, so a name never appears twice.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from powercontext.cli.pc import paths
from powercontext.env_file import EnvironmentFileError, parse_environment
from powercontext.service.environment import (
    ProtectedEnvironmentFileError,
    ensure_protected_file,
    protect_directory,
    read_protected_file,
    write_protected_file,
)

MANAGED_BEGIN = "# >>> pc managed >>>"
MANAGED_END = "# <<< pc managed <<<"
CONFIG_VERSION = "1"
BACKUP_REVISIONS = 3
LOCK_FILE = ".state.lock"
LOCK_TIMEOUT = 30.0
_LOCAL_LOCK = threading.RLock()
_LOCK_DEPTH = [0]
# The Gateway's own default (compatible) must stay in force; advanced users set these in the environment instead.
FORBIDDEN_NAMES = frozenset({"PC_GATEWAY_TARGET_BINDING", "PC_GATEWAY_UPSTREAM_PROFILE"})

_ASSIGNMENT = re.compile(r"^[ \t]*(?P<export>export[ \t]+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)=")
_METADATA_NAME = re.compile(r"[a-z][a-z0-9-]*")


class ProfileError(Exception):
    """A profile that ``pc`` cannot read or update safely; the message never quotes file contents."""


class ProfileConflictError(ProfileError):
    """Another ``pc`` changed the active profile after this one read it, so this update was not saved."""


class _Unset(Enum):
    UNSET = "unset"


_UNSET = _Unset.UNSET


class ProfileDamagedError(ProfileError):
    """A readable profile whose content no longer parses, so it can only be repaired or rebuilt."""

    def __init__(self, message: str, path: Path) -> None:
        super().__init__(message)
        self.path = path


@dataclass(frozen=True)
class Profile:
    """The current content of one profile and the file it came from (``None`` when there is none yet)."""

    kind: str
    source: Path | None
    content: str
    values: Mapping[str, str]


def load_profile(kind: str, source: Path | None = None) -> Profile:
    """Read the active profile of ``kind``, or ``source`` when given, through the protected-file checks."""

    path = source or (paths.core_env_path() if kind == "core" else paths.gateway_env_path())
    try:
        path.lstat()
    except FileNotFoundError:
        return Profile(kind, None, "", {})
    except OSError as error:
        raise ProfileError(f"cannot read {path}: {error.strerror or 'unreadable'}") from error
    try:
        content = read_protected_file(path).content.decode("utf-8")
    except ProtectedEnvironmentFileError as error:
        raise ProfileError(
            f"{path} must be a regular file owned by you and readable only by you (chmod 600): {error}"
        ) from error
    except UnicodeError as error:
        raise ProfileError(f"{path} is not valid UTF-8") from error
    except OSError as error:
        raise ProfileError(f"cannot read {path}: {error.strerror or 'unreadable'}") from error
    try:
        values = _parse(content, path)
    except ProfileError as error:
        raise ProfileDamagedError(str(error), path) from error
    return Profile(kind, path, content, values)


def update_document(content: str, updates: Mapping[str, str | None], metadata: Mapping[str, str]) -> str:
    """Set or remove ``updates`` and rewrite the managed block, keeping every other line as it was.

    >>> document = "# mine\\nKEEP=1\\nB=old\\n"
    >>> print(update_document(document, {"A": "x y", "B": "new"}, {"pc-config-version": "1"}), end="")
    # mine
    KEEP=1
    B=new
    # >>> pc managed >>>
    # pc-config-version=1
    A='x y'
    # <<< pc managed <<<
    """

    forbidden = FORBIDDEN_NAMES.intersection(updates)
    if forbidden:
        raise ProfileError(f"pc does not write {', '.join(sorted(forbidden))}")
    for name, value in metadata.items():
        if _METADATA_NAME.fullmatch(name) is None or any(character in value for character in "\r\n"):
            raise ProfileError("invalid profile metadata")
    _parse(content, None)
    records = _records(content)
    begins = [index for index, (name, raw) in enumerate(records) if name is None and raw.strip() == MANAGED_BEGIN]
    ends = [index for index, (name, raw) in enumerate(records) if name is None and raw.strip() == MANAGED_END]
    if len(begins) != len(ends) or len(begins) > 1 or (begins and ends[0] < begins[0]):
        raise ProfileError(f"the profile has mismatched or repeated `{MANAGED_BEGIN}` markers")

    pending = dict(updates)
    if begins:
        before, block, after = records[: begins[0]], records[begins[0] + 1 : ends[0]], records[ends[0] + 1 :]
    else:
        before, block, after = records, [], []
    outside = [_rewrite(record, pending) for record in (*before, *after)]
    kept = [_rewrite(record, pending) for record in block if record[0] is not None]
    kept.extend(f"{name}={shlex.quote(value)}\n" for name, value in pending.items() if value is not None)
    block_lines = [line for line in kept if line]
    # Metadata lives only in the managed block, so it gets one even when every setting was rewritten in place.
    if block_lines or begins or metadata:
        block_lines = [
            f"{MANAGED_BEGIN}\n",
            *(f"# {name}={value}\n" for name, value in metadata.items()),
            *block_lines,
            f"{MANAGED_END}\n",
        ]
    head = "".join(outside[: len(before)])
    tail = "".join(outside[len(before) :])
    if head and not head.endswith("\n"):
        head += "\n"
    result = head + "".join(block_lines) + tail
    _parse(result, None)
    return result


class LockBusyError(ProfileError):
    """Another ``pc`` (or service) operation holds the lock."""


@contextmanager
def exclusive_lock(path: Path, *, timeout: float = 10.0, busy: str | None = None) -> Iterator[None]:
    """Hold an exclusive lock on ``path`` (created ``0600``); ``timeout=0`` fails at once when it is taken.

    For the locks around whole operations (``pc-up.lock``, the Gateway service lock); ``state.json`` and
    ``revisions/`` use :func:`state_lock`.
    """

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(
        path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600
    )
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                _lock_once(descriptor)
            except OSError:
                if time.monotonic() >= deadline:
                    raise LockBusyError(busy or "another pc operation is still running; try again") from None
                time.sleep(0.05)
            else:
                break
        try:
            yield
        finally:
            _release(descriptor)
    finally:
        os.close(descriptor)


def update_state(change: Callable[[dict[str, object]], None]) -> dict[str, object]:
    """Apply ``change`` to ``state.json`` under :func:`state_lock` and write it back as a private file."""

    with state_lock():
        state = paths.read_state()
        change(state)
        state["version"] = 1
        ensure_private_config_dir()
        try:
            write_protected_file(paths.state_path(), (json.dumps(state, indent=2, sort_keys=True) + "\n").encode())
        except (OSError, ProtectedEnvironmentFileError) as error:
            raise ProfileError(f"cannot write {paths.state_path()}: {error}") from error
    return state


@contextmanager
def state_lock(*, timeout: float = LOCK_TIMEOUT) -> Iterator[None]:
    """Hold the exclusive ``.state.lock`` of the configuration directory; nested use in one process is free.

    Every change to ``revisions/`` and ``state.json`` happens under this lock, so one ``pc`` cannot prune the
    revision another one has just published but not activated yet.
    """

    with _LOCAL_LOCK:
        if _LOCK_DEPTH[0]:
            _LOCK_DEPTH[0] += 1
            try:
                yield
            finally:
                _LOCK_DEPTH[0] -= 1
            return
        ensure_private_config_dir()
        path = paths.config_dir() / LOCK_FILE
        try:
            ensure_protected_file(path)
            descriptor = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        except (OSError, ProtectedEnvironmentFileError) as error:
            raise ProfileError(f"cannot open {path}: {error}") from error
        try:
            _acquire(descriptor, timeout)
            _LOCK_DEPTH[0] = 1
            try:
                yield
            finally:
                _LOCK_DEPTH[0] = 0
                _release(descriptor)
        finally:
            os.close(descriptor)


def current_version(kind: str) -> str | None:
    """Identify the active ``kind`` profile: its revision name, a hash of the plain file, or ``None`` without one.

    Revisions are immutable and named by their content, so the name alone identifies them.
    """

    revision = paths.active_revision(kind)
    if revision is not None:
        return f"revision:{revision.name}"
    legacy = paths.legacy_env_path(kind)
    try:
        content = read_protected_file(legacy).content
    except FileNotFoundError:
        return None
    except (OSError, ProtectedEnvironmentFileError):
        return f"unreadable:{legacy.name}"
    return f"file:{hashlib.sha256(content).hexdigest()}"


def commit(
    kind: str,
    content: str,
    *,
    keep: Iterable[Path | None] = (),
    expected: str | None | _Unset = _UNSET,
) -> Path:
    """Publish ``content``, make it the active ``kind`` profile and prune old revisions, as one locked step.

    ``expected`` is the :func:`current_version` the update was based on; when the active profile has changed since,
    nothing is written and :class:`ProfileConflictError` is raised, so a concurrent change is never undone silently.
    """

    with state_lock():
        if expected is not _UNSET and current_version(kind) != expected:
            raise ProfileConflictError(
                "the settings were changed by another pc command while this one ran; nothing was saved, run it again"
            )
        revision = _publish(kind, content)
        activate(kind, revision)
        prune(kind, keep)
    return revision


def managed_metadata(content: str) -> dict[str, str]:
    """Read the ``# name=value`` lines of the managed block, so an update can keep what it does not change."""

    metadata: dict[str, str] = {}
    inside = False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped == MANAGED_BEGIN:
            inside = True
        elif stripped == MANAGED_END:
            inside = False
        elif inside and stripped.startswith("# ") and "=" in stripped:
            name, value = stripped[2:].split("=", 1)
            if _METADATA_NAME.fullmatch(name):
                metadata[name] = value
    return metadata


def publish(kind: str, content: str) -> Path:
    """Write ``content`` as an immutable revision and return its path; identical content reuses the file."""

    with state_lock():
        return _publish(kind, content)


def _publish(kind: str, content: str) -> Path:
    encoded = content.encode("utf-8")
    path = paths.revisions_dir() / f"{kind}-{hashlib.sha256(encoded).hexdigest()[:16]}.env"
    if path.exists() or path.is_symlink():
        try:
            existing = read_protected_file(path).content
        except (OSError, ProtectedEnvironmentFileError) as error:
            raise ProfileError(f"the existing revision {path} is not a private regular file") from error
        if existing != encoded:
            raise ProfileError(f"the existing revision {path} has different content; remove it and retry")
        # Never touch a reused revision: a registered service pins its identity, modification time included. Once
        # activated it is protected by `prune` as the active revision, inside the same lock.
        return path
    try:
        write_protected_file(path, encoded)
    except (OSError, ProtectedEnvironmentFileError) as error:
        raise ProfileError(f"cannot write {path}: {error}") from error
    return path


def activate(kind: str, revision: Path | None) -> None:
    """Record ``revision`` as the active profile of ``kind``; ``None`` falls back to the plain file again."""

    with state_lock():
        _activate(kind, revision)


def _activate(kind: str, revision: Path | None) -> None:
    state: dict[str, object] = {}
    with suppress(OSError, ValueError):
        loaded = json.loads(paths.state_path().read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            state = {key: value for key, value in loaded.items() if isinstance(key, str)}
    state["version"] = 1
    if revision is None:
        state.pop(kind, None)
    else:
        if revision.parent != paths.revisions_dir():
            raise ProfileError("only published revisions can be activated")
        try:
            regular = stat.S_ISREG(revision.lstat().st_mode)
        except OSError:
            regular = False
        if not regular:
            raise ProfileError(f"the revision {revision} disappeared before it could be activated; run pc again")
        state[kind] = revision.name
    ensure_private_config_dir()
    try:
        write_protected_file(paths.state_path(), (json.dumps(state, indent=2, sort_keys=True) + "\n").encode())
    except (OSError, ProtectedEnvironmentFileError) as error:
        raise ProfileError(f"cannot write {paths.state_path()}: {error}") from error


def prune(kind: str, keep: Iterable[Path | None] = ()) -> None:
    """Delete revisions of ``kind`` beyond the active one, ``keep`` and the newest backups."""

    with state_lock():
        _prune(kind, keep)


def _prune(kind: str, keep: Iterable[Path | None]) -> None:
    # The active revision is read again here, under the lock, so a concurrent activation is always protected.
    protected = {Path(os.path.abspath(path)) for path in (*keep, paths.active_revision(kind)) if path is not None}
    candidates: list[tuple[int, Path]] = []
    with suppress(OSError):
        for path in paths.revisions_dir().glob(f"{kind}-*.env"):
            status = path.lstat()
            if stat.S_ISREG(status.st_mode) and Path(os.path.abspath(path)) not in protected:
                candidates.append((status.st_mtime_ns, path))
    for _modified, path in sorted(candidates, reverse=True)[BACKUP_REVISIONS:]:
        with suppress(OSError):
            path.unlink()


def ensure_private_config_dir() -> bool:
    """Create the configuration directory as ``0700``, or tighten an existing one; report whether it changed."""

    directory = paths.config_dir()
    try:
        status = directory.lstat()
    except FileNotFoundError:
        try:
            protect_directory(directory, create=True)
        except (OSError, ProtectedEnvironmentFileError) as error:
            raise ProfileError(f"cannot create {directory}: {error}") from error
        return False
    except OSError as error:
        raise ProfileError(f"cannot inspect {directory}: {error.strerror or 'unreadable'}") from error
    changed = False
    if (
        os.name != "nt"
        and stat.S_ISDIR(status.st_mode)
        and status.st_uid == os.getuid()
        and status.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
    ):
        try:
            directory.chmod(0o700)
        except OSError as error:
            raise ProfileError(f"cannot make {directory} private: {error.strerror or 'denied'}") from error
        changed = True
    try:
        protect_directory(directory)
    except (OSError, ProtectedEnvironmentFileError) as error:
        raise ProfileError(f"{directory} must be a private directory owned by you: {error}") from error
    return changed


def _acquire(descriptor: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            _lock_once(descriptor)
        except OSError:
            if time.monotonic() >= deadline:
                raise ProfileError("another pc command is changing the configuration; try again") from None
            time.sleep(0.05)
        else:
            return


if sys.platform == "win32":
    import msvcrt

    def _lock_once(descriptor: int) -> None:
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)

    def _release(descriptor: int) -> None:
        with suppress(OSError):
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock_once(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _release(descriptor: int) -> None:
        with suppress(OSError):
            fcntl.flock(descriptor, fcntl.LOCK_UN)


def _parse(content: str, path: Path | None) -> dict[str, str]:
    try:
        return parse_environment(content, source=str(path) if path is not None else "profile")
    except EnvironmentFileError as error:
        # Keep only the location: the parser may quote part of a line that holds a secret.
        raise ProfileError(str(error).split(": ", 1)[0]) from error


def _records(content: str) -> list[tuple[str | None, str]]:
    """Split a valid document into comment/blank lines and whole (possibly multi-line) assignments."""

    lines = content.splitlines(keepends=True)
    records: list[tuple[str | None, str]] = []
    index = 0
    while index < len(lines):
        match = _ASSIGNMENT.match(lines[index])
        if match is None:
            records.append((None, lines[index]))
            index += 1
            continue
        end = index
        while True:
            chunk = "".join(lines[index : end + 1])
            try:
                parse_environment(chunk)
            except EnvironmentFileError:
                if end + 1 >= len(lines):
                    raise
                end += 1
            else:
                break
        records.append((match.group("name"), chunk))
        index = end + 1
    return records


def _rewrite(record: tuple[str | None, str], pending: dict[str, str | None]) -> str:
    name, raw = record
    if name is None or name not in pending:
        return raw
    value = pending.pop(name)
    if value is None:
        return ""
    match = _ASSIGNMENT.match(raw)
    export = (match.group("export") or "") if match is not None else ""
    newline = "\r\n" if raw.endswith("\r\n") else "\n"
    return f"{export}{name}={shlex.quote(value)}{newline}"


__all__ = [
    "BACKUP_REVISIONS",
    "FORBIDDEN_NAMES",
    "MANAGED_BEGIN",
    "MANAGED_END",
    "LockBusyError",
    "Profile",
    "ProfileConflictError",
    "ProfileDamagedError",
    "ProfileError",
    "activate",
    "commit",
    "current_version",
    "ensure_private_config_dir",
    "exclusive_lock",
    "load_profile",
    "managed_metadata",
    "prune",
    "publish",
    "state_lock",
    "update_document",
    "update_state",
]
