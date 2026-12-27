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

"""Recall token accounting when several preparations wait for it at once."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import insert, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.experience import ExperienceContent
from powercontext.builtin.inference import TokenEstimatorProfile, character_token_estimator
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig, OceanBaseProfile
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.statistics import StatisticsRepository
from powercontext.builtin.persistence.tables import RECALL_TOKEN_DAILY_TABLE, SCOPES_TABLE
from powercontext.builtin.runtime import (
    ApproveCandidateRequest,
    BuiltinConfig,
    BuiltinRuntime,
    CaptureSource,
    PrepareContextRequest,
    PreparedContext,
    ProposeExperienceRequest,
    RuntimeConfig,
    StatisticsPeriod,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.prepared_context import PreparedContextBuild, PreparedContextBuilder
from powercontext.builtin.runtime.recall import RecallTokenRecorder
from powercontext.builtin.runtime.relational import RelationalContexts
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.statistics import RecallTokenMeasurement

_DAY = date(2026, 1, 2)
_BUILD = PreparedContextBuild(context=PreparedContextBuilder().empty(), origins=())
_LOGGER_NAME = "powercontext.builtin.runtime.recall"


def _measurement(
    baseline: int = 5, recalled: int = 2, *, ready: bool = True, comparable: bool = True, version: str = "1"
) -> RecallTokenMeasurement:
    return RecallTokenMeasurement(
        estimator=TokenEstimatorProfile(estimator_id="fixture", version=version),
        ready=ready,
        comparable=comparable,
        baseline_tokens=baseline if comparable else 0,
        recalled_tokens=recalled if comparable else 0,
    )


async def _estimate(builds) -> tuple[RecallTokenMeasurement, ...]:
    return tuple(_measurement() for _ in builds)


@asynccontextmanager
async def _config(backend: str, path: Path) -> AsyncIterator[SQLiteConfig | OceanBaseConfig]:
    if backend == "sqlite":
        yield SQLiteConfig(url=f"sqlite+aiosqlite:///{path / 'recall.db'}")
        return
    url = os.environ.get("POWERCONTEXT_TEST_OCEANBASE_URL")
    if not url:
        pytest.skip("set POWERCONTEXT_TEST_OCEANBASE_URL to a dedicated OceanBase MySQL-mode test database")
    name = f"pc_recall_{uuid4().hex}"
    async with OceanBaseProfile.open(OceanBaseConfig(url=SecretStr(url)), tables=()) as server:
        async with server.database.transaction() as connection:
            await connection.exec_driver_sql(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_bin")
        try:
            isolated = make_url(url).set(database=name).render_as_string(hide_password=False)
            yield OceanBaseConfig(url=SecretStr(isolated))
        finally:
            async with server.database.transaction() as connection:
                await connection.exec_driver_sql(f"DROP DATABASE `{name}`")


@asynccontextmanager
async def _database(config: SQLiteConfig | OceanBaseConfig, *scope_ids: str) -> AsyncIterator[AsyncDatabase]:
    tables = (SCOPES_TABLE, RECALL_TOKEN_DAILY_TABLE)
    opened = (
        SQLiteProfile.open(config, tables=tables)
        if isinstance(config, SQLiteConfig)
        else OceanBaseProfile.open(config, tables=tables)
    )
    async with opened as profile:
        async with profile.database.transaction() as connection:
            for scope_id in scope_ids:
                await connection.execute(
                    insert(SCOPES_TABLE).values(
                        scope_id=scope_id,
                        title=scope_id,
                        summary="",
                        scope_id_search=scope_id,
                        title_search=scope_id,
                        summary_search="",
                        version=1,
                    )
                )
        yield profile.database


def _recorder(
    database: AsyncDatabase,
    estimate=_estimate,
    *,
    repository: StatisticsRepository | None = None,
    write_timeout_seconds: float = 10.0,
    flush_timeout_seconds: float = 20.0,
) -> RecallTokenRecorder:
    return RecallTokenRecorder(
        database,
        repository or StatisticsRepository(),
        estimate,
        queue_capacity=64,
        write_timeout_seconds=write_timeout_seconds,
        flush_timeout_seconds=flush_timeout_seconds,
    )


async def _rows(database: AsyncDatabase) -> dict[tuple[str, date, str], tuple[int, int, int, int, int]]:
    table = RECALL_TOKEN_DAILY_TABLE.c
    async with database.transaction() as connection:
        rows = await connection.execute(
            select(
                table.scope_id,
                table.usage_date,
                table.estimator_version,
                table.preparations,
                table.ready_preparations,
                table.comparable_preparations,
                table.baseline_tokens,
                table.recalled_tokens,
            )
        )
        return {(row[0], row[1], row[2]): (row[3], row[4], row[5], row[6], row[7]) for row in rows}


def _reported(caplog: pytest.LogCaptureFixture) -> list[int]:
    """Return the number of lost preparations that each warning states."""

    return [
        lost
        for record in caplog.records
        if str(getattr(record, "event", "")).startswith("statistics.recall_tokens.")
        and (lost := getattr(record, "input_item_count", None)) is not None
    ]


class _OnWarning(logging.Handler):
    """Change the outside world at the moment when the recorder gives something up."""

    def __init__(self, text: str, action: Callable[[], object]) -> None:
        super().__init__()
        self._text = text
        self._action = action

    def emit(self, record: logging.LogRecord) -> None:
        if self._text in record.getMessage():
            self._action()


@asynccontextmanager
async def _on_warning(text: str, action: Callable[[], object]) -> AsyncIterator[None]:
    handler = _OnWarning(text, action)
    logger = logging.getLogger(_LOGGER_NAME)
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)


@pytest.mark.parametrize("backend", ["sqlite", "oceanbase"])
def test_waiting_preparations_add_up_per_scope_day_and_estimator(backend: str, tmp_path: Path) -> None:
    offers = (
        ("scope-a", _DAY, _measurement(50, 20)),
        ("scope-b", _DAY, _measurement(7, 9)),
        ("scope-a", _DAY, _measurement(comparable=False)),
        ("scope-a", _DAY + timedelta(days=1), _measurement(11, 1)),
        ("scope-a", _DAY, _measurement(30, 5)),
        ("scope-a", _DAY, _measurement(ready=False, comparable=False)),
        ("scope-a", _DAY, _measurement(3, 2, version="2")),
    )

    async def scenario() -> None:
        measurements = iter([measurement for _ in range(2) for _, _, measurement in offers])

        async def estimate(builds):
            return tuple(next(measurements) for _ in builds)

        async with _config(backend, tmp_path) as config, _database(config, "scope-a", "scope-b") as database:
            recorder = _recorder(database, estimate)
            try:
                # The second round adds to the rows of the first one.
                for _ in range(2):
                    for scope_id, day, _ in offers:
                        recorder.offer(scope_id, _BUILD, day)
                    await recorder.flush()
                assert await _rows(database) == {
                    ("scope-a", _DAY, "1"): (8, 6, 4, 160, 50),
                    ("scope-a", _DAY, "2"): (2, 2, 2, 6, 4),
                    ("scope-a", _DAY + timedelta(days=1), "1"): (2, 2, 2, 22, 2),
                    ("scope-b", _DAY, "1"): (2, 2, 2, 14, 18),
                }
            finally:
                await recorder.close()

    asyncio.run(scenario())


def test_a_write_that_may_have_been_applied_is_not_repeated(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        async with _database(SQLiteConfig(), "scope-a") as database:
            transaction = database.statistics_transaction

            @asynccontextmanager
            async def lost_commit_reply(timeout_seconds: float) -> AsyncIterator[AsyncConnection]:
                async with transaction(timeout_seconds) as connection:
                    yield connection
                raise RuntimeError("secret connection details")  # noqa: TRY003

            monkeypatch.setattr(database, "statistics_transaction", lost_commit_reply)
            recorder = _recorder(database)
            try:
                for _ in range(3):
                    recorder.offer("scope-a", _BUILD, _DAY)
                await recorder.flush()
                assert await _rows(database) == {("scope-a", _DAY, "1"): (3, 3, 3, 15, 6)}
            finally:
                await recorder.close()

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        asyncio.run(scenario())
    assert _reported(caplog) == [3]
    assert "secret" not in caplog.text


def test_a_write_that_was_not_applied_costs_one_preparation(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> None:
        path = tmp_path / "locked.db"
        async with _database(SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"), "scope-a") as database:
            writer = sqlite3.connect(path, isolation_level=None)
            recorder = _recorder(database, write_timeout_seconds=2.0)
            try:
                writer.execute("BEGIN IMMEDIATE")
                async with _on_warning("recording failed", writer.rollback):
                    for _ in range(3):
                        recorder.offer("scope-a", _BUILD, _DAY)
                    await recorder.flush()
                assert await _rows(database) == {("scope-a", _DAY, "1"): (2, 2, 2, 10, 4)}
            finally:
                writer.close()
                await recorder.close()

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        asyncio.run(scenario())
    assert _reported(caplog) == [1]


def test_a_locked_scope_costs_the_other_scopes_nothing(caplog: pytest.LogCaptureFixture) -> None:
    class LockedScopeRepository(StatisticsRepository):
        async def record_recall(self, connection, records, /) -> None:
            if any(scope_id == "locked" for scope_id, _, _ in records):
                # The budget runs out while another writer holds this Scope.
                raise TimeoutError
            await super().record_recall(connection, records)

    async def scenario() -> None:
        async with _database(SQLiteConfig(), "scope-a", "scope-b", "locked") as database:
            recorder = _recorder(database, repository=LockedScopeRepository())
            try:
                for scope_id in ("scope-a", "scope-b", "locked", "scope-a"):
                    recorder.offer(scope_id, _BUILD, _DAY)
                await recorder.flush()
                assert await _rows(database) == {
                    ("scope-a", _DAY, "1"): (2, 2, 2, 10, 4),
                    ("scope-b", _DAY, "1"): (1, 1, 1, 5, 2),
                }
            finally:
                await recorder.close()

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        asyncio.run(scenario())
    assert _reported(caplog) == [1]


def test_shutdown_reports_every_preparation_that_it_drops(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def stalled_estimate(builds):
            started.set()
            await release.wait()
            return await _estimate(builds)

        async with _database(SQLiteConfig(), "scope-a") as database:
            recorder = _recorder(database, stalled_estimate, write_timeout_seconds=0.5, flush_timeout_seconds=0.1)
            recorder.offer("scope-a", _BUILD, _DAY)
            await asyncio.wait_for(started.wait(), timeout=5)
            for _ in range(3):
                recorder.offer("scope-a", _BUILD, _DAY)
            async with _on_warning("timed out while draining", release.set):
                await recorder.close()
            assert await _rows(database) == {}

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        asyncio.run(scenario())
    assert sum(_reported(caplog)) == 4


async def _scope(runtime: BuiltinRuntime, source_text: str) -> str:
    """Create a Scope whose only recallable item comes from one Source with this text."""

    assert runtime.scopes is not None
    scope = await runtime.scopes.create(
        ScopeDraft(title="Recall accounting", summary="Fixture", idempotency_key=source_text)
    )
    captured = await runtime.sources.for_scope(scope.scope_id).capture(
        CaptureSource(source_id="proof", content=source_text, metadata={})
    )
    candidate = await runtime.experience.for_scope(scope.scope_id).propose(
        ProposeExperienceRequest(
            proposal=ExperienceContent(
                situation="A contract changed.",
                action="Run the fixtures.",
                outcome="All tests passed.",
                lesson="Run the fixtures after contract changes.",
            ),
            sources=(captured.source_ref,),
        )
    )
    await runtime.review.for_scope(scope.scope_id).approve(
        ApproveCandidateRequest(candidate_id=candidate.candidate_id, expected_version=candidate.version)
    )
    return scope.scope_id


async def _prepare(runtime: BuiltinRuntime, scope_id: str) -> int:
    """Prepare context and return its size in tokens."""

    prepared = await runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="contract"))
    assert isinstance(prepared, PreparedContext) and prepared.content is not None
    return character_token_estimator().estimate(prepared.content)


async def _assert_recall(runtime: BuiltinRuntime, scope_id: str, source_text: str, recalled: int, count: int) -> None:
    totals = (await runtime.statistics.for_scope(scope_id).overview(period=StatisticsPeriod.TODAY)).recall.totals
    assert totals.preparations == totals.comparable_preparations == count
    assert totals.baseline_tokens == count * character_token_estimator().estimate(source_text)
    assert totals.recalled_tokens == count * recalled


def test_a_burst_is_counted_before_the_next_statistics_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transaction = AsyncDatabase.statistics_transaction

    @asynccontextmanager
    async def slow_transaction(self, timeout_seconds: float) -> AsyncIterator[AsyncConnection]:
        await asyncio.sleep(0.2)
        async with transaction(self, timeout_seconds) as connection:
            yield connection

    async def scenario() -> None:
        # Two slow transactions for each of the 64 preparations would take twice as long as this read may wait.
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'burst.db'}"),
            runtime=RuntimeConfig(recall_token_write_timeout_seconds=10, recall_token_flush_timeout_seconds=12),
        )
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            scope_id = await _scope(runtime, "Contract check passed.")
            monkeypatch.setattr(AsyncDatabase, "statistics_transaction", slow_transaction)
            recalled = {await _prepare(runtime, scope_id) for _ in range(64)}
            assert len(recalled) == 1
            await _assert_recall(runtime, scope_id, "Contract check passed.", recalled.pop(), 64)

    asyncio.run(scenario())


def test_a_failed_evidence_read_costs_only_its_own_preparation(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    texts = ("First check passed.", "Second check passed.", "Third check passed.")
    transaction = AsyncDatabase.statistics_transaction
    get_many = SourceRepository.get_many

    async def scenario() -> None:
        release = asyncio.Event()

        @asynccontextmanager
        async def held_transaction(self, timeout_seconds: float) -> AsyncIterator[AsyncConnection]:
            await release.wait()
            async with transaction(self, timeout_seconds) as connection:
                yield connection

        config = BuiltinConfig(
            database=SQLiteConfig(),
            runtime=RuntimeConfig(recall_token_write_timeout_seconds=10, recall_token_flush_timeout_seconds=20),
        )
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            scope_ids = [await _scope(runtime, text) for text in texts]

            async def failing_get_many(self, connection, scope_id, *args):
                if scope_id == scope_ids[1]:
                    raise TimeoutError
                return await get_many(self, connection, scope_id, *args)

            monkeypatch.setattr(AsyncDatabase, "statistics_transaction", held_transaction)
            # The accounting of the first preparation waits for its database, and the others queue up behind it.
            recalled = [await _prepare(runtime, scope_id) for scope_id in (scope_ids[0], *scope_ids)]
            monkeypatch.setattr(SourceRepository, "get_many", failing_get_many)
            release.set()
            await _assert_recall(runtime, scope_ids[0], texts[0], recalled[0], 2)
            await _assert_recall(runtime, scope_ids[1], texts[1], recalled[2], 0)
            await _assert_recall(runtime, scope_ids[2], texts[2], recalled[3], 1)

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        asyncio.run(scenario())
    assert _reported(caplog) == [1]


def test_evidence_that_was_read_completely_counts_after_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    get_many = SourceRepository.get_many

    async def late_get_many(self, *args):
        sources = await get_many(self, *args)
        await asyncio.sleep(2.1)
        return sources

    async def scenario() -> None:
        config = BuiltinConfig(
            database=SQLiteConfig(),
            runtime=RuntimeConfig(recall_token_write_timeout_seconds=10, recall_token_flush_timeout_seconds=20),
        )
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            assert isinstance(runtime._provider, RelationalContexts)
            monkeypatch.setattr(runtime._provider, "_recall_token_read_timeout_seconds", 2.0)
            scope_id = await _scope(runtime, "Contract check passed.")
            recalled = await _prepare(runtime, scope_id)
            monkeypatch.setattr(SourceRepository, "get_many", late_get_many)
            await _assert_recall(runtime, scope_id, "Contract check passed.", recalled, 1)

    asyncio.run(scenario())
