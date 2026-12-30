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

"""Storage semantics without enabling managed Server startup."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from sqlalchemy import delete

from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.server.config_manager import ConfigManager, ConfigSnapshot
from powercontext.server.configuration_changes import Change, save_changes
from powercontext.server.configuration_store import (
    WRITABLE,
    StoredValue,
    check_software_version,
    heads,
    initialize_scope,
    parameters,
    read_heads,
    read_values,
)
from powercontext.server.configuration_values import parameter_value, resolve_settings


@asynccontextmanager
async def _database(path):
    async with SQLiteProfile.open(SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"), tables=()) as profile:
        db = profile.database
        settings = resolve_settings({}, {})
        async with db.transaction() as connection:
            await connection.run_sync(heads.metadata.create_all)
            for level, key in (("global", ""), ("server", "a"), ("server", "b")):
                values = {
                    name: parameter_value(settings, item) for name, item in WRITABLE.items() if item.level == level
                }
                if level == "global":
                    values.update(
                        database_kind=StoredValue('"sqlite"', None, None),
                        artifact_processing_families=StoredValue("[]", None, None),
                        artifact_processing_supervisor_mode=StoredValue('"global"', None, None),
                    )
                await initialize_scope(connection, level, key, values, "1.0")
        yield db


def test_writes_across_instances_and_model_constraints(tmp_path):
    async def scenario():
        async with _database(tmp_path / "config.db") as db:
            await save_changes(
                db,
                {},
                "a",
                [
                    Change("memory_max_workers", 3, "a"),
                    Change("rerank_model", "test:model"),
                    Change("rerank_base_url", "https://example.org", "b"),
                ],
                "one",
            )
            for rejected in (
                [Change("memory_max_workers", 2, "a"), Change("rerank_model", None)],
                [
                    Change("memory_max_workers", 4, "a"),
                    Change("memory_max_workers", 3, "b"),
                    Change("memory_max_workers", 1, "a"),
                ],
                [Change("memory_max_workers", 5, "a"), Change("memory_max_workers", 5)],
            ):
                with pytest.raises(ValueError):
                    await save_changes(db, {}, "a", rejected, "two")
            async with db.transaction() as connection:
                assert (await read_values(connection, "a"))["memory_max_workers"].encoded == "3"
                assert (await read_heads(connection, "b"))["server"].revision == 2
            saved = await save_changes(
                db, {}, "a", [Change("rerank_model", None), Change("rerank_base_url", None, "b")], "two"
            )
            assert [item.value for item in saved] == [None, None]

    asyncio.run(scenario())


def test_software_upgrade_defaults_all_instances_and_preserves_custom_values(tmp_path, monkeypatch):
    async def scenario():
        async with _database(tmp_path / "upgrade.db") as db:
            await save_changes(db, {}, "a", [Change("memory_max_workers", 7, "b")], "one")
            for name in ("recall_vector_weight", "topic_memory_max_workers"):
                monkeypatch.setitem(WRITABLE, name, replace(WRITABLE[name], introduced_in="1.1"))
            async with db.transaction() as connection:
                await connection.execute(
                    delete(parameters).where(
                        parameters.c.name.in_(["recall_vector_weight", "topic_memory_max_workers"])
                    )
                )
                before = (await read_heads(connection, "a"))["global"]
                assert (await check_software_version(connection, before, "1.2")).revision == 2
            async with db.transaction() as connection:
                for key in ("a", "b"):
                    versions = await read_heads(connection, key)
                    assert versions["global"].software_version == "1.2"
                    items = await read_values(connection, key)
                    assert items["topic_memory_max_workers"] == StoredValue("10", False, versions["server"].revision)
                    assert items["recall_vector_weight"] == StoredValue("1.0", False, 2)
                assert items["memory_max_workers"] == StoredValue("7", True, 2)
                with pytest.raises(ValueError, match="Unsupported"):
                    await check_software_version(connection, versions["global"], "1.1")

    asyncio.run(scenario())


def test_snapshot_preserves_inflight_values_and_noop_edits_do_not_advance(tmp_path):
    async def scenario():
        async with _database(tmp_path / "config.db") as db:
            manager = ConfigManager(db, "a", ConfigSnapshot.fixed(resolve_settings({}, {})))
            assert await manager.refresh()
            first = manager.current
            explicit_default = [Change("memory_max_workers", 1, "a")]
            await save_changes(db, {}, "a", explicit_default, "one")
            assert await manager.refresh()
            async with db.transaction() as connection:
                saved = (await read_values(connection, "a"))["memory_max_workers"]
                assert saved == StoredValue("1", True, 1)
            await save_changes(db, {}, "a", explicit_default, "two")
            await save_changes(db, {}, "b", [Change("memory_max_workers", 8, "b")], "two")
            assert not await manager.refresh()
            await save_changes(
                db, {}, "a", [Change("memory_max_workers", 4, "a"), Change("recall_fts_weight", 0)], "two"
            )
            assert await manager.refresh()
            assert manager.current.values["memory_max_workers"] == 4
            assert manager.current.values["recall_fts_weight"] == 0
            assert first.values["memory_max_workers"] == first.values["recall_fts_weight"] == 1
            assert manager.current.revisions.instance == first.revisions.instance + 2
            assert manager.current.revisions.shared == first.revisions.shared + 1

    asyncio.run(scenario())


def test_concurrent_edits_cannot_disable_both_recall_channels(tmp_path):
    async def scenario():
        async with _database(tmp_path / "config.db") as db:
            attempts = await asyncio.gather(
                save_changes(db, {}, "a", [Change("recall_fts_weight", 0)], "one"),
                save_changes(db, {}, "b", [Change("recall_vector_weight", 0)], "two"),
                return_exceptions=True,
            )
            assert sum(isinstance(attempt, ValueError) for attempt in attempts) == 1
            async with db.transaction() as connection:
                records = await read_values(connection, "a")
                assert {float(records[name].encoded) for name in ("recall_fts_weight", "recall_vector_weight")} == {
                    0,
                    1,
                }
                assert (await read_heads(connection, "b"))["global"].revision == 2

    asyncio.run(scenario())


def test_reject_credentials_in_model_addresses_before_storing_them(tmp_path):
    async def scenario():
        async with _database(tmp_path / "config.db") as db:
            for endpoint in ("https://user:password@example.org/", "https://example.org/?key=token"):
                with pytest.raises(ValueError):
                    await save_changes(
                        db,
                        {},
                        "a",
                        [Change("generation_model", "test:m"), Change("generation_base_url", endpoint)],
                        "one",
                    )
            async with db.transaction() as connection:
                assert (await read_heads(connection, "a"))["global"].revision == 1
                assert (await read_values(connection, "a"))["generation_base_url"].encoded == "null"

    asyncio.run(scenario())
