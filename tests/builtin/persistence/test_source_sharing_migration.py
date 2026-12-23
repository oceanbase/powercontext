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

"""Released SDK and Server data retain their identity when sharing is introduced."""

import asyncio
import sqlite3
from contextlib import closing

import pytest

from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import BUILTIN_TABLES
from tests.builtin.persistence.test_portable_storage_migration import apply, configuration, previous_bundle


@pytest.mark.parametrize("managed", [True, False])
@pytest.mark.parametrize("revision", ["v1_6_3", "v1_6_4"])
def test_sharing_upgrade_preserves_original_payloads_and_journal_on_reopen(tmp_path, managed, revision):
    database = tmp_path / "old.db"
    config = configuration(None)
    previous = previous_bundle(tmp_path / "old", None, through=revision)
    assert apply(SQLiteMigrationRunner(database, previous, configuration=config)).revision == revision
    original = b'{"name":"original","content":"persisted","materialization":"captured"}'
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO pc_scopes (scope_id,title,summary,scope_id_search,title_search,summary_search,version) "
            "VALUES ('scope','preserved','summary','scope','preserved','summary',1)"
        )
        connection.execute("INSERT INTO pc_source_journal_heads (scope_id,position) VALUES ('scope',1)")
        connection.execute(
            "INSERT INTO pc_sources (scope_id,source_type,source_id,payload,journal_position) VALUES ('scope','content','original',?,1)",
            (original,),
        )
        if not managed:
            connection.execute("DROP TABLE pc_schema_revision")
            # An unmanaged SDK may have stopped after only some of the additive DDL.
            connection.execute("ALTER TABLE pc_sources ADD COLUMN origin_scope_id VARCHAR(256)")
    if managed:
        upgraded = SQLiteMigrationRunner(database, server_bundle(), configuration=config)
        plan = upgraded.plan()
        assert plan.revisions == (("v1_6_4", "000") if revision == "v1_6_3" else ("000",))
        assert {"pc_sources_subscriptions", "pc_artifact_processing_queue"} <= set(plan.affected_objects)
        assert apply(upgraded).revision == "000"
        assert upgraded.verify().state == "ready" and not apply(upgraded).changed
    else:

        async def reopen():
            for _ in range(2):
                async with SQLiteProfile.open(
                    SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"), tables=BUILTIN_TABLES
                ):
                    pass

        asyncio.run(reopen())

    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT version,processing_enabled FROM pc_scopes").fetchall() == [(1, 1)]
        assert connection.execute(
            "SELECT payload,journal_position,origin_scope_id,origin_source_type,origin_source_id,origin_key,source_state,share_frozen FROM pc_sources"
        ).fetchall() == [(original, 1, None, None, None, None, "active", 0)]
        assert connection.execute("SELECT position FROM pc_source_journal_heads").fetchall() == [(1,)]
        assert not connection.execute("SELECT input_sources FROM pc_candidate_versions").fetchall()
        assert not connection.execute("SELECT * FROM pc_sources_subscriptions").fetchall()
        assert not connection.execute("SELECT * FROM pc_artifact_processing_queue").fetchall()
