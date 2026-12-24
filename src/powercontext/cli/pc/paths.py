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

"""Where ``pc`` keeps its configuration files.

Configuration lives beside the existing ``clients.json`` in ``~/.config/powercontext`` and can be moved with
``POWERCONTEXT_CONFIG_DIR``. Server data stays where :mod:`powercontext.paths` puts it, so the two never interact.

``pc gateway`` publishes every change as a new immutable file under ``revisions/`` and records the active one in
``state.json``. Until that happens, the plain ``core.env`` and ``gateway.env`` files are the active ones.
``state.json`` also records what ``pc up`` set up (database, optional components, Gateway binary); writers serialize
on ``.state.lock`` (see :func:`powercontext.cli.pc.profiles.state_lock`) and ``pc up`` / ``pc down`` hold ``pc-up.lock`` for their whole run.

The Gateway binaries, its logs and the knowledge-base plugin live in the Server data directory.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import cast

from powercontext.paths import powercontext_data_dir

CONFIG_DIR_ENV = "POWERCONTEXT_CONFIG_DIR"
CORE_ENV_FILE = "core.env"
GATEWAY_ENV_FILE = "gateway.env"
STATE_FILE = "state.json"
ORCHESTRATION_LOCK_FILE = "pc-up.lock"
REVISIONS_DIR = "revisions"
PROFILE_KINDS = ("core", "gateway")
_REVISION_NAME = re.compile(r"(?P<kind>core|gateway)-[0-9a-f]{16}\.env")


def config_dir() -> Path:
    """Return the ``pc`` configuration directory without creating it."""

    configured = os.environ.get(CONFIG_DIR_ENV)
    if configured:
        return Path(configured).expanduser().resolve()
    return Path.home() / ".config" / "powercontext"


def state_path() -> Path:
    """Return the file that records which revision of each profile is active."""

    return config_dir() / STATE_FILE


def orchestration_lock_path() -> Path:
    """Return the lock ``pc up`` and ``pc down`` hold while they run; it is always taken before any service lock."""

    return config_dir() / ORCHESTRATION_LOCK_FILE


def as_dict(value: object) -> dict[str, object]:
    """Return ``value`` as a dictionary with string keys, or an empty one when it is not a dictionary."""

    if not isinstance(value, dict):
        return {}
    return {key: item for key, item in cast(dict[object, object], value).items() if isinstance(key, str)}


def read_state() -> dict[str, object]:
    """Return ``state.json`` as a dictionary; a missing or damaged file reads as empty."""

    try:
        state = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return as_dict(state)


def revisions_dir() -> Path:
    """Return the private directory that holds immutable profile revisions."""

    return config_dir() / REVISIONS_DIR


def legacy_env_path(kind: str) -> Path:
    """Return the plain ``core.env`` or ``gateway.env`` file used before any revision is published."""

    return config_dir() / (CORE_ENV_FILE if kind == "core" else GATEWAY_ENV_FILE)


def active_revision(kind: str) -> Path | None:
    """Return the revision ``state.json`` names for ``kind``, or ``None`` when it names nothing usable.

    Only a regular file named like a revision of that kind directly inside ``revisions/`` is accepted, so a damaged
    or edited pointer cannot redirect ``pc`` to an arbitrary file.
    """

    value = read_state().get(kind)
    if not isinstance(value, str):
        return None
    candidate = revisions_dir() / value
    match = _REVISION_NAME.fullmatch(value)
    if match is None or match.group("kind") != kind:
        return None
    try:
        mode = candidate.lstat().st_mode
    except OSError:
        return None
    return candidate if stat.S_ISREG(mode) else None


def state_problems() -> list[str]:
    """Describe why ``state.json`` cannot be trusted; empty when it is fine or simply does not exist yet.

    A damaged file or a pointer to a revision that is gone means settings were written and then lost, which must
    not look like a machine where nothing was ever configured.
    """

    path = state_path()
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError):
        return [f"{path} cannot be read"]
    try:
        state = json.loads(content)
    except ValueError:
        return [f"{path} is not valid JSON"]
    if not isinstance(state, dict):
        return [f"{path} does not hold a JSON object"]
    problems = []
    for kind in PROFILE_KINDS:
        value = state.get(kind)
        if value is None:
            continue
        if not isinstance(value, str) or (match := _REVISION_NAME.fullmatch(value)) is None or match["kind"] != kind:
            problems.append(f"{path} names an invalid {kind} revision")
        elif active_revision(kind) is None:
            problems.append(f"{path} names {value}, but that {kind} revision is missing from {revisions_dir()}")
    return problems


def newest_backup(kind: str, *, exclude: Path | None = None) -> Path | None:
    """Return the most recently written revision of ``kind`` that is still on disk, other than ``exclude``."""

    candidates: list[tuple[int, Path]] = []
    try:
        for path in revisions_dir().glob(f"{kind}-*.env"):
            status = path.lstat()
            if stat.S_ISREG(status.st_mode) and _REVISION_NAME.fullmatch(path.name) and path != exclude:
                candidates.append((status.st_mtime_ns, path))
    except OSError:
        return None
    return max(candidates)[1] if candidates else None


def core_env_path() -> Path:
    """Return the environment file that ``pc`` passes to Core."""

    return active_revision("core") or legacy_env_path("core")


def gateway_env_path() -> Path:
    """Return the environment file that holds only ``PC_GATEWAY_*`` settings."""

    return active_revision("gateway") or legacy_env_path("gateway")


def data_dir() -> Path:
    """Return the Server data directory, shared with ``powercontext service``."""

    return powercontext_data_dir()


def gateway_binaries_dir() -> Path:
    """Return the directory holding one ``<version>/pc-gateway`` per installed Gateway release."""

    return data_dir() / "gateway"


def logs_dir() -> Path:
    """Return the directory where launchd writes Core and Gateway output on macOS."""

    return data_dir() / "logs"


def plugins_dir() -> Path:
    """Return the Server plugin directory that ``pc up --add knowledge-base`` configures."""

    return data_dir() / "plugins"


def plugins_staging_dir() -> Path:
    """Return the directory where plugins are prepared; it sits beside, never inside, the scanned plugin directory."""

    return data_dir() / "plugins-staging"


__all__ = [
    "CONFIG_DIR_ENV",
    "CORE_ENV_FILE",
    "GATEWAY_ENV_FILE",
    "ORCHESTRATION_LOCK_FILE",
    "PROFILE_KINDS",
    "REVISIONS_DIR",
    "STATE_FILE",
    "active_revision",
    "as_dict",
    "config_dir",
    "core_env_path",
    "data_dir",
    "gateway_binaries_dir",
    "gateway_env_path",
    "legacy_env_path",
    "logs_dir",
    "newest_backup",
    "orchestration_lock_path",
    "plugins_dir",
    "plugins_staging_dir",
    "read_state",
    "revisions_dir",
    "state_path",
    "state_problems",
]
