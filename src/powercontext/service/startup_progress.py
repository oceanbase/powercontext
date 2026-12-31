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

"""Local startup observations and listener correlation. Never used as migration evidence."""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .adapters.base import NativeServiceAdapter
from .environment import (
    load_protected_environment_file,
    observability_context,
    read_protected_file,
    require_absolute_database_path,
    write_protected_file,
)
from .model import ServiceDefinition, ServiceError
from .native_command import native_process_exited

_STALE_SECONDS = 120
_Phase = Literal["requested", "checking", "waiting_for_lock", "applying", "committed", "verified", "failed", "ready"]
STARTUP_GUIDANCE = (
    "Check the manager logs. Run powercontext server db-migrate status with the same database configuration. "
    "For embedded seekDB, run it only after the engine stops."
)


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    attempt: str = Field(pattern=r"^[a-f0-9]{32}$")
    service: str = Field(pattern=r"^[a-f0-9]{16}$")
    target: str = Field(pattern=r"^(sqlite|seekdb|oceanbase)-[a-f0-9]{16}$")
    pid: int = Field(ge=0, le=0xFFFFFFFF)
    phase: _Phase
    updated: float = Field(allow_inf_nan=False, ge=0)
    revision: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_]{1,32}$")
    applying: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_]{1,32}$")
    error_code: str | None = Field(default=None, pattern=r"^[a-z0-9_]{1,64}$")
    changes_required: bool = False

    @property
    def instance(self) -> str:
        return _digest(self.attempt, self.pid, self.service, self.target)


def _path(data_dir: Path, identifier: str) -> Path:
    # The manager may start with a different HOME or XDG_CONFIG_HOME than the controller.
    return data_dir / ".service-startup" / f"{_digest(identifier)}.json"


def _digest(*parts: object) -> str:
    return hashlib.sha256(repr(parts).encode()).hexdigest()[:16]


def _target(database) -> str:
    if database.kind == "oceanbase":
        from sqlalchemy.engine import make_url

        url = make_url(database.url.get_secret_value())
        # The driver may override the URL authority with connection options.
        keys = ("host", "port", "user", "unix_socket", "read_default_file")
        overrides = tuple(url.query.get(key) for key in keys)
        identity = _digest(url.host, url.port, url.username, url.database, overrides)
    elif database.kind == "seekdb":
        identity = _digest(database.path, database.database)
    else:
        identity = _digest(database.url)
    return f"{database.kind}-{identity}"


def _read(path: Path) -> _Event | None:
    try:
        return _Event.model_validate_json(read_protected_file(path, max_bytes=2048).content)
    except (OSError, ValueError):
        return None


class StartupProgress:
    """The first controller issues a fresh attempt. Other waiters observe the same process."""

    def __init__(self, path: Path, event: _Event, emit: Callable[[str], None] | None):
        self.path = path
        self.event = event
        self.emit = emit
        self.started = time.monotonic()
        self._displayed = None
        self._warned = False

    @classmethod
    def observe(
        cls,
        adapter: NativeServiceAdapter,
        definition: ServiceDefinition,
        *,
        launch: bool,
        emit: Callable[[str], None] | None,
    ) -> StartupProgress | None:
        data_dir = Path(definition.data_dir)
        path = _path(data_dir, adapter.identifier)
        service = _digest(adapter.identifier, definition.endpoint, str(data_dir))
        try:
            from powercontext.server.configuration import server_settings_context

            identity = definition.env_file
            environment = (
                load_protected_environment_file(Path(identity.path), expected=identity).values if identity else None
            )
            with (
                observability_context(definition.observability_home),
                server_settings_context(
                    environment=environment,
                    data_dir=data_dir,
                    observability=definition.observability_home is not None,
                ) as settings,
            ):
                require_absolute_database_path(settings.database)
                target = _target(settings.database)
            if launch:
                event = _Event(
                    attempt=uuid4().hex, service=service, target=target, pid=0, phase="requested", updated=time.time()
                )
                write_protected_file(path, event.model_dump_json().encode())
            else:
                event = _read(path)
                if event is None or (event.service, event.target) != (service, target):
                    return None
            return cls(path, event, emit)
        except (ImportError, OSError, ServiceError, ValueError):
            return None

    def _latest(self, *, include_exited: bool = False, ready_pid: int | None = None) -> _Event | None:
        event = _read(self.path)
        previous = self.event
        if (
            event is None
            or (event.service, event.target) != (previous.service, previous.target)
            or not event.pid
            or event.phase == "requested"
            or event.updated < previous.updated
            or event.updated > time.time()
            or (not include_exited and event.phase != "failed" and native_process_exited(event.pid))
        ):
            return None
        if event.attempt != previous.attempt:
            # A manager can restart the launcher while the controller is waiting.
            # Only a live readiness response with the manager's current PID can
            # confirm a replacement. Never mix its progress with the old attempt.
            if ready_pid != event.pid or (previous.pid and not native_process_exited(previous.pid)):
                return None
        elif previous.pid and previous.pid != event.pid:
            return None
        return event

    def owns_attempt(self) -> bool:
        """A failed job can have exited before the controller starts cleanup."""
        return self._latest(include_exited=True) is not None

    def owns_listener(self, instance: str, manager_pid: int | None) -> bool:
        # The HTTP response is fresh even for a service started days ago.
        event = self._latest(ready_pid=manager_pid)
        return (
            event is not None
            and event.phase == "ready"
            and manager_pid in (None, event.pid)
            and instance == event.instance
        )

    def snapshot(self, manager_pid: int | None, *, running: bool) -> dict[str, object] | None:
        event = self._latest(include_exited=not running)
        if not running and manager_pid == 0:  # systemd and launchd have no live PID after exit.
            manager_pid = None
        if event is None or manager_pid not in (None, event.pid):
            return None
        if (running and event.phase == "failed") or (not running and event.phase == "ready"):
            return None
        # Only status can retain the last confirmed revision after the process has exited.
        stale = event.phase not in {"ready", "failed"} and (not running or time.time() - event.updated > _STALE_SECONDS)
        return {
            "phase": "unknown" if stale else event.phase,
            "attempt": event.attempt[:8],
            "pid": event.pid,
            "target": event.target,
            "updated": event.updated,
            "committed_revision": event.revision,
            "applying": None if stale else event.applying,
            "error_code": event.error_code if event.phase == "failed" else None,
        }

    def poll(self) -> str | None:
        event = self._latest()
        previous = self.event
        if event is None or time.time() - event.updated > _STALE_SECONDS:
            if previous.pid and self._displayed != "unknown":
                self._show(
                    "unknown", f"Startup progress unknown. Last confirmed at {previous.updated:.0f}. {STARTUP_GUIDANCE}"
                )
            # A stale display does not undo verification by this same live attempt.
            # Keep its listener deadline without treating it as a fresh readiness probe.
            return event.phase if event is not None and event.phase in {"verified", "ready"} else None
        self.event = event
        if event.changes_required and not self._warned:
            self._warned = True
            self._show("warning", "Database changes required. No automatic backup or restore.")
        elapsed = time.monotonic() - self.started
        details = (
            f"Startup {event.attempt[:8]} pid={event.pid} target={event.target} phase={event.phase} "
            f"committed={event.revision or 'unknown'} updated={event.updated:.0f} elapsed={elapsed:.0f}s"
        )
        if event.phase == "applying" and event.applying:
            details += f" applying={event.applying}"
        if event.phase == "failed":
            guidance = STARTUP_GUIDANCE
            if event.error_code == "maintenance_busy":
                guidance = (
                    "Another instance may be initializing or upgrading the database. "
                    "Check its logs and readiness. Retry startup after it finishes."
                )
            elif event.error_code == "storage_connection_unavailable" and event.changes_required:
                guidance = (
                    "Previously submitted SQL may still be running. Keep writers stopped and check database activity "
                    f"before retrying startup. {STARTUP_GUIDANCE}"
                )
            details += f" error={event.error_code or 'startup_failed'}. {guidance}"
        self._show(event, details)
        return event.phase

    def _show(self, key, text):
        if self.emit and self._displayed != key:
            self._displayed = key
            with suppress(OSError):
                self.emit(text)


