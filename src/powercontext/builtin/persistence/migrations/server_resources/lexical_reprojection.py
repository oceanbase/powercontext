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

"""Rebuild the derived search projections for the analyzer of the running build.

The analyzer version is part of every projection identity. A database written by
an earlier release therefore keeps projections tokenized by that release, and
managed startup refuses it until a registered revision rebuilds them. This step
is that revision: it re-derives every searchable projection from its
authoritative record and records the version of the analyzing build.
"""

from powercontext.builtin.persistence.experience_index import (
    APPROVED_ARTIFACT_PROJECTION_VERSION,
    rebuild_experience_projections,
    rebuild_skill_projections,
)
from powercontext.builtin.persistence.lexical_projection import (
    LEXICAL_ANALYZER_VERSION,
    record_lexical_projection_version,
    refresh_lexical_projections,
)
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.pinned import finish, pinned


def preflight(connection, *, configuration):
    """Every projection here is derived, so no stored value can refuse the rebuild.

    Readiness runs before this revision's schema work, and the helpers this step
    refreshes are created by earlier revisions; rebuilding them is the step's job,
    so nothing is asserted here.
    """


def apply(connection, *, configuration):
    """Re-derive every projection, then record the version that produced it."""
    async_connection = pinned(connection)
    from powercontext.builtin.persistence.atomic_memory_index_schema import atomic_memory_current_table

    finish(refresh_lexical_projections(async_connection, atomic_memory_current_table()))
    finish(rebuild_experience_projections(async_connection))
    finish(rebuild_skill_projections(async_connection))
    finish(
        record_lexical_projection_version(
            async_connection, "pc_artifact_heads", version=APPROVED_ARTIFACT_PROJECTION_VERSION
        )
    )
    if connection.dialect.name == "sqlite":
        from powercontext.builtin.persistence.sqlite.atomic_memory_index import SQLiteAtomicMemoryIndex

        finish(SQLiteAtomicMemoryIndex().rebuild_fts(async_connection))
        connection.exec_driver_sql("DELETE FROM pc_artifact_fts")
        connection.exec_driver_sql(
            "INSERT INTO pc_artifact_fts (scope_id,family,artifact_id,revision,searchable_text) SELECT scope_id,family,artifact_id,revision,searchable_text FROM pc_artifact_heads WHERE family IN ('experience','skill') AND searchable_text IS NOT NULL"
        )
        # Both FTS tables are registered schema; this initializer only refreshes
        # their rows and existing marker when the analyzer has changed. The
        # retrieval shape belongs to the deployment profile, not to this rebuild.
        from powercontext.builtin.persistence.sqlite.topic_memory_index import SQLiteTopicMemoryFTSIndex

        finish(SQLiteTopicMemoryFTSIndex().initialize(async_connection))
    else:
        from powercontext.builtin.persistence.oceanbase.topic_memory_index import OceanBaseTopicMemoryFTSIndex

        finish(OceanBaseTopicMemoryFTSIndex().initialize(async_connection))


def verify(connection, *, configuration):
    validate(connection, configuration=configuration)


def validate(connection, *, configuration):
    """Require every recorded projection version to name the analyzer of this build."""
    expected = {
        "pc_atomic_memory_current": LEXICAL_ANALYZER_VERSION,
        "pc_topic_memory_active_topics": LEXICAL_ANALYZER_VERSION,
        "pc_topic_memory_active_chunks": LEXICAL_ANALYZER_VERSION,
        "pc_artifact_heads": APPROVED_ARTIFACT_PROJECTION_VERSION,
    }
    actual = dict(
        connection
        .exec_driver_sql("SELECT projection, analyzer_version FROM pc_lexical_projection_versions")
        .tuples()
        .all()
    )
    if actual != expected:
        raise MigrationError("projection_migration_required", "The registered search projections are not current.")
