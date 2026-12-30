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

"""Transactional storage for the two Server configuration scopes.

The tables are deliberately separate from the application schema registry.
Only an owner of the database lifecycle may create them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from typing import Any, cast

from packaging.version import Version
from pydantic import TypeAdapter
from sqlalchemy import BigInteger, Boolean, Column, DateTime, MetaData, String, Table, Text, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.server.configuration_seed import CONFIG_PARAMETERS, READONLY_PARAMETERS, Level

WRITABLE = {parameter.name: parameter for parameter in CONFIG_PARAMETERS}
MIRRORS = {parameter.name: parameter for parameter in READONLY_PARAMETERS if parameter.read_mode == "mirror"}
DEFAULT_CONFIG_ID = "default"
CONFIG_ID_LENGTH = 128
_schema = MetaData()


def _scope_columns() -> tuple[Column[str], Column[str]]:
    identifier = String(CONFIG_ID_LENGTH).with_variant(String(CONFIG_ID_LENGTH, collation="utf8mb4_bin"), "mysql")
    return Column("level", String(8), primary_key=True), Column("config_id", identifier, primary_key=True)


heads = Table(
    "pc_config_head",
    _schema,
    *_scope_columns(),
    Column("revision", BigInteger, nullable=False),
    Column("software_version", String(64)),
    Column("updated_at", DateTime, nullable=False),
)
parameters = Table(
    "pc_config_parameters",
    _schema,
    *_scope_columns(),
    Column("name", String(128), primary_key=True),
    Column("section", String(16), nullable=False),
    Column("value", Text, nullable=False),
    Column("value_revision", BigInteger),
    Column("is_explicit", Boolean),
    Column("data_type", String(32), nullable=False),
    Column("edit_level", String(16), nullable=False),
    Column("updated_at", DateTime, nullable=False),
    Column("updated_by", String(255), nullable=False),
)


@dataclass(frozen=True, slots=True)
class StoredValue:
    """JSON null is a value. Only mirrors have no assignment flag or value revision."""

    encoded: str
    explicit: bool | None
    value_revision: int | None


@dataclass(frozen=True, slots=True)
class Head:
    revision: int
    software_version: str | None


class ConfigurationConflict(RuntimeError):
    """Another transaction changed the values used for validation."""


def _scope(table: Table, config_id: str):
    return or_(
        and_(table.c.level == "global", table.c.config_id == ""),
        and_(table.c.level == "server", table.c.config_id == config_id),
    )


async def read_heads(connection: AsyncConnection, config_id: str) -> dict[Level, Head]:
    if not config_id or len(config_id) > CONFIG_ID_LENGTH:
        raise ValueError("Invalid configuration identifier")  # noqa: TRY003
    result = await connection.execute(select(heads).where(_scope(heads, config_id)))
    return {r.level: Head(r.revision, r.software_version) for r in result}


_RETENTION = WRITABLE["decision_observation_retention_days"]
_RETENTION_DAYS = TypeAdapter[int | None](_RETENTION.field_info.rebuild_annotation())


async def read_retention_days(connection: AsyncConnection) -> int | None:
    """Lock the current retention policy only when the caller has found expired observations."""
    # SQLite already holds the write lock from appending the observation.
    value = await connection.scalar(
        select(parameters.c.value)
        .where(parameters.c.level == "global", parameters.c.config_id == "", parameters.c.name == _RETENTION.name)
        .with_for_update()
    )
    return None if value is None else _RETENTION_DAYS.validate_json(value)


async def read_values(
    connection: AsyncConnection, config_id: str, *, dynamic_only: bool = False
) -> dict[str, StoredValue]:
    query = select(parameters).where(_scope(parameters, config_id))
    if dynamic_only:
        query = query.where(parameters.c.edit_level == "dynamic")
    result = await connection.execute(query)
    return {r.name: StoredValue(r.value, r.is_explicit, r.value_revision) for r in result}


@cache
def _metadata(name: str) -> dict[str, str]:
    if name in MIRRORS:
        return {
            "section": MIRRORS[name].section,
            "edit_level": "readonly",
            "data_type": "array" if name == "artifact_processing_families" else "string",
        }
    item = WRITABLE[name]
    schema = item.field_schema()
    variants = cast(list[dict[str, Any]], schema.get("anyOf", [schema]))
    kind = next((v.get("type", "object") for v in variants if v.get("type") != "null"), "object")
    return {"section": item.section, "edit_level": item.edit_level, "data_type": kind}


async def initialize_scope(
    connection: AsyncConnection,
    level: Level,
    config_id: str,
    values: Mapping[str, StoredValue],
    software_version: str,
) -> None:
    required = {name for name, item in WRITABLE.items() if item.level == level}
    if level == "global":
        required.update(MIRRORS)
    if required != values.keys():
        raise ValueError("Incomplete initial configuration")  # noqa: TRY003
    scope = {"level": level, "config_id": "" if level == "global" else config_id}
    now = datetime.now(UTC)
    await connection.execute(
        heads.insert().values(
            **scope, revision=1, software_version=software_version if level == "global" else None, updated_at=now
        )
    )
    await _insert_values(connection, level, config_id, values)


async def _insert_values(
    connection: AsyncConnection, level: Level, config_id: str, values: Mapping[str, StoredValue]
) -> None:
    scope = {"level": level, "config_id": "" if level == "global" else config_id}
    now = datetime.now(UTC)
    await connection.execute(
        parameters.insert(),
        [
            {
                **scope,
                "name": name,
                **_metadata(name),
                "value": value.encoded,
                "value_revision": value.value_revision,
                "is_explicit": value.explicit,
                "updated_at": now,
                "updated_by": "startup",
            }
            for name, value in values.items()
        ],
    )


async def update_scope(
    connection: AsyncConnection,
    level: Level,
    config_id: str,
    revision: int,
    changes: Mapping[str, StoredValue],
    actor: str,
) -> None:
    """Advance once per changed scope inside the caller's validation transaction."""
    if not changes:
        return
    await _advance(connection, level, config_id, revision)
    key = "" if level == "global" else config_id
    now = datetime.now(UTC)
    for name, value in sorted(changes.items()):
        definition = MIRRORS[name] if value.explicit is None else WRITABLE[name]
        if definition.level != level:
            raise ValueError("Incorrect configuration scope")  # noqa: TRY003
        result = await connection.execute(
            parameters
            .update()
            .where(parameters.c.level == level, parameters.c.config_id == key, parameters.c.name == name)
            .values(
                value=value.encoded,
                value_revision=value.value_revision,
                is_explicit=value.explicit,
                updated_at=now,
                updated_by=actor,
            )
        )
        if result.rowcount != 1:
            raise ConfigurationConflict