_current: ContextVar[tuple[Path, _Event] | None] = ContextVar("service_startup", default=None)


@contextmanager
def managed_startup(
    endpoint: str, data_dir: Path, database, *, service_identifier: str | None = None
) -> Iterator[None]:
    """Only the registered launcher can claim the controller's pending request."""
    from .adapters import native_service_adapter

    identifier = service_identifier or native_service_adapter().identifier
    path = _path(data_dir, identifier)
    event = _read(path)
    service = _digest(identifier, endpoint, str(data_dir))
    target = _target(database)
    # The launcher already checked that the endpoint is free. A previous
    # terminal event may name a PID reused since the last login.
    if (
        event
        and event.pid not in (0, os.getpid())
        and event.phase not in {"failed", "ready"}
        and not native_process_exited(event.pid)
    ):
        # A second launcher must not replace an in-flight owner's observation.
        yield
        return
    if (
        event is None
        or event.phase != "requested"
        or (event.service, event.target) != (service, target)
        or not 0 <= time.time() - event.updated <= _STALE_SECONDS
    ):
        # Login activation and manager restarts have no waiting controller.
        event = _Event(
            attempt=uuid4().hex, service=service, target=target, pid=0, phase="requested", updated=time.time()
        )
        with suppress(OSError, ValueError):
            write_protected_file(path, event.model_dump_json().encode())
    event.pid = os.getpid()
    token = _current.set((path, event))
    try:
        report_startup("checking")
        yield
    except (Exception, SystemExit) as error:
        if not isinstance(error, SystemExit) or error.code not in (None, 0):
            report_startup("failed", error_code="startup_failed")
        raise
    finally:
        _current.reset(token)


def ready_notification() -> Callable[[], str] | None:
    """Bind the ready response to this managed launch without exposing the PID or attempt."""
    current = _current.get()
    if current is None:
        return None
    instance = current[1].instance

    def notify() -> str:
        report_startup("ready")
        return instance

    return notify


def report_startup(
    phase: _Phase, *, revision: str | None = None, applying: str | None = None, error_code: str | None = None
) -> None:
    """Publish one bounded, sanitized snapshot. Lost observations must not change startup."""
    current = _current.get()
    if current is None:
        return
    path, event = current
    if event.pid != os.getpid() or event.phase in {"failed", "ready"}:
        return
    recorded = _read(path)
    if (
        recorded is None
        or (recorded.attempt, recorded.service, recorded.target) != (event.attempt, event.service, event.target)
        or recorded.pid not in (0, event.pid)
    ):
        return
    with suppress(OSError, ValueError):
        update = _Event(
            attempt=event.attempt,
            service=event.service,
            target=event.target,
            pid=event.pid,
            phase=phase,
            revision=revision or event.revision,
            applying=applying if phase == "applying" else None,
            error_code=error_code,
            # A fast upgrade can finish between two controller polls.
            changes_required=event.changes_required or phase in {"waiting_for_lock", "applying", "committed"},
            updated=time.time(),
        )
        write_protected_file(path, update.model_dump_json().encode())
        # asyncio.to_thread copies the context but shares this attempt's state.
        event.phase, event.revision = phase, update.revision
        event.changes_required = update.changes_required
