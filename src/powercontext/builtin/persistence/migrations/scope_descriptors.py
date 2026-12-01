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

"""Registered Scope descriptor repair without changing managed schema."""

from __future__ import annotations

import hashlib
from pathlib import Path

from sqlalchemy import Connection, inspect, text
from typing_extensions import override

from .bundle import sqlite_inventory
from .connections import BackendIdentity
from .maintenance import ManagedMaintenanceRunner
from .models import digest
from .mysql_schema import mysql_inventory
from .server_readiness import check_server_schema


def _missing_scope_ids(connection: Connection) -> set[str]:
    scope_ids: set[str] = set()
    inspector = inspect(connection)
    for name in inspector.get_table_names():
        if not name.startswith("pc_") or name == "pc_scopes":
            continue
        columns = {c["name"] for c in inspector.get_columns(name)}
        if "scope_id" not in columns:
            continue
        rows = connection.execute(
            text(f'SELECT DISTINCT scope_id FROM "{name}" WHERE scope_id IS NOT NULL')
            if connection.dialect.name == "sqlite"
            else text(f"SELECT DISTINCT scope_id FROM `{name}` WHERE scope_id IS NOT NULL")
        )
        scope_ids.update(str(row[0]) for row in rows if row[0])
    if not scope_ids:
        return set()
    existing = {str(row[0]) for row in connection.execute(text("SELECT scope_id FROM pc_scopes"))}
    return scope_ids - existing


def count_invalid_scope_descriptors(connection: Connection) -> int:
    """Return the count of pc_scopes rows or referenced scopes needing descriptor repair."""
    blank_count = int(
        connection.execute(
            text(
                "SELECT COUNT(*) FROM pc_scopes WHERE "
                "title IS NULL OR trim(title) = '' OR "
                "summary IS NULL OR trim(summary) = '' OR "
                "scope_id_search IS NULL OR trim(scope_id_search) = '' OR "
                "title_search IS NULL OR trim(title_search) = '' OR "
                "summary_search IS NULL OR trim(summary_search) = ''"
            )
        ).scalar_one()
    )
    return blank_count + len(_missing_scope_ids(connection))


def repair_scope_descriptors(connection: Connection) -> None:
    """Backfill missing scopes and repair blank title/summary/search fields."""
    for scope_id in sorted(_missing_scope_ids(connection)):
        connection.execute(
            text(
                "INSERT INTO pc_scopes (scope_id,title,summary,scope_id_search,title_search,summary_search,version) "
                "SELECT :scope,:scope,:scope,:scope,:scope,:scope,1 "
                "WHERE NOT EXISTS (SELECT 1 FROM pc_scopes WHERE scope_id=:scope)"
            ),
            {"scope": scope_id},
        )
    connection.execute(
        text(
            "UPDATE pc_scopes SET title = scope_id, title_search = scope_id "
            "WHERE title IS NULL OR trim(title) = ''"
        )
    )
    connection.execute(
        text(
            "UPDATE pc_scopes SET summary = scope_id, summary_search = scope_id "
            "WHERE summary IS NULL OR trim(summary) = ''"
        )
    )
    connection.execute(
        text(
            "UPDATE pc_scopes SET scope_id_search = scope_id "
            "WHERE scope_id_search IS NULL OR trim(scope_id_search) = ''"
        )
    )
    connection.execute(
        text(
            "UPDATE pc_scopes SET title_search = title "
            "WHERE title_search IS NULL OR trim(title_search) = ''"
        )
    )
    connection.execute(
        text(
            "UPDATE pc_scopes SET summary_search = summary "
            "WHERE summary_search IS NULL OR trim(summary_search) = ''"
        )
    )


class ScopeDescriptorsMigrationRunner(ManagedMaintenanceRunner):
    """Repair blank or missing Scope descriptors inside a locked maintenance transaction."""

    operation = "scope_descriptors"
    affected_objects: tuple[str, ...] = ("pc_scopes",)

    def __init__(self, *args, **kwargs):
        super().__init__(
            *args,
            implementation_checksum=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            **kwargs,
        )

    @override
    def _state(self, connection: Connection, identity: BackendIdentity) -> tuple[str, bool, bool]:
        check_server_schema(connection)
        required = count_invalid_scope_descriptors(connection) > 0
        snapshot = hashlib.sha256()
        rows = connection.execute(
            text(
                "SELECT scope_id, title, summary, scope_id_search, title_search, summary_search "
                "FROM pc_scopes ORDER BY scope_id"
            )
        ).tuples()
        for row in rows:
            snapshot.update(digest(tuple(row)).encode())
        fingerprint = digest({
            "schema": sqlite_inventory(connection) if identity.product == "sqlite" else mysql_inventory(connection),
            "scopes": snapshot.hexdigest(),
        })
        return fingerprint, required, not required

    @override
    def _apply_operation(self, connection: Connection, guard) -> None:
        repair_scope_descriptors(connection)
        guard()
