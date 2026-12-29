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

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import SecretStr

from powercontext.builtin.persistence.oceanbase.atomic_memory_index import OceanBaseAtomicMemoryIndex
from powercontext.builtin.persistence.oceanbase.experience_index import OceanBaseExperienceFTSIndex
from powercontext.builtin.persistence.oceanbase.profile import OceanBaseConfig, OceanBaseProfile
from powercontext.builtin.persistence.sqlite.atomic_memory_index import SQLiteAtomicMemoryIndex
from powercontext.builtin.persistence.sqlite.experience_index import SQLiteExperienceFTSIndex
from powercontext.builtin.persistence.sqlite.profile import SQLiteConfig, SQLiteProfile
from powercontext.builtin.runtime import BuiltinConfig, composition, open_builtin_contexts

_SCHEMA = [
    "bootstrap_processing_schema",
    "assert_processing_schema_ready",
    "ensure_skill_distribution_schema",
    "ensure_topic_memory_tag_schema",
    "ensure_scope_search_schema",
    "ensure_artifact_revision_metadata_schema",
    "ensure_profile_attribute_config",
    "ensure_portable_timestamp_precision",
]
_PROJECTIONS = [
    "_initialize_atomic_memory_authority",
    "atomic.initialize",
    "atomic.validate_current",
    "refresh_lexical_projections",
    "ensure_artifact_head_searchable_text",
    "assert_atomic_memory_migration_ready",
    "experience.initialize",
]
_TOPICS = "_initialize_archive_aware_topics"


@pytest.fixture
def connection(monkeypatch):
    connection = AsyncMock()
    connection.run_sync.return_value = False
    profile = Mock()
    profile.database.transaction.return_value = nullcontext(connection)
    for backend in (SQLiteProfile, OceanBaseProfile):
        monkeypatch.setattr(backend, "open", Mock(return_value=nullcontext(profile)))
    monkeypatch.setattr(composition, "ensure_supported_atomic_memory_schema", AsyncMock())
    monkeypatch.setattr(composition, "_contexts_lifecycle", Mock(return_value=nullcontext()))
    return connection


async def _open(backend: str, *, worker: bool = False, recovery: bool = False):
    database = (
        SQLiteConfig()
        if backend == "sqlite"
        else OceanBaseConfig(url=SecretStr("mysql+aoceanbase://user@localhost:2881/test?charset=utf8mb4"))
    )
    async with open_builtin_contexts(
        BuiltinConfig(database=database), _topic_memory_worker=worker, _archive_recovery=recovery
    ) as contexts:
        return contexts


def _record_steps(
    monkeypatch: pytest.MonkeyPatch, *, fail_at: str | None = None
) -> tuple[list[str], dict[str, AsyncMock]]:
    steps: list[str] = []

    def recorder(name: str) -> AsyncMock:
        def record(*args, **kwargs) -> None:
            steps.append(name)
            if name == fail_at:
                raise RuntimeError(name)

        return AsyncMock(side_effect=record)

    spies = {name: recorder(name) for name in (*_SCHEMA, *_PROJECTIONS, _TOPICS)}
    for name, spy in spies.items():
        if "." not in name:
            monkeypatch.setattr(composition, name, spy)
    for atomic in (SQLiteAtomicMemoryIndex, OceanBaseAtomicMemoryIndex):
        monkeypatch.setattr(atomic, "initialize", spies["atomic.initialize"])
        monkeypatch.setattr(atomic, "validate_current", spies["atomic.validate_current"])
    for experience in (SQLiteExperienceFTSIndex, OceanBaseExperienceFTSIndex):
        monkeypatch.setattr(experience, "initialize", spies["experience.initialize"])
    return steps, spies


@pytest.mark.parametrize("backend", ["sqlite", "oceanbase"])
@pytest.mark.parametrize(("worker", "recovery"), [(False, False), (False, True), (True, False), (True, True)])
def test_unmanaged_startup_sequence(monkeypatch, connection, backend, worker, recovery) -> None:
    steps, spies = _record_steps(monkeypatch)
    contexts = asyncio.run(_open(backend, worker=worker, recovery=recovery))

    expected = _SCHEMA if worker else _SCHEMA + _PROJECTIONS
    assert steps == [*expected, _TOPICS]
    spies[_TOPICS].assert_awaited_once_with(connection, contexts.topic_memory_index, worker=worker, recovery=recovery)
    spies["ensure_portable_timestamp_precision"].assert_awaited_once_with(connection, composition.BUILTIN_TABLES)
    if not worker:
        spies["refresh_lexical_projections"].assert_awaited_once_with(connection, contexts.atomic_memory_index.table)


def test_lexical_refresh_without_atomic_table(monkeypatch, connection) -> None:
    index = SQLiteAtomicMemoryIndex()
    index.tables = tuple(table for table in index.tables if table is not index.table)
    monkeypatch.setattr(composition, "SQLiteAtomicMemoryIndex", lambda profile: index)
    _, spies = _record_steps(monkeypatch)

    asyncio.run(_open("sqlite"))

    spies["refresh_lexical_projections"].assert_awaited_once_with(connection, None)


@pytest.mark.parametrize(
    ("backend", "managed", "begin"),
    [("sqlite", True, "BEGIN"), ("sqlite", False, "BEGIN IMMEDIATE"), ("oceanbase", True, None)],
)
def test_managed_startup_only_validates(monkeypatch, connection, backend, managed, begin) -> None:
    # A concurrent initializer can register the schema before SQLite grants the writer slot.
    connection.run_sync.side_effect = lambda check: managed or connection.exec_driver_sql.await_count > 0
    bootstrap = AsyncMock()
    validate = AsyncMock()
    monkeypatch.setattr(composition, "_bootstrap_unmanaged_runtime_storage", bootstrap)
    monkeypatch.setattr(composition, "_validate_managed_runtime_storage", validate)

    asyncio.run(_open(backend))

    if begin is not None:
        connection.exec_driver_sql.assert_awaited_once_with(begin)
    bootstrap.assert_not_called()
    validate.assert_awaited_once()


def test_unmanaged_startup_stops_at_first_failure(monkeypatch, connection) -> None:
    steps, _ = _record_steps(monkeypatch, fail_at="atomic.validate_current")

    with pytest.raises(RuntimeError, match=r"atomic\.validate_current"):
        asyncio.run(_open("sqlite"))

    assert steps == [*_SCHEMA, "_initialize_atomic_memory_authority", "atomic.initialize", "atomic.validate_current"]
