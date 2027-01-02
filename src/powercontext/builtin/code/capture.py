# Copyright (c) 2026 OceanBase.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software distributed
# under the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR
# CONDITIONS OF ANY KIND, either express or implied. See the License for the
# specific language governing permissions and limitations under the License.

"""Bounded Git inventories and no-follow capture of actual worktree bytes."""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import json
import os
import re
import selectors
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from powercontext.builtin.code.errors import CodeError
from powercontext.builtin.code.languages import LANGUAGES, language_for_path
from powercontext.builtin.code.models import CodeLimits, CodeRepositoryConfig, relative_path

try:
    import orjson as _orjson_module
except ImportError:  # pragma: no cover - builtin extra always installs orjson.
    _orjson: Any = None
else:
    _orjson = _orjson_module

_EXCLUDED_DIRECTORIES = frozenset({
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".powercontext",
    ".codegraph",
    "dist",
    "build",
    ".next",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
})
_SECRET_PATTERNS = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", ".netrc", ".npmrc")
_SECRET_REGEX = re.compile("|".join(fnmatch.translate(pattern) for pattern in _SECRET_PATTERNS))
_TEXT_SUFFIXES = frozenset(
    extension for language in LANGUAGES.values() for extension in language.extensions
) | frozenset({
    ".md",
    ".rst",
    ".txt",
    ".toml",
    ".yaml",
    ".yml",
    ".json",
    ".ini",
    ".cfg",
    ".mod",
    ".rs",
    ".c",
    ".h",
    ".cpp",
    ".java",
    ".sh",
    ".sql",
})


def source_lines(content: str) -> list[str]:
    """Split physical LF/CRLF source lines without treating Unicode separators as newlines."""
    parts = content.split("\n")
    return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def digest_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def json_bytes(value: Any) -> bytes:
    if _orjson is not None:
        try:
            return _orjson.dumps(value, option=_orjson.OPT_SORT_KEYS)
        except TypeError:
            pass
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def json_loads(raw: bytes | str) -> Any:
    if _orjson is not None:
        return _orjson.loads(raw)
    return json.loads(raw)


def check_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise CodeError("code_timeout")


