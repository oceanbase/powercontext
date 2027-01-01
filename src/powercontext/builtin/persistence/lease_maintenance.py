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

"""Recognize historical scheduling rows before offline Processing, Atomic and Topic maintenance."""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import ColumnElement, Connection, and_, func, inspect, or_, select

from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.mysql_schema import _parse_table
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_LEASES_TABLE as LEASES
from powercontext.builtin.persistence.topic_memory_recovery_schema import (
    _sqlite_table,
    recovery_matches,
    recovery_shape,
)

LeaseLayout = Literal["leases_v0", "leases_v1"]


def scheduling_leases(layout: LeaseLayout) -> ColumnElement[bool]:
    """Fence all scheduling groups, even when an old family is no longer registered."""

    group = LEASES.c.supervisor_group
    family = func.substr(group, 10)
    scheduling = or_(
        group == "global",
        and_(group > "artifact:", group < "artifact;", func.trim(family) == family),
    )
    if layout == "leases_v0":
        return scheduling
    return and_(scheduling, LEASES.c.recovery_state.is_(None))


def lease_layout(connection: Connection, *, inventory: dict[str, Any] | None = None) -> LeaseLayout | None:
    """Accept only the original four columns or the registered nullable extension."""

    dialect = connection.dialect.name
    if inventory is not None:
        if LEASES.name not in inventory:
            return None
        table = inventory[LEASES.name]
    elif not inspect(connection).has_table(LEASES.name):
        return None
    elif dialect == "sqlite":
        table = _sqlite_table(connection, LEASES.name)
    else:
        ddl = connection.exec_driver_sql("SHOW CREATE TABLE pc_artifact_processing_leases").one()[1]
        _, table = _parse_table(ddl)
    actual = {LEASES.name: _lease_write_contract(connection, table)}
    if recovery_matches(actual, recovery_shape("leases_v1", dialect), dialect):
        return "leases_v1"
    if not recovery_matches(actual, recovery_shape("leases_v0", dialect), dialect):
        raise MigrationError("incompatible_schema", "The processing lease format is not registered.")
    reserved = select(LEASES.c.supervisor_group).where(LEASES.c.supervisor_group.startswith("dep:")).limit(1)
    if connection.scalar(reserved) is not None:
        raise MigrationError("incompatible_schema", "A legacy supervisor occupies a reserved dependency key.")
    return "leases_v0"


def _lease_write_contract(connection: Connection, table: dict[str, Any]) -> dict[str, Any]:
    """Both lease layouts allow extra ordinary indexes, while unique keys can reject valid writes."""

    if connection.dialect.name == "sqlite" and table["index_sql"]:
        # SQLite also lists unique expression indexes that SQLAlchemy cannot reflect.
        indexes = connection.exec_driver_sql("PRAGMA index_list(pc_artifact_processing_leases)").mappings()
        if not any(index["unique"] and index["origin"] != "pk" for index in indexes):
            return {**table, "indexes": [], "index_sql": []}
    elif connection.dialect.name == "mysql" and table["indexes"]:
        required = {name: index for name, index in table["indexes"].items() if index["unique"] or index.get("kind")}
        return {**table, "indexes": required}
    return table
