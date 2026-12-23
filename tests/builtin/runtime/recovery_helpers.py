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

"""Controlled provider outcomes and database clock for shared recovery tests."""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.inference.processing_calls import CallKind, CallResult, processing_calls
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import SHARED_TABLES
from powercontext.builtin.runtime import processing_recovery
from powercontext.builtin.runtime.processing_recovery import ProcessingRecovery


class RecoveryClock:
    """Advance only recovery time. Scheduling and claim leases continue using real database time."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch):
        self.now = datetime.now(UTC).replace(tzinfo=None)
        self._start = self.now
        monkeypatch.setattr(processing_recovery, "database_utc_now", self.read)
        monkeypatch.setattr(processing_recovery, "time", self)

    def monotonic(self) -> float:
        return (self.now - self._start).total_seconds()

    async def read(self, _connection: AsyncConnection) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@asynccontextmanager
async def open_recovery() -> AsyncIterator[ProcessingRecovery]:
    async with SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile:
        yield ProcessingRecovery(profile.database)


async def model_call(
    result: CallResult = "success",
    *,
    kind: CallKind = "generation",
    contract: str = "probe",
    retry_after: float | None = None,
) -> None:
    hooks = processing_calls.get()
    assert hooks is not None
    observe, before = hooks
    assert before is not None
    admission = before(kind, contract)
    if inspect.isawaitable(admission):
        await admission
    observe(kind, contract, result, retry_after)
