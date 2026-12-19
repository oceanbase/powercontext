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

"""The ledger of what ``pc link`` wrote, and the careful file and agent-CLI operations behind it.

Every file and MCP entry that ``pc`` creates is recorded in ``links.json``, a private ``0600`` file that is never
read or replaced through a symbolic link. ``pc unlink`` undoes only recorded entries, and only while they are still
the way ``pc`` left them: a file whose SHA-256 changed, or an MCP server that now points somewhere else, belongs to
the user and stays.

Only ``pc`` writes ``links.json``; Desktop may parse it read-only, and a reader that meets an unknown
``schema_version`` must treat the file as read-only. An MCP record keeps the canonical configuration directory of the
agent instance it was added to (``config_root``), and ``pc`` points the agent CLI at that directory, never at whatever
the current shell selects. Filesystem identities are not stored; a reader that needs them stats ``config_root``.

Agent CLIs are run with fixed arguments that never contain a secret, and their output is never echoed: some of them
print the headers of other MCP servers.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from powercontext.service.environment import (
    ProtectedEnvironmentFileError,
    protect_directory,
    read_protected_file,
    write_protected_file,
)

SCHEMA_VERSION = 1
FILE = "file"
MCP_CLI = "mcp-cli"
KINDS = (FILE, MCP_CLI)
CLI_TIMEOUT_SECONDS = 60
MAX_LEDGER_BYTES = 1024 * 1024
_DETAIL_LIMIT = 200


class LinkError(Exception):
    """A problem worth telling the user about. Messages never include file contents, CLI output or secrets."""


@dataclass(frozen=True)
class LinkRecord:
    """One thing ``pc link`` created: a file (``path`` + ``sha256``) or an MCP entry (``name`` + ``cli``)."""

    agent: str
    kind: str
    created_at: str
    path: str | None = None
    name: str | None = None
    cli: str | None = None
    sha256: str | None = None
    url: str | None = None
    # MCP records only: the resolved configuration directory of the agent instance. ``None`` in records that predate it.
    config_root: str | None = None

    @property
    def target(self) -> tuple[str, str, str | None, str | None, str | None, str | None]:
        return (self.agent, self.kind, self.path, self.name, self.cli, self.config_root)

    def as_dict(self) -> dict[str, str | None]:
        return asdict(self)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def load(path: Path) -> list[LinkRecord]:
    """Read the ledger; a missing ledger is empty. A damaged one is an error, so its records are never lost."""

    try:
        content = read_protected_file(path, max_bytes=MAX_LEDGER_BYTES).content
    except FileNotFoundError:
        return []
    except ProtectedEnvironmentFileError as error:
        raise LinkError(f"cannot use {path}: {error}") from error  # noqa: TRY003
    except OSError as error:
        raise LinkError(f"cannot read {path}: {error.strerror or error}") from error  # noqa: TRY003
    try:
        payload = json.loads(content.decode("utf-8"))
        entries = payload.get("links") if isinstance(payload, dict) else None
        if not isinstance(entries, list) or payload.get("schema_version") != SCHEMA_VERSION:
            raise TypeError  # noqa: TRY301
        return [_record(entry) for entry in entries]
    except (UnicodeDecodeError, ValueError, TypeError) as error:
        raise LinkError(  # noqa: TRY003
            f"{path} is not a ledger this pc understands; nothing was changed. Fix or move it, then rerun"
        ) from error


def _record(entry: object) -> LinkRecord:
    """Read one entry; a field this pc does not know is ignored, and a missing optional field is ``None``."""

    if not isinstance(entry, dict):
        raise TypeError
    fields: dict[str, str | None] = {}
    for name in LinkRecord.__dataclass_fields__:
        value = entry.get(name)
        if value is not None and not isinstance(value, str):
            raise TypeError
        fields[name] = value
    agent, kind, created_at = fields.pop("agent"), fields.pop("kind"), fields.pop("created_at")
    if not agent or not created_at or kind not in KINDS:
        raise ValueError
    record = LinkRecord(agent, kind, created_at, **fields)
    if record.kind == FILE and not (record.path and record.sha256):
        raise ValueError
    if record.kind == MCP_CLI and not (record.name and record.cli):
        raise ValueError
    return record


def save(path: Path, records: list[LinkRecord]) -> None:
    payload = {"schema_version": SCHEMA_VERSION, "links": [record.as_dict() for record in records]}
    content = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    try:
        write_protected_file(path, content)
    except ProtectedEnvironmentFileError as error:
        raise LinkError(f"cannot write {path}: {error}") from error  # noqa: TRY003
    except OSError as error:
        raise LinkError(f"cannot write {path}: {error.strerror or error}") from error  # noqa: TRY003


def ensure_writable(path: Path) -> None:
    """Fail before any change when the ledger could not record it afterwards."""

    try:
        protect_directory(path.parent, create=True)
    except ProtectedEnvironmentFileError as error:
        raise LinkError(f"cannot keep the link ledger in {path.parent}: {error}") from error  # noqa: TRY003
    except OSError as error:
        raise LinkError(f"cannot create {path.parent}: {error.strerror or error}") from error  # noqa: TRY003
    load(path)


def remember(path: Path, record: LinkRecord) -> None:
    """Add or replace the record for one target, rereading the ledger so other entries are kept."""

    records = [existing for existing in load(path) if existing.target != record.target]
    save(path, [*records, record])


def forget(path: Path, record: LinkRecord) -> None:
    save(path, [existing for existing in load(path) if existing.target != record.target])


def find(records: list[LinkRecord], **target: str | None) -> LinkRecord | None:
    return next(
        (record for record in records if all(getattr(record, name) == value for name, value in target.items())),
        None,
    )


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _open_regular(path: Path) -> int | None:
    """Open a regular file for reading without following a symbolic link; ``None`` when nothing is there."""

    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise LinkError(f"cannot inspect {path}: {error.strerror or error}") from error  # noqa: TRY003
    if not stat.S_ISREG(status.st_mode):
        raise LinkError(f"{path} is not a regular file")  # noqa: TRY003
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        return os.open(path, flags)
    except OSError as error:
        raise LinkError(f"cannot read {path}: {error.strerror or error}") from error  # noqa: TRY003


def file_sha256(path: Path) -> str | None:
    """Hash a regular file without following a symbolic link; ``None`` when nothing is there."""

    descriptor = _open_regular(path)
    if descriptor is None:
        return None
    digest = hashlib.sha256()
    with os.fdopen(descriptor, "rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_file(path: Path, max_bytes: int) -> bytes | None:
    """Read at most ``max_bytes`` of a regular file without following a link; ``None`` when missing or larger."""

    descriptor = _open_regular(path)
    if descriptor is None:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        content = stream.read(max_bytes + 1)
    return content if len(content) <= max_bytes else None


def write_file(path: Path, content: bytes, *, mode: int, replace: bool) -> None:
    """Create ``path``, or with ``replace`` swap in new content atomically; a symbolic link is never followed."""

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not replace:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(path, flags, mode), "wb") as stream:
                stream.write(content)
            return
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
            temporary.chmod(mode)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError as error:
        raise LinkError(f"cannot write {path}: {error.strerror or error}") from error  # noqa: TRY003


def remove_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        raise LinkError(f"cannot remove {path}: {error.strerror or error}") from error  # noqa: TRY003


@dataclass(frozen=True)
class Registered:
    """An MCP server the agent already knows by our name; ``url`` is ``None`` when the CLI does not show it."""

    url: str | None


@dataclass(frozen=True)
class McpCli:
    """How one agent's own CLI looks up, adds and removes an MCP server."""

    agent: str
    executable: str
    lookup_arguments: Callable[[str], list[str]]
    # Returns the registration, ``None`` when the name is free, or raises :class:`LinkError` when it cannot tell.
    parse_lookup: Callable[[str, subprocess.CompletedProcess[str]], Registered | None]
    add_arguments: Callable[[str, str, str | None], list[str]]
    remove_arguments: Callable[[str], list[str]]
    # True when the CLI can only store a bearer token as a literal header, i.e. in plain text in its own settings.
    token_in_header: bool
    # The configuration directory the agent uses when nothing moves it.
    default_root: Callable[[], Path]
    # The variable that moves that directory; ``None`` when pc cannot point the agent elsewhere.
    root_env: str | None = None

    def resolve(self) -> str | None:
        return shutil.which(self.executable)

    def config_root(self) -> str:
        """The resolved configuration directory the agent uses when started from this shell."""

        configured = os.environ.get(self.root_env) if self.root_env else None
        return _canonical(Path(configured) if configured else self.default_root())

    def environment(self, config_root: str | None) -> dict[str, str] | None:
        """The environment that runs the agent CLI against ``config_root``; ``None`` keeps this shell's.

        The default directory is selected by leaving the variable unset rather than naming it: Claude Code keeps its
        user settings in another file when ``CLAUDE_CONFIG_DIR`` is set, even to ``~/.claude``.
        """

        if config_root is None:
            return None
        if self.root_env is None:
            current = self.config_root()
            if config_root != current:
                raise LinkError(  # noqa: TRY003
                    f"recorded for {config_root}, but {self.executable} here uses {current}; "
                    "rerun from a shell where it uses the recorded directory"
                )
            return None
        environment = dict(os.environ)
        if config_root == _canonical(self.default_root()):
            environment.pop(self.root_env, None)
        else:
            environment[self.root_env] = config_root
        return environment

    def lookup(self, executable: str, name: str, config_root: str | None) -> Registered | None:
        completed = run([executable, *self.lookup_arguments(name)], env=self.environment(config_root))
        return self.parse_lookup(name, completed)

    def display(self, arguments: list[str]) -> str:
        return " ".join([self.executable, *arguments])


