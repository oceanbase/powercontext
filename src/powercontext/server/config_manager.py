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

"""One dynamic configuration snapshot per Server process."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from powercontext._logging import log_safely
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.server.configuration_seed import Level
from powercontext.server.configuration_store import WRITABLE, Head, StoredValue, read_heads, read_values
from powercontext.server.configuration_values import parameter_value
from powercontext.server.settings import ServerSettings

_DYNAMIC = frozenset(name for name, item in WRITABLE.items() if item.edit_level == "dynamic")


@dataclass(frozen=True, slots=True)
class Revisions:
    shared: int
    instance: int

    @classmethod
    def from_heads(cls, heads: Mapping[Level, Head]) -> Revisions:
        return cls(heads["global"].revision, heads["server"].revision)


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    return value


@dataclass(frozen=True, slots=True)
class ConfigSnapshot:
    revisions: Revisions
    values: Mapping[str, Any] = field(repr=False)

    @classmethod
    def fixed(cls, settings: ServerSettings) -> ConfigSnapshot:
        """A launch-only snapshot has no backing database or revision checks."""
        records = {name: parameter_value(settings, WRITABLE[name]) for name in _DYNAMIC}
        return cls.from_records(Revisions(0, 0), records)

    @classmethod
    def from_records(cls, revisions: Revisions, values: Mapping[str, StoredValue]) -> ConfigSnapshot:
        if not _DYNAMIC.issubset(values):
            raise ValueError("Missing dynamic configuration")  # noqa: TRY003
        return cls(revisions, _freeze({name: json.loads(values[name].encoded) for name in _DYNAMIC}))


class ConfigManager:
    """Own refreshes. A consumer keeps the returned immutable object for one operation."""

    def __init__(self, database: AsyncDatabase, config_id: str, initial: ConfigSnapshot) -> None:
        self._database = database
        self._config_id = config_id
        self._current = initial
        self._lock = asyncio.Lock()

    @property
    def current(self) -> ConfigSnapshot:
        return self._current

    async def refresh(self) -> bool:
        """A failed check or load leaves the previous snapshot and its revisions intact."""
        async with self._lock:
            async with self._database.transaction(consistent_snapshot=True) as connection:
                revisions = Revisions.from_heads(await read_heads(connection, self._config_id))
                if revisions == self._current.revisions:
                    return False
                values = await read_values(connection, self._config_id, dynamic_only=True)
                candidate = ConfigSnapshot.from_records(revisions, values)
            self._current = candidate
            return True

    @asynccontextmanager
    async def polling(self, *, interval: float = 5) -> AsyncIterator[None]:
        """The process owner starts one poller and stops it before the database closes."""

        async def poll() -> None:
            failed = False
            while True:
                await asyncio.sleep(interval)
                try:
                    await self.refresh()
                except Exception:  # A failed refresh must not replace the active snapshot.
                    if not failed:
                        log_safely(
                            logging.getLogger(__name__),
                            logging.WARNING,
                            "Configuration refresh failed, keeping the previous snapshot",
                        )
                    failed = True
                else:
                    failed = False

        task = asyncio.create_task(poll(), name="server-configuration")
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
