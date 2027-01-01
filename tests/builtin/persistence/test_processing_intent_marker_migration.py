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

"""Derive the processing intent markers from the counters of existing rows."""

import json
import sqlite3
from contextlib import closing

import pytest

from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
from tests.builtin.persistence.test_portable_storage_migration import apply, configuration, previous_bundle

# scope, dirty, clean, requested, handled
ROWS = (
    ("idle", 0, 0, 0, 0),
    ("acknowledged", 3, 3, 2, 2),
    ("dirty", 4, 3, 2, 2),
    ("requested", 3, 3, 3, 2),
    ("both", 5, 1, 4, 2),
)
MARKERS = "SELECT scope_id,is_requested,is_dirty FROM pc_artifact_processing_intents ORDER BY pending_sequence"
EXPECTED = [("idle", 0, 0), ("acknowledged", 0, 0), ("dirty", 0, 1), ("requested", 1, 0), ("both", 1, 1)]


@pytest.mark.parametrize(("requested", "dirty"), [(0, 1), (1, 0)])
def test_full_verification_rejects_stale_intent_markers_without_repair(tmp_path, requested, dirty):
    runner = SQLiteMigrationRunner(tmp_path / "intents.db", server_bundle(), configuration=configuration(None))
    apply(runner)
    with closing(sqlite3.connect(runner.database)) as connection, connection:
        connection.execute(
            "INSERT INTO pc_artifact_processing_intents (binding_name,scope_id,pending_sequence,dirty_generation,"
            "clean_generation,requested_generation,handled_generation,is_requested,is_dirty) "
            "VALUES ('topic-memory-source-window','scope',1,2,0,2,1,?,?)",
            (requested, dirty),
        )
    before = runner.database.read_bytes()
    startup = SQLiteMigrationRunner(runner.database, runner.bundle, configuration=configuration(None), startup=True)
    assert startup.plan(admission_only=True).state == "ready"
    with pytest.raises(MigrationError, match="data_integrity_error"):
        runner.verify()
    assert runner.database.read_bytes() == before


def test_startup_upgrade_with_stale_intent_markers_cannot_publish_the_target(tmp_path):
    previous = previous_bundle(tmp_path / "old", None, through="v1_6_4")
    database = tmp_path / "intents.db"
    apply(SQLiteMigrationRunner(database, previous, configuration=configuration(None)))
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO pc_artifact_processing_intents (binding_name,scope_id,pending_sequence,dirty_generation,"
            "clean_generation,requested_generation,handled_generation) "
            "VALUES ('topic-memory-source-window','scope',1,2,0,2,1)"
        )
    startup = SQLiteMigrationRunner(database, server_bundle(), configuration=configuration(None), startup=True)
    with pytest.raises(MigrationError, match="data_integrity_error"):
        startup.upgrade_at_startup()
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT version_num FROM pc_schema_revision").fetchall() == [(previous.head,)]
        assert connection.execute(MARKERS).fetchall() == [("scope", 0, 0)]


def test_upgrade_marks_existing_pending_and_dirty_scopes_and_backfill_can_run_again(tmp_path):
    previous = previous_bundle(tmp_path / "old", None, through="v1_6_0")
    config = configuration(None)
    database = tmp_path / "intents.db"
    assert apply(SQLiteMigrationRunner(database, previous, configuration=config)).revision == "v1_6_0"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executemany(
            "INSERT INTO pc_artifact_processing_intents (binding_name,scope_id,pending_sequence,dirty_generation,"
            "clean_generation,requested_generation,handled_generation) VALUES ('topic-memory-source-window',?,?,?,?,?,?)",
            [(scope, sequence, *counters) for sequence, (scope, *counters) in enumerate(ROWS, start=1)],
        )
    upgraded = SQLiteMigrationRunner(database, server_bundle(), configuration=config)
    plan = upgraded.plan()
    assert previous.revisions + plan.revisions == upgraded.bundle.revisions
    assert apply(upgraded).revision == upgraded.bundle.head
    assert upgraded.verify().state == "ready" and not apply(upgraded).changed

    # The first migration after v1_6_0 owns the backfill even when later revisions follow.
    resource = upgraded.bundle.snapshot_directory / f"schemas/sqlite-{plan.revisions[0]}.json"
    backfill = next(sql for sql in json.loads(resource.read_text())["statements"] if sql.startswith("UPDATE"))
    with closing(sqlite3.connect(database)) as connection, connection:
        assert connection.execute(MARKERS).fetchall() == EXPECTED
        indexes = {row[1] for row in connection.execute("PRAGMA index_list('pc_artifact_processing_intents')")}
        assert {"ix_pc_processing_intent_requested", "ix_pc_processing_intent_dirty"} <= indexes
        # An interrupted native upgrade repeats the statement; it only touches rows that disagree.
        assert connection.execute(backfill).rowcount == 0
        connection.execute("UPDATE pc_artifact_processing_intents SET is_requested = 1 - is_requested")
        assert connection.execute(backfill).rowcount == len(ROWS)
        assert connection.execute(MARKERS).fetchall() == EXPECTED