def _canonical(path: Path) -> str:
    return str(path.expanduser().resolve())


def run(command: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603 - fixed arguments without credentials
            command,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=CLI_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as error:
        raise LinkError(f"`{Path(command[0]).name} {' '.join(command[1:])}` did not finish in time") from error  # noqa: TRY003
    except OSError as error:
        raise LinkError(f"cannot run {command[0]}: {error.strerror or error}") from error  # noqa: TRY003


def failure(command: str, completed: subprocess.CompletedProcess[str]) -> LinkError:
    """Describe a failed agent command by its exit code and the last line it wrote to stderr."""

    lines = [line.strip() for line in completed.stderr.splitlines() if line.strip()]
    detail = f": {lines[-1][:_DETAIL_LIMIT]}" if lines else ""
    return LinkError(f"`{command}` failed with exit code {completed.returncode}{detail}")


def same_url(first: str | None, second: str | None) -> bool:
    if first is None or second is None:
        return first == second

    def normal(url: str) -> tuple[str, str, str]:
        parts = urlsplit(url.strip())
        return (parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"))

    return normal(first) == normal(second)


__all__ = [
    "FILE",
    "MCP_CLI",
    "SCHEMA_VERSION",
    "LinkError",
    "LinkRecord",
    "McpCli",
    "Registered",
    "ensure_writable",
    "file_sha256",
    "find",
    "forget",
    "load",
    "now",
    "read_file",
    "remember",
    "remove_file",
    "run",
    "same_url",
    "save",
    "sha256",
    "write_file",
]