def write_private(path: Path, content: bytes, *, sync: bool = True) -> None:
    """Create cache-owned files without inheriting a permissive umask."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(content)
        if sync:
            output.flush()
            os.fsync(output.fileno())


def link_or_write_private(source: Path, destination: Path, content: bytes | None = None) -> None:
    """Hardlink an immutable cache file into staging, falling back to a private copy across filesystems."""
    try:
        os.link(source, destination)
    except OSError:
        data = content if content is not None else source.read_bytes()
        write_private(destination, data, sync=False)


@dataclass(frozen=True)
class CapturedFile:
    path: str
    mode: str
    size: int = 0
    sha256: str | None = None
    language: str = "text"
    reason: str | None = None
    git_blob: str | None = None


FileStatEntry = tuple[int, int, int, int, int, str, str, str, str]


_NS_PER_SECOND = 1_000_000_000
# Cover coarse local filesystem timestamps (HFS+/ext3 1s, FAT 2s) and Linux
# CLOCK_REALTIME_COARSE lagging time.time_ns() across a second boundary.
_STAT_TIMESTAMP_SAFETY_SECONDS = 2


def _stat_reuse_boundary_ns(captured_at_ns: int) -> int:
    """Exclusive upper bound on file mtime/ctime for safe stat-based hash reuse."""
    threshold = _STAT_TIMESTAMP_SAFETY_SECONDS * _NS_PER_SECOND
    if captured_at_ns <= threshold:
        return 0
    return ((captured_at_ns // _NS_PER_SECOND) - _STAT_TIMESTAMP_SAFETY_SECONDS) * _NS_PER_SECOND


@dataclass(frozen=True)
class StatReference:
    """Non-identity stat cache for POSIX racy-git fast verification."""

    captured_at_ns: int
    object_format: str
    files: dict[str, FileStatEntry]

    @property
    def safe_before_ns(self) -> int:
        return _stat_reuse_boundary_ns(self.captured_at_ns)


@dataclass
class Capture:
    root: Path
    root_identity: tuple[int, int]
    commit: str | None
    object_format: str
    git_state: str
    dirty: bool
    branch: str | None = None
    files: list[CapturedFile] = field(default_factory=list)
    invalid_paths: int = 0
    index_matches_commit: bool | None = None
    changed_bytes: dict[str, bytes] = field(default_factory=dict)
    captured_at_ns: int = 0
    file_stats: dict[str, FileStatEntry] = field(default_factory=dict)

    def stat_reference(self) -> StatReference:
        return StatReference(
            captured_at_ns=self.captured_at_ns,
            object_format=self.object_format,
            files=self.file_stats,
        )

    def identity(self) -> dict[str, Any]:
        return {
            "root_identity": self.root_identity,
            "commit": self.commit,
            "branch": self.branch,
            "git_object_format": self.object_format,
            "git_state": self.git_state,
            "dirty": self.dirty,
            "files": [
                {
                    "path": item.path,
                    "mode": item.mode,
                    "size": item.size,
                    "sha256": item.sha256,
                    "language": item.language,
                    "reason": item.reason,
                    "git_blob": item.git_blob,
                }
                for item in self.files
            ],
            "invalid_paths": self.invalid_paths,
        }

    @property
    def content_identity(self) -> str:
        return digest_bytes(json_bytes(self.identity()))


def _git(root: Path, arguments: list[str], deadline: float, *, allow_unborn: bool = False) -> bytes:
    check_deadline(deadline)
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    command = [
        "git",
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-C",
        str(root),
        *arguments,
    ]
    try:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment) as process:  # noqa: S603 - fixed Git subcommands without execution hooks.
            try:
                output = _git_output(process, deadline)
                returncode = process.wait(timeout=max(0.01, deadline - time.monotonic()))
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
    except subprocess.TimeoutExpired as error:
        raise CodeError("code_timeout") from error
    except OSError as error:
        raise CodeError("git_unavailable") from error
    if returncode and not (allow_unborn and returncode == 1):
        raise CodeError("repository_unavailable")
    return output


def _git_output(process: subprocess.Popen[bytes], deadline: float) -> bytes:
    if process.stdout is None:
        raise CodeError("git_unavailable")
    result = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            check_deadline(deadline)
            if not selector.select(min(0.1, max(0, deadline - time.monotonic()))):
                continue
            chunk = os.read(process.stdout.fileno(), 128 * 1024)
            if not chunk:
                return bytes(result)
            result.extend(chunk)
            if len(result) > 64 * 1024 * 1024:
                raise CodeError("repository_limit_exceeded")


def _inventory(
    root: Path, config: CodeRepositoryConfig, deadline: float, *, paths: tuple[str, ...] | None = None
) -> tuple[dict[str, tuple[str, str]], int]:
    entries: dict[str, tuple[str, str]] = {}
    invalid = 0
    pathspecs = ["--", *(f":(literal){path}" for path in paths)] if paths else []
    for record in _git(root, ["ls-files", "--stage", "-z", *pathspecs], deadline).split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        mode, object_id, stage = metadata.split(b" ")
        if stage != b"0":
            raise CodeError("workspace_busy", status=409)
        try:
            path = relative_path(raw_path.decode("utf-8"))
        except (UnicodeError, ValueError):
            invalid += 1
            continue
        entries[path] = (mode.decode("ascii"), object_id.decode("ascii"))
    if config.include_untracked:
        for raw_path in _git(root, ["ls-files", "--others", "--exclude-standard", "-z", *pathspecs], deadline).split(
            b"\0"
        ):
            if not raw_path:
                continue
            try:
                entries[relative_path(raw_path.decode("utf-8"))] = ("untracked", "")
            except (UnicodeError, ValueError):
                invalid += 1
    return entries, invalid


@lru_cache(maxsize=16)
def _exclusion_groups(patterns: tuple[str, ...]) -> tuple[frozenset[str], re.Pattern[str] | None]:
    exact = frozenset(pattern for pattern in patterns if not any(char in pattern for char in "*?["))
    globs = tuple(pattern for pattern in patterns if pattern not in exact)
    compiled = re.compile("|".join(fnmatch.translate(pattern) for pattern in globs)) if globs else None
    return exact, compiled


if sys.version_info >= (3, 14):

    def _suffix_lower(name: str) -> str:
        # Matches Python 3.14+ Path(name).suffix.lower() without allocating a Path object per file.
        stripped = name.lstrip(".")
        dot = stripped.rfind(".")
        return stripped[dot:].lower() if dot != -1 else ""

else:

    def _suffix_lower(name: str) -> str:
        # Matches Python <3.14 Path(name).suffix.lower() without allocating a Path object per file.
        dot = name.rfind(".")
        return name[dot:].lower() if 0 < dot < len(name) - 1 else ""


def _excluded(path: str, config: CodeRepositoryConfig) -> str | None:
    parts = path.split("/")
    if len(parts) > 1 and any(part in _EXCLUDED_DIRECTORIES for part in parts[:-1]):
        return "excluded_directory"
    name = parts[-1]
    if _SECRET_REGEX.match(name.lower()) is not None:
        return "credential_file"
    exact, pattern = _exclusion_groups(config.exclude)
    if path in exact or (pattern is not None and pattern.match(path) is not None):
        return "excluded_pattern"
    if _suffix_lower(name) not in _TEXT_SUFFIXES and name not in {"Makefile", "Dockerfile", "LICENSE"}:
        return "unsupported_content"
    return None


class _DirectoryStack:
    """Walk sorted repository paths while opening each directory component once with O_NOFOLLOW."""

    def __init__(self, root_fd: int) -> None:
        self._root_fd = root_fd
        self._parts: list[str] = []
        self._fds: list[int] = []
        self._failed_prefix: tuple[str, ...] | None = None
        self._failed_result: tuple[None, str, int, str] | None = None

    def close(self) -> None:
        for descriptor in reversed(self._fds):
            os.close(descriptor)
        self._fds.clear()
        self._parts.clear()

    def _open_dir(self, dirs: list[str]) -> tuple[int | None, tuple[None, str, int, str] | None]:
        if self._failed_prefix is not None and self._failed_result is not None:
            prefix_len = len(self._failed_prefix)
            if len(dirs) >= prefix_len and tuple(dirs[:prefix_len]) == self._failed_prefix:
                return None, self._failed_result
            self._failed_prefix = None
            self._failed_result = None
        common = 0
        limit_common = min(len(self._parts), len(dirs))
        while common < limit_common and self._parts[common] == dirs[common]:
            common += 1
        while len(self._parts) > common:
            os.close(self._fds.pop())
            self._parts.pop()
        current = self._fds[-1] if self._fds else self._root_fd
        for index in range(common, len(dirs)):
            part = dirs[index]
            try:
                current = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            except OSError as error:
                result = _dir_open_error(error)
                self._failed_prefix = tuple(dirs[: index + 1])
                self._failed_result = result
                return None, result
            self._parts.append(part)
            self._fds.append(current)
        return current, None

    def read_file(
        self,
        path: str,
        limit: int,
        deadline: float,
        *,
        ref_entry: FileStatEntry | None = None,
        ref_safe_before_ns: int | None = None,
    ) -> tuple[bytes | None, str | None, int, str, FileStatEntry | None, os.stat_result | None]:
        parts = path.split("/")
        current, dir_error = self._open_dir(parts[:-1])
        if dir_error is not None or current is None:
            err = dir_error if dir_error is not None else (None, "missing_worktree_file", 0, "missing")
            return err[0], err[1], err[2], err[3], None, None
        filename = parts[-1]
        if ref_entry is not None and ref_safe_before_ns is not None and ref_safe_before_ns > 0:
            try:
                before = os.stat(filename, dir_fd=current, follow_symlinks=False)
            except OSError as error:
                err = _dir_open_error(error)
                return err[0], err[1], err[2], err[3], None, None
            if stat.S_ISLNK(before.st_mode):
                return None, "symlink_or_non_directory", 0, "120000", None, None
            mode = "100755" if before.st_mode & 0o111 else "100644"
            if (
                stat.S_ISREG(before.st_mode)
                and before.st_size <= limit
                and before.st_mtime_ns < ref_safe_before_ns
                and before.st_ctime_ns < ref_safe_before_ns
                and (
                    before.st_dev,
                    before.st_ino,
                    before.st_size,
                    before.st_mtime_ns,
                    before.st_ctime_ns,
                    mode,
                )
                == ref_entry[:6]
            ):
                return None, None, before.st_size, mode, ref_entry, before
        try:
            descriptor = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
        except OSError as error:
            err = _dir_open_error(error)
            return err[0], err[1], err[2], err[3], None, None
        try:
            before = os.fstat(descriptor)
            mode = "100755" if before.st_mode & 0o111 else "100644"
            content, reason, size, actual_mode = _read_descriptor_from_stat(descriptor, before, mode, limit, deadline)
            return content, reason, size, actual_mode, None, before
        finally:
            os.close(descriptor)


def _dir_open_error(error: OSError) -> tuple[None, str, int, str]:
    if error.errno in {errno.ELOOP, errno.ENOTDIR}:
        return None, "symlink_or_non_directory", 0, "120000"
    if error.errno == errno.ENOENT:
        return None, "missing_worktree_file", 0, "missing"
    raise CodeError("repository_read_failed") from error


def _read_relative(root_fd: int, path: str, limit: int, deadline: float) -> tuple[bytes | None, str | None, int, str]:
    """Open each component relative to a trusted directory descriptor."""
    descriptors: list[int] = []
    current = root_fd
    try:
        parts = path.split("/")
        for part in parts[:-1]:
            current = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            descriptors.append(current)
        descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
        descriptors.append(descriptor)
        return _read_descriptor(descriptor, limit, deadline)
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENOTDIR}:
            return None, "symlink_or_non_directory", 0, "120000"
        if error.errno == errno.ENOENT:
            return None, "missing_worktree_file", 0, "missing"
        raise CodeError("repository_read_failed") from error
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _read_descriptor(descriptor: int, limit: int, deadline: float) -> tuple[bytes | None, str | None, int, str]:
    before = os.fstat(descriptor)
    mode = "100755" if before.st_mode & 0o111 else "100644"
    return _read_descriptor_from_stat(descriptor, before, mode, limit, deadline)


def _read_descriptor_from_stat(
    descriptor: int, before: os.stat_result, mode: str, limit: int, deadline: float
) -> tuple[bytes | None, str | None, int, str]:
    if not stat.S_ISREG(before.st_mode):
        return None, "non_regular_file", 0, mode
    if before.st_size > limit:
        return None, "file_too_large", before.st_size, mode
    content = bytearray()
    while len(content) <= limit:
        check_deadline(deadline)
        chunk = os.read(descriptor, min(128 * 1024, limit + 1 - len(content)))
        if not chunk:
            break
        content.extend(chunk)
    after = os.fstat(descriptor)
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
        after.st_size,
        after.st_mtime_ns,
        after.st_ctime_ns,
    ):
        raise CodeError("workspace_busy", status=409)
    if len(content) > limit:
        return None, "file_too_large", len(content), mode
    return bytes(content), None, len(content), mode


def capture_repository(
    config: CodeRepositoryConfig,
    limits: CodeLimits,
    deadline: float,
    *,
    content_dir: Path | None = None,
    previous_sha256: dict[str, str] | None = None,
    known_index_matches_commit: tuple[str | None, str, bool] | None = None,
    stat_reference: StatReference | None = None,
) -> Capture:
    """Capture or verify an inventory, including actual unstaged worktree content."""
    try:
        root = config.root.resolve(strict=True)
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise CodeError("repository_unavailable") from error
    directory_stack = _DirectoryStack(root_fd)
    try:
        # Record the racy-git boundary before scanning worktree files so any edit
        # within the same timestamp tick forces a full byte read on later verification.
        captured_at_ns = time.time_ns()
        rev_lines = _git(root, ["rev-parse", "--show-prefix", "--show-object-format"], deadline).decode().splitlines()
        if len(rev_lines) < 2:
            raise CodeError("repository_unavailable")
        if rev_lines[0].strip():
            raise CodeError("repository_root_required", status=422)
        object_format = rev_lines[1].strip()
        if object_format not in {"sha1", "sha256"}:
            raise CodeError("unsupported_git_object_format")
        commit = (
            _git(root, ["rev-parse", "--verify", "--quiet", "HEAD"], deadline, allow_unborn=True).decode().strip()
            or None
        )
        entries, invalid = _inventory(root, config, deadline)
        root_stat = os.fstat(root_fd)
        capture = Capture(
            root,
            (root_stat.st_dev, root_stat.st_ino),
            commit,
            object_format,
            digest_bytes(json_bytes(entries)),
            False,
            captured_at_ns=captured_at_ns,
        )
        capture.branch = (
            _git(root, ["symbolic-ref", "--quiet", "HEAD"], deadline, allow_unborn=True).decode().strip() or None
        )
        capture.invalid_paths = invalid
        active_stat_ref = (
            stat_reference
            if content_dir is None and stat_reference is not None and stat_reference.object_format == object_format
            else None
        )
        ref_safe_before_ns = active_stat_ref.safe_before_ns if active_stat_ref is not None else None
        capture_safe_before_ns = _stat_reuse_boundary_ns(captured_at_ns)
        included_count = total_bytes = 0
        eligible_paths: set[str] = set()
        for path, (mode, _object_id) in sorted(entries.items()):
            check_deadline(deadline)
            excluded_reason = _excluded(path, config)
            if excluded_reason is None:
                eligible_paths.add(path)
            included = _capture_file(
                directory_stack,
                path,
                mode,
                excluded_reason,
                limits,
                deadline,
                content_dir,
                object_format,
                previous_sha256,
                capture.changed_bytes,
                active_stat_ref,
                ref_safe_before_ns,
                capture_safe_before_ns,
                capture.file_stats,
            )
            capture.files.append(included)
            if included.sha256 is not None:
                included_count += 1
                total_bytes += included.size
                capture.dirty |= mode == "untracked"
            if included_count > limits.max_files or total_bytes > limits.max_source_bytes:
                raise CodeError("repository_limit_exceeded")
        dirty_worktree, index_matches = _dirty(
            capture,
            entries,
            eligible_paths,
            config,
            deadline,
            known_index_matches_commit=known_index_matches_commit,
        )
        capture.dirty |= dirty_worktree
        capture.index_matches_commit = index_matches
        return capture
    finally:
        directory_stack.close()
        os.close(root_fd)


def worktree_digests(
    config: CodeRepositoryConfig, limits: CodeLimits, paths: tuple[str, ...], deadline: float
) -> dict[str, str | None]:
    """Return each path's current SHA-256 as the index would capture it, or `None` when it would not be indexed.

    Eligibility follows a capture: the path must be in the current Git inventory (tracked, or untracked and not
    ignored when the repository includes untracked files), not a symlink or submodule, and not excluded. Only the
    listed files are read, through the same no-follow path walk, so a caller can tell whether specific cited files
    changed without re-capturing the whole repository.
    """
    try:
        root = config.root.resolve(strict=True)
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise CodeError("repository_unavailable") from error
    digests: dict[str, str | None] = {}
    try:
        valid_paths: list[str] = []
        for path in paths:
            try:
                normalized = relative_path(path)
            except ValueError:
                digests[path] = None
                continue
            if normalized == path and _excluded(path, config) is None:
                valid_paths.append(path)
            else:
                digests[path] = None
        if not valid_paths:
            return digests
        scoped_paths = tuple(dict.fromkeys(valid_paths)) if len(valid_paths) <= 256 else None
        inventory, _invalid = _inventory(root, config, deadline, paths=scoped_paths)
        for path in valid_paths:
            check_deadline(deadline)
            mode = inventory.get(path, (None, ""))[0]
            if mode is None or mode in {"120000", "160000"}:
                digests[path] = None
                continue
            content, reason, _size, _mode = _read_relative(root_fd, path, limits.max_file_bytes, deadline)
            reason = reason or _content_reason(content)
            digests[path] = digest_bytes(content) if content is not None and reason is None else None
        return digests
    finally:
        os.close(root_fd)


def _content_reason(content: bytes | None) -> str | None:
    if content is None:
        return None
    if b"\0" in content:
        return "binary_file"
    if content.startswith(b"version https://git-lfs.github.com/spec/v1\n"):
        return "lfs_pointer"
    try:
        content.decode("utf-8")
    except UnicodeError:
        return "unsupported_encoding"
    return None


def _capture_file(
    directory_stack: _DirectoryStack,
    path: str,
    mode: str,
    excluded_reason: str | None,
    limits: CodeLimits,
    deadline: float,
    content_dir: Path | None,
    object_format: str,
    previous_sha256: dict[str, str] | None,
    changed_bytes: dict[str, bytes],
    stat_reference: StatReference | None,
    ref_safe_before_ns: int | None,
    capture_safe_before_ns: int,
    file_stats: dict[str, FileStatEntry],
) -> CapturedFile:
    reason = excluded_reason
    if mode in {"120000", "160000"}:
        reason = "symlink" if mode == "120000" else "submodule"
    if reason:
        return CapturedFile(path, mode, reason=reason)
    ref_entry = stat_reference.files.get(path) if stat_reference is not None else None
    content, reason, size, actual_mode, hit, file_stat = directory_stack.read_file(
        path, limits.max_file_bytes, deadline, ref_entry=ref_entry, ref_safe_before_ns=ref_safe_before_ns
    )
    if hit is not None:
        _, _, _, _, _, _, sha256, blob, language = hit
        if (
            file_stat is not None
            and file_stat.st_mtime_ns < capture_safe_before_ns
            and file_stat.st_ctime_ns < capture_safe_before_ns
        ):
            file_stats[path] = hit
        return CapturedFile(path, actual_mode, size, sha256, language, None, blob)
    language = language_for_path(path)
    reason = reason or _content_reason(content)
    sha256 = digest_bytes(content) if content is not None and reason is None else None
    if content is not None and sha256 is not None:
        if content_dir is not None:
            destination = content_dir / sha256
            if not destination.exists():
                write_private(destination, content, sync=False)
        elif previous_sha256 is not None and previous_sha256.get(path) != sha256 and sha256 not in changed_bytes:
            changed_bytes[sha256] = content
    blob = (
        hashlib.new(object_format, b"blob " + str(size).encode() + b"\0" + content).hexdigest()
        if content is not None and reason is None
        else None
    )
    if (
        file_stat is not None
        and sha256 is not None
        and blob is not None
        and file_stat.st_mtime_ns < capture_safe_before_ns
        and file_stat.st_ctime_ns < capture_safe_before_ns
    ):
        file_stats[path] = (
            file_stat.st_dev,
            file_stat.st_ino,
            file_stat.st_size,
            file_stat.st_mtime_ns,
            file_stat.st_ctime_ns,
            actual_mode,
            sha256,
            blob,
            language,
        )
    return CapturedFile(path, actual_mode, size, sha256, language, reason, blob)


def _dirty(
    capture: Capture,
    entries: dict[str, tuple[str, str]],
    eligible_paths: set[str],
    config: CodeRepositoryConfig,
    deadline: float,
    *,
    known_index_matches_commit: tuple[str | None, str, bool] | None = None,
) -> tuple[bool, bool | None]:
    # git status/diff may invoke worktree clean filters. Compare raw captured blobs
    # with the index and committed tree instead; no repository command executes.
    tracked_count = 0
    for item in capture.files:
        if item.path not in eligible_paths or item.mode in {"120000", "160000"}:
            continue
        tracked_count += 1
        if item.reason == "missing_worktree_file" or (
            item.git_blob is not None and (item.mode, item.git_blob) != entries[item.path]
        ):
            return True, None
    if capture.commit is None:
        matches = tracked_count == 0
        return not matches, matches
    if (
        known_index_matches_commit is not None
        and known_index_matches_commit[0] == capture.commit
        and known_index_matches_commit[1] == capture.git_state
    ):
        matches = known_index_matches_commit[2]
        return not matches, matches
    committed: dict[str, tuple[str, str]] = {}
    for record in _git(capture.root, ["ls-tree", "-r", "-z", capture.commit], deadline).split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        mode, _kind, object_id = metadata.split(b" ")
        if mode in {b"120000", b"160000"}:
            continue
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if path in eligible_paths or _excluded(path, config) is None:
            committed[path] = (mode.decode(), object_id.decode())
    eligible_index = {path: entries[path] for path in eligible_paths if entries[path][0] not in {"120000", "160000"}}
    matches = eligible_index == committed
    return not matches, matches


def compatible_baseline(root: Path, before: Capture | dict[str, Any], after: dict[str, Any], deadline: float) -> bool:
    old = before.identity() if isinstance(before, Capture) else before
    if old.get("branch") != after.get("branch"):
        return False
    left, right = old.get("commit"), after.get("commit")
    if left == right:
        return True
    if left is None or right is None:
        return False
    # merge-base prints a commit only when the old head belongs to current ancestry.
    common = _git(root, ["merge-base", left, right], deadline, allow_unborn=True).decode().strip()
    return common == left
