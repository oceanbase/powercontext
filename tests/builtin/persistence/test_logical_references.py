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

"""Exercise the native reference rules without requiring a native service."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    LargeBinary,
    Table,
    create_engine,
    delete,
    insert,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError

from powercontext.builtin.persistence.logical_references import protect_references
from powercontext.builtin.persistence.tables import (
    ARTIFACT_HEADS_TABLE,
    ARTIFACT_LINEAGE_SOURCES_TABLE,
    ARTIFACT_SOURCE_LOCATORS_TABLE,
    ARTIFACTS_TABLE,
    CANDIDATE_HEADS_TABLE,
    CANDIDATE_VERSIONS_TABLE,
    MEMORY_ENTRY_HEADS_TABLE,
    MEMORY_ENTRY_VERSIONS_TABLE,
    PROFILE_POLICIES_TABLE,
    SCOPES_TABLE,
    SHARED_METADATA,
    SOURCES_TABLE,
)

_RELATIONS = [
    fk
    for table in SHARED_METADATA.sorted_tables
    for fk in sorted(table.foreign_key_constraints, key=lambda fk: fk.column_keys)
]
_TABLES = {table for fk in _RELATIONS for table in [fk.table, fk.referred_table]}


def _row(table: Table) -> dict[str, Any]:
    """Minimal valid payload, including both ends of each optional relation."""
    special = {
        "family": "topic-memory",
        "upstream_family": "topic-memory",
        "upstream_artifact_id": "upstream",
        "source_family": "topic-memory",
        "source_artifact_id": "upstream",
        "target_family": "topic-memory",
        "target_artifact_id": "key",
        "target_revision": 1,
        "result_family": "topic-memory",
        "result_artifact_id": "key",
        "result_revision": 1,
        "pending_candidate_id": "key",
        "referenced_scope_id": "other",
        "parent_scope_id": "other",
        "status": "approved",
        "state": "pending",
        "max_bytes": 512,
        "failure_item_kind": "observation",
        "candidate_set_mode": "scope_heads",
        "result": "matched",
        "event": "selected",
        "target_type": "artifact",
        "end_offset": 2,
        "activation_mode": "automatic",
    }
    defaults = {Boolean: False, Integer: 1, LargeBinary: b"key", DateTime: datetime(2026, 1, 1, tzinfo=UTC)}
    row = {}
    for column in table.columns:
        if column.name in special:
            row[column.name] = special[column.name]
        elif not column.nullable and column.default is None and column.server_default is None:
            row[column.name] = next((v for cls, v in defaults.items() if isinstance(column.type, cls)), "key")
    return row


@pytest.mark.parametrize("fk", _RELATIONS, ids=lambda fk: f"{fk.table.name}-{'-'.join(fk.column_keys)}")
def test_each_logical_reference(fk: ForeignKeyConstraint) -> None:
    # SQLite foreign keys are off on this isolated fixture. Seed the other
    # immediate parents separately to exercise exactly one edge at a time.
    child = _row(fk.table)
    parent = fk.referred_table
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        SHARED_METADATA.create_all(connection, tables=list(_TABLES))
        for other in fk.table.foreign_key_constraints:
            if other is not fk:
                row = _row(other.referred_table)
                row.update({elem.column.name: child[elem.parent.name] for elem in other.elements})
                connection.execute(insert(other.referred_table), row)
    with engine.begin() as connection:
        protect_references(connection)
        with pytest.raises(IntegrityError):
            connection.execute(insert(fk.table).values(**child))
    with engine.begin() as connection:
        keys = {elem.column.name: child[elem.parent.name] for elem in fk.elements}
        connection.execute(insert(parent), {**_row(parent), **keys})
        protect_references(connection)
        connection.execute(insert(fk.table), child)
        selection = [parent.c[name] == value for name, value in keys.items()]
        with pytest.raises(IntegrityError):
            connection.execute(update(parent).where(*selection).values(scope_id="renamed"))
        remove = delete(parent).where(*selection)
        if fk.ondelete == "CASCADE":
            connection.execute(remove)
            assert connection.execute(select(fk.table)).first() is None
        else:
            with pytest.raises(IntegrityError):
                connection.execute(remove)
            assert connection.execute(select(fk.table)).first() is not None
    engine.dispose()


@pytest.fixture
def guarded_connection():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        SHARED_METADATA.create_all(connection, tables=list(_TABLES))
        protect_references(connection)
        yield connection
    engine.dispose()


def test_multilevel_cascade_checks_restrict_before_writing_and_rolls_back(guarded_connection) -> None:
    connection = guarded_connection
    for table in (
        SOURCES_TABLE,
        ARTIFACTS_TABLE,
        ARTIFACT_HEADS_TABLE,
        ARTIFACT_LINEAGE_SOURCES_TABLE,
        ARTIFACT_SOURCE_LOCATORS_TABLE,
    ):
        connection.execute(insert(table), _row(table))
    remove = delete(ARTIFACTS_TABLE)
    with pytest.raises(IntegrityError):
        connection.execute(remove)
    assert connection.execute(select(ARTIFACT_SOURCE_LOCATORS_TABLE)).one()
    connection.execute(delete(ARTIFACT_HEADS_TABLE))
    savepoint = connection.begin_nested()
    connection.execute(remove)
    assert not connection.execute(select(ARTIFACT_LINEAGE_SOURCES_TABLE)).first()
    assert not connection.execute(select(ARTIFACT_SOURCE_LOCATORS_TABLE)).first()
    assert connection.execute(select(SOURCES_TABLE)).one()
    savepoint.rollback()
    assert connection.execute(select(ARTIFACT_LINEAGE_SOURCES_TABLE)).one()
    assert connection.execute(select(ARTIFACT_SOURCE_LOCATORS_TABLE)).one()


def test_scope_cascade_handles_nullable_targets_and_overlapping_paths(guarded_connection) -> None:
    connection = guarded_connection
    connection.execute(insert(SCOPES_TABLE), {**_row(SCOPES_TABLE), "parent_scope_id": None})
    connection.execute(
        insert(CANDIDATE_VERSIONS_TABLE),
        {
            **_row(CANDIDATE_VERSIONS_TABLE),
            "target_family": None,
            "target_artifact_id": None,
            "target_revision": None,
        },
    )
    connection.execute(
        insert(CANDIDATE_HEADS_TABLE),
        {
            **_row(CANDIDATE_HEADS_TABLE),
            "result_family": None,
            "result_artifact_id": None,
            "result_revision": None,
            "status": "pending",
        },
    )
    connection.execute(insert(PROFILE_POLICIES_TABLE), _row(PROFILE_POLICIES_TABLE))
    with pytest.raises(IntegrityError):
        connection.execute(delete(CANDIDATE_VERSIONS_TABLE))
    connection.execute(delete(SCOPES_TABLE))
    for table in (CANDIDATE_VERSIONS_TABLE, CANDIDATE_HEADS_TABLE, PROFILE_POLICIES_TABLE):
        assert connection.execute(select(table)).first() is None


def test_composite_updates_check_all_unique_columns(guarded_connection) -> None:
    connection = guarded_connection
    versions, heads = MEMORY_ENTRY_VERSIONS_TABLE, MEMORY_ENTRY_HEADS_TABLE
    connection.execute(insert(versions), _row(versions))
    connection.execute(insert(heads), _row(heads))
    # entry_id is part of the referenced UNIQUE key but absent from the primary key.
    with pytest.raises(IntegrityError):
        connection.execute(update(versions).values(entry_id="other"))
    with pytest.raises(IntegrityError):
        connection.execute(update(heads).ordered_values((heads.c.entry_id, "other")))
    with pytest.raises(IntegrityError):
        connection.execute(update(heads).values(scope_id="another-scope"))


def test_bulk_insert_and_self_reference_changes_are_atomic(guarded_connection) -> None:
    connection = guarded_connection
    base = {**_row(SCOPES_TABLE), "parent_scope_id": None}
    connection.execute(insert(SCOPES_TABLE), base)
    valid = {**base, "scope_id": "valid", "parent_scope_id": "key"}
    invalid = {**base, "scope_id": "invalid", "parent_scope_id": "missing"}
    with pytest.raises(IntegrityError):
        connection.execute(insert(SCOPES_TABLE), [valid, invalid])
    with pytest.raises(IntegrityError):
        connection.execute(insert(SCOPES_TABLE).values([valid, invalid]))
    with pytest.raises(IntegrityError):
        connection.execute(update(SCOPES_TABLE).values(scope_id="renamed", parent_scope_id="key"))
    assert connection.execute(select(SCOPES_TABLE.c.scope_id)).scalars().all() == ["key"]
    grandchild = {**base, "scope_id": "grandchild", "parent_scope_id": "valid"}
    connection.execute(insert(SCOPES_TABLE), [valid, grandchild])
    assert (
        connection.scalar(select(SCOPES_TABLE.c.parent_scope_id).where(SCOPES_TABLE.c.scope_id == "grandchild"))
        == "valid"
    )