async def _advance(connection: AsyncConnection, level: Level, config_id: str, revision: int) -> None:
    key = "" if level == "global" else config_id
    now = datetime.now(UTC)
    result = await connection.execute(
        heads
        .update()
        .where(heads.c.level == level, heads.c.config_id == key, heads.c.revision == revision)
        .values(revision=revision + 1, updated_at=now)
    )
    if result.rowcount != 1:
        raise ConfigurationConflict


def _new_defaults(names: set[str], previous: str, software_version: str, revision: int) -> dict[str, StoredValue]:
    from powercontext.server.configuration_values import encoded_value

    added = {}
    for name in names:
        item = WRITABLE.get(name)
        if (
            not item
            or not item.introduced_in
            or not Version(previous) < Version(item.introduced_in) <= Version(software_version)
        ):
            raise ValueError("Incomplete managed configuration")  # noqa: TRY003
        added[name] = StoredValue(encoded_value(item.default_value), False, revision + 1)
    return added


async def check_software_version(
    connection: AsyncConnection, current: Head, software_version: str, *, additions: dict[str, list[str]] | None = None
) -> Head:
    """Upgrade every initialized scope in one transaction, including offline instances."""

    previous = current.software_version
    if previous == software_version:
        return current
    if previous is None or Version(previous) > Version(software_version):
        raise ValueError("Unsupported configuration software version")  # noqa: TRY003
    # Claim the upgrade before reading the other scopes. A competing startup
    # must discard its snapshot and restart with the committed definitions.
    result = await connection.execute(
        heads
        .update()
        .where(heads.c.level == "global", heads.c.config_id == "", heads.c.software_version == previous)
        .values(software_version=software_version, updated_at=datetime.now(UTC))
    )
    if result.rowcount != 1:
        raise ConfigurationConflict
    expected = {
        level: {item.name for item in WRITABLE.values() if item.level == level} for level in ("global", "server")
    }
    expected["global"].update(MIRRORS)
    keys = (await connection.execute(select(heads.c.level, heads.c.config_id, heads.c.revision))).all()
    actual = {(row.level, row.config_id): set() for row in keys}
    for row in await connection.execute(select(parameters.c.level, parameters.c.config_id, parameters.c.name)):
        actual[row.level, row.config_id].add(row.name)
    shared_revision = current.revision
    for level, key, revision in keys:
        present = actual[level, key]
        if present - expected[level]:
            raise ValueError("Unsupported configuration definitions")  # noqa: TRY003
        added = _new_defaults(expected[level] - present, previous, software_version, revision)
        if added:
            await _advance(connection, level, key, revision)
            await _insert_values(connection, level, key, added)
            if additions is not None:
                additions[key] = sorted(added)
            if level == "global":
                shared_revision += 1
    return Head(shared_revision, software_version)
