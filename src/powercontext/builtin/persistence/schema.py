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

"""Relational table creation over caller-selected SQLAlchemy metadata."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import Connection, MetaData, Table, inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.schema import CreateColumn, CreateTable, sort_tables

from powercontext.builtin.persistence.atomic_memory_evidence_schema import ATOMIC_MEMORY_EVIDENCE_TABLES
from powercontext.builtin.persistence.bootstrap import mysql_error_code
from powercontext.builtin.persistence.migrations.atomic_memory_evidence import apply_atomic_memory_evidence_migration
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.tables import (
    CANDIDATE_VERSIONS_TABLE,
    SCOPES_TABLE,
    SOURCE_SUBSCRIPTIONS_TABLE,
    SOURCES_TABLE,
)


async def create_tables(connection: AsyncConnection, tables: Sequence[Table], /) -> None:
    """Create selected tables only for unmanaged storage; managed schemas are read-only."""

    names = await connection.run_sync(lambda sync: set(inspect(sync).get_table_names()))
    if "pc_schema_revision" in names:
        if not {table.name for table in tables} <= names:
            raise MigrationError(
                "unsupported_configuration", "The versioned database does not cover the requested feature tables."
            )
        return
    evidence_names = {table.name for table in ATOMIC_MEMORY_EVIDENCE_TABLES}
    if any(table.name in evidence_names or table.name == "pc_sources" for table in tables):
        await apply_atomic_memory_evidence_migration(connection)
    if any(table.name in names and table in _SHARING_COLUMNS for table in tables):
        await connection.run_sync(lambda sync: _upgrade_source_sharing(sync, tables, names))
    if connection.dialect.name == "mysql":
        await connection.run_sync(lambda sync: _create_mysql_tables(sync, tables))
        return

    groups: dict[MetaData, list[Table]] = {}
    for table in tables:
        groups.setdefault(table.metadata, []).append(table)

    for metadata, selected in groups.items():
        await connection.run_sync(
            lambda sync_connection, current=metadata, owned=selected: current.create_all(
                sync_connection,
                tables=owned,
                checkfirst=True,
            )
        )


_SHARING_COLUMNS = {
    SCOPES_TABLE: ("processing_enabled",),
    SOURCES_TABLE: (
        "origin_scope_id",
        "origin_source_type",
        "origin_source_id",
        "origin_key",
        "source_state",
        "share_frozen",
    ),
    CANDIDATE_VERSIONS_TABLE: ("input_sources",),
    SOURCE_SUBSCRIPTIONS_TABLE: (),
}


def _upgrade_source_sharing(connection: Connection, tables: Sequence[Table], names: set[str]) -> None:
    """Extend pre-sharing SDK tables, including interrupted native DDL, without rewriting payloads."""
    for table, columns in _SHARING_COLUMNS.items():
        if table not in tables or table.name not in names:
            continue
        existing = {column["name"] for column in inspect(connection).get_columns(table.name)}
        for name in columns:
            if name in existing:
                continue
            declaration = CreateColumn(table.c[name]).compile(dialect=connection.dialect)
            try:
                connection.exec_driver_sql(f"ALTER TABLE {table.name} ADD COLUMN {declaration}")
            except DBAPIError as error:
                if mysql_error_code(error) != 1060 or name not in {
                    column["name"] for column in inspect(connection).get_columns(table.name)
                }:
                    raise
        if table in (SOURCES_TABLE, SOURCE_SUBSCRIPTIONS_TABLE):
            _ensure_indexes(connection, table)


def _ensure_indexes(connection: Connection, table: Table) -> None:
    """Recover partial index creation and accept a native creation race only for identical keys."""
    if not table.indexes:
        return
    indexes = {index["name"]: index for index in inspect(connection).get_indexes(table.name)}
    for index in sorted(table.indexes, key=lambda item: str(item.name)):
        if index.name not in indexes:
            try:
                index.create(connection)
                continue
            except DBAPIError as error:
                if mysql_error_code(error) != 1061:
                    raise
                indexes = {item["name"]: item for item in inspect(connection).get_indexes(table.name)}
        actual = indexes.get(index.name)
        if (
            actual is None
            or actual["column_names"] != [column.name for column in index.columns]
            or bool(actual["unique"]) != bool(index.unique)
        ):
            raise MigrationError("incompatible_schema", "A required database index has an incompatible definition.")


def _create_mysql_tables(connection: Connection, tables: Sequence[Table]) -> None:
    """Use atomic table creation and normalize only verified index-name races.

    Existing tables are left untouched. This initializes missing tables; it does
    not reconcile existing schemas or replace the explicit migration workflow.
    """
    groups: dict[MetaData, list[Table]] = {}
    for table in dict.fromkeys(tables):
        groups.setdefault(table.metadata, []).append(table)
    for selected in groups.values():
        for table in sort_tables(selected):
            if inspect(connection).has_table(table.name, schema=table.schema):
                continue
            connection.execute(CreateTable(table, if_not_exists=True))
            _ensure_indexes(connection, table)


async def ensure_portable_timestamp_precision(connection: AsyncConnection, tables: Sequence[Table]) -> None:
    """Explicit runtime schema upgrade preserving portable microsecond timestamps."""

    if connection.dialect.name != "mysql":
        return

    portable_columns = {
        "pc_artifacts": "created_at",
        "pc_profile_policies": "updated_at",
        "pc_topic_memory_revision_publications": "published_at",
        "pc_artifact_tags": "assigned_at",
    }
    for table in tables:
        column = portable_columns.get(table.name)
        if column is None:
            continue
        precision = await connection.scalar(
            text(
                "SELECT DATETIME_PRECISION FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table_name AND COLUMN_NAME = :column_name"
            ),
            {"table_name": table.name, "column_name": column},
        )
        if precision is not None and int(precision) < 6:
            nullability = "NULL" if table.c[column].nullable else "NOT NULL"
            await connection.exec_driver_sql(
                f"ALTER TABLE `{table.name}` MODIFY COLUMN `{column}` DATETIME(6) {nullability}"
            )
