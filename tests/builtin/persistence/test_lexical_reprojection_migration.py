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

"""A database written by a previous analyzer is reprojected by a registered step."""

import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import create_engine

from powercontext.builtin.artifacts.search import TEXT_ANALYZER_VERSION, analyze_text
from powercontext.builtin.persistence.experience_index import APPROVED_ARTIFACT_PROJECTION_VERSION
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.server_readiness import check_server_schema
from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
from tests.builtin.persistence.test_portable_storage_migration import apply, configuration, previous_bundle

# The analyzer that produced the projections of every released database.
PREVIOUS_ANALYZER = "jieba-0.42.1-words-v1"
CURRENT_VERSIONS = {
    "pc_atomic_memory_current": TEXT_ANALYZER_VERSION,
    "pc_topic_memory_active_topics": TEXT_ANALYZER_VERSION,
    "pc_topic_memory_active_chunks": TEXT_ANALYZER_VERSION,
    "pc_artifact_heads": APPROVED_ARTIFACT_PROJECTION_VERSION,
}


def _released_database(tmp_path):
    """Build the 1.6.0 managed database and write its released projections."""
    previous = previous_bundle(tmp_path / "old", None, through="v1_6_0")
    database = tmp_path / "projections.db"
    runner = SQLiteMigrationRunner(database, previous, configuration=configuration(None))
    assert apply(runner).revision == "v1_6_0"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO pc_artifacts (scope_id,family,artifact_id,revision,content) "
            "VALUES ('scope','topic-memory','topic-1',1,X'7b7d')"
        )
        connection.execute(
            "INSERT INTO pc_topic_memory_revision_publications (scope_id,family,artifact_id,revision,published_at) "
            "VALUES ('scope','topic-memory','topic-1',1,'2026-01-01')"
        )
        connection.execute(
            "INSERT INTO pc_artifact_heads (scope_id,family,artifact_id,revision,searchable_text,lifecycle_state) "
            "VALUES ('scope','topic-memory','topic-1',1,'released terms','active')"
        )
        connection.execute(
            "INSERT INTO pc_topic_memory_active_topics "
            "(scope_id,family,artifact_id,revision,title,summary,searchable_text,source_count) "
            "VALUES ('scope','topic-memory','topic-1',1,'季度目标','保留原文','released terms',1)"
        )
        connection.execute(
            "INSERT INTO pc_topic_memory_active_chunks "
            "(scope_id,family,artifact_id,revision,chunk_ordinal,start_offset,end_offset,chunk_text,"
            "searchable_text,policy_version) "
            "VALUES ('scope','topic-memory','topic-1',1,0,0,4,'保留原文','released terms','v1')"
        )
        # Released builds record their own analyzer, which is no longer the
        # analyzer of the installed build.
        connection.executemany(
            "UPDATE pc_lexical_projection_versions SET analyzer_version=? WHERE projection=?",
            [(PREVIOUS_ANALYZER, name) for name in CURRENT_VERSIONS],
        )
    return database


def _versions(database):
    with closing(sqlite3.connect(database)) as connection, connection:
        return dict(connection.execute("SELECT projection, analyzer_version FROM pc_lexical_projection_versions"))


def _topic_text(database):
    with closing(sqlite3.connect(database)) as connection, connection:
        return connection.execute(
            "SELECT searchable_text FROM pc_topic_memory_active_topics WHERE artifact_id='topic-1'"
        ).fetchone()[0]


def test_released_database_is_reprojected_by_the_registered_step(tmp_path):
    database = _released_database(tmp_path)
    assert _versions(database) == dict.fromkeys(CURRENT_VERSIONS, PREVIOUS_ANALYZER)
    assert _topic_text(database) == "released terms"

    upgraded = SQLiteMigrationRunner(database, server_bundle(), configuration=configuration(None))
    plan = upgraded.plan()
    assert plan.source_revision == "v1_6_0" and plan.target_revision == "000"
    assert plan.domain_steps == ("lexical_reprojection",)
    assert apply(upgraded).revision == "000"
    assert upgraded.verify().state == "ready" and not apply(upgraded).changed

    assert _versions(database) == CURRENT_VERSIONS
    assert _topic_text(database) == analyze_text("季度目标\n保留原文")
    with closing(sqlite3.connect(database)) as connection, connection:
        assert connection.execute("SELECT title, summary FROM pc_topic_memory_active_topics").fetchone() == (
            "季度目标",
            "保留原文",
        )


def test_reprojection_is_required_before_a_current_database_is_admitted(tmp_path):
    database = _released_database(tmp_path)
    upgraded = SQLiteMigrationRunner(database, server_bundle(), configuration=configuration(None))
    assert apply(upgraded).revision == "000"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "UPDATE pc_lexical_projection_versions SET analyzer_version=? WHERE projection='pc_artifact_heads'",
            (PREVIOUS_ANALYZER,),
        )
    reopened = SQLiteMigrationRunner(database, server_bundle(), configuration=configuration(None))
    with pytest.raises(MigrationError, match="projection_migration_required"):
        reopened.plan()


def test_managed_startup_is_refused_until_the_reprojection_ran(tmp_path):
    database = _released_database(tmp_path)
    engine = create_engine(f"sqlite:///{database}")
    try:
        # The released database has not reached the registered head yet, so startup
        # asks for the upgrade instead of opening stale projections.
        with engine.connect() as connection, pytest.raises(MigrationError, match="migration_required"):
            check_server_schema(connection)
        assert (
            apply(SQLiteMigrationRunner(database, server_bundle(), configuration=configuration(None))).revision == "000"
        )
        with engine.connect() as connection:
            check_server_schema(connection)
    finally:
        engine.dispose()
