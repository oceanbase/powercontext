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

"""OceanBase MySQL-mode profile using the official async SQLAlchemy dialect."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy import Table
from sqlalchemy.dialects import registry as dialect_registry
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from powercontext.builtin.persistence.bootstrap import (
    DEFAULT_DATABASE,
    ensure_database,
    require_existing_database,
    validate_database_name,
)
from powercontext.builtin.persistence.database import AsyncDatabase, is_transaction_contention
from powercontext.builtin.persistence.dream_schema import assert_dream_schema_ready
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.builtin.persistence.schema import create_tables
from powercontext.builtin.persistence.tables import MYSQL_IDENTITY_COLLATION
from powercontext.builtin.persistence.topic_memory_recovery_schema import BUDGET, prepare_topic_memory_recovery_schema
from powercontext.builtin.persistence.vector_backfill import VectorBackfillError

_DIALECT_DRIVER = "mysql+aoceanbase"
_DIALECT_REGISTRY_NAME = "mysql.aoceanbase"
_DIALECT_MODULE = "pyobvector"
_DIALECT_CLASS = "AsyncOceanBaseDialect"
_SCHEMA_COLUMNS_QUERY = """
SELECT TABLE_NAME, COLUMN_NAME, COLLATION_NAME
FROM information_schema.COLUMNS
WHERE TABLE_SCHEMA = DATABASE()
  AND DATA_TYPE = 'varchar'
"""
_SCHEMA_RECREATION_GUIDE = (
    "https://powercontext.oceanbase.io/en/docs/operate/troubleshoot/#oceanbase-startup-rejects-an-incompatible-schema"
)


def normalize_compatibility_mode(row: Sequence[object] | None) -> str | None:
    """Reduce a ``SHOW VARIABLES`` row to an upper-cased tenant mode.

    A missing row, a short row, and a NULL value all mean "no usable mode"
    and normalize to ``None``; any other value is upper-cased.
    """
    if row is None or len(row) < 2:
        return None
    value = row[1]
    if value is None:
        return None
    return str(value).upper()


def is_standalone_seekdb_version(version: object) -> bool:
    """Report whether a server banner identifies a standalone SeekDB server."""
    return isinstance(version, str) and "-OceanBase seekdb-" in version


def supports_online_vector_backfill(version: object) -> bool:
    """Only OceanBase is qualified on the shared MySQL-compatible path."""
    return isinstance(version, str) and ("-OceanBase_CE-v" in version or "-OceanBase-v" in version)


def classify_compatibility(row: Sequence[object] | None, version: object) -> Literal["mysql", "seekdb", "unsupported"]:
    """Classify a server from its tenant-mode row and version banner.

    Shared by the server-run tenant gate and the maintenance identity probe so
    both entries treat a missing, NULL or empty ``ob_compatibility_mode`` the
    same way.
    """
    mode = normalize_compatibility_mode(row)
    if mode == "MYSQL":
        return "mysql"
    if mode in (None, "") and is_standalone_seekdb_version(version):
        return "seekdb"
    return "unsupported"


@dataclass(frozen=True)
class _IdentityCollationMismatch:
    table_name: str
    column_name: str
    actual: str | None

    @property
    def qualified_name(self) -> str:
        """Return the operator-facing table and column name."""

        return f"{self.table_name}.{self.column_name}"


class UnsupportedOceanBaseTenantError(PersistenceError):
    """Raised when the connected tenant is not an OceanBase MySQL tenant."""

    def __init__(self, compatibility_mode: str | None) -> None:
        self.compatibility_mode = compatibility_mode
        description = "missing ob_compatibility_mode" if compatibility_mode is None else repr(compatibility_mode)
        super().__init__(f"OceanBase profile requires a MySQL-compatible tenant; found {description}")


class IncompatibleOceanBaseSchemaError(PersistenceError):
    """Raised when an existing identity column has unsafe comparison semantics."""

    def __init__(self, mismatches: tuple[_IdentityCollationMismatch, ...]) -> None:
        self.columns = tuple(mismatch.qualified_name for mismatch in mismatches)
        details = "; ".join(
            f"{mismatch.qualified_name} uses {mismatch.actual or 'NULL'} (expected {MYSQL_IDENTITY_COLLATION})"
            for mismatch in mismatches
        )
        super().__init__(
            "OceanBase schema has incompatible identity column collations: "
            f"{details}. Back up the database, recreate the PowerContext schema, and restore the data before "
            f"restarting. See {_SCHEMA_RECREATION_GUIDE}"
        )


class OceanBaseConfig(BaseModel):
    """Validated component configuration for an OceanBase async engine."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    kind: Literal["oceanbase"] = "oceanbase"
    url: Annotated[
        SecretStr,
        Field(
            repr=False,
            description="Official async OceanBase URL; an omitted database selects powercontext; database names cannot contain backticks",
        ),
    ]
    echo: bool = False
    pool_pre_ping: bool = True
    pool_size: int = Field(default=32, ge=1, description="Maximum reusable connections per engine")
    max_overflow: int = Field(default=0, ge=0, description="Extra temporary connections allowed per engine")
    pool_timeout: float = Field(
        default=30.0, gt=0, allow_inf_nan=False, description="Seconds to wait for a connection when the pool is full"
    )

    @field_validator("url")
    @classmethod
    def require_official_async_dialect(cls, value: SecretStr) -> SecretStr:
        """Reject sync, generic MySQL and malformed URLs without exposing credentials."""

        url = _validate_oceanbase_url(value.get_secret_value())
        return SecretStr(url.render_as_string(hide_password=False))


class OceanBaseProfile:
    """An initialized OceanBase relational profile with explicit engine ownership."""

    def __init__(self, *, database: AsyncDatabase, tables: tuple[Table, ...]) -> None:
        self.database = database
        self.tables = tables

    @classmethod
    @asynccontextmanager
    async def open(
        cls,
        config: OceanBaseConfig,
        *,
        tables: tuple[Table, ...],
        _archive_recovery: bool = False,
        _spawned_worker: bool = False,
    ) -> AsyncIterator[OceanBaseProfile]:
        """Create, initialize and exclusively own an official OceanBase engine."""

        async with cls._connect(
            config, tables=tables, provision=True, _archive_recovery=_archive_recovery, _spawned_worker=_spawned_worker
        ) as profile:
            yield profile

    @classmethod
    @asynccontextmanager
    async def open_existing(
        cls,
        config: OceanBaseConfig,
        *,
        tables: tuple[Table, ...],
    ) -> AsyncIterator[OceanBaseProfile]:
        """Connect to an already provisioned database without creating one."""

        async with cls._connect(config, tables=tables, provision=False) as profile:
            yield profile

    @classmethod
    @asynccontextmanager
    async def _connect(
        cls,
        config: OceanBaseConfig,
        *,
        tables: tuple[Table, ...],
        provision: bool,
        _archive_recovery: bool = False,
        _spawned_worker: bool = False,
    ) -> AsyncIterator[OceanBaseProfile]:
        from powercontext.builtin.persistence.migrations.server_readiness import current_startup

        provision = provision and current_startup() is None
        _register_official_dialect()
        url = _validate_oceanbase_url(config.url.get_secret_value())
        name = url.database or DEFAULT_DATABASE
        engine = _create_engine(config, url)
        database = AsyncDatabase.own(engine)
        try:
            if provision:
                await ensure_database(
                    engine,
                    lambda: _create_engine(config, url.set(database="")),
                    name=name,
                    require_backend=_require_mysql_tenant,
                )
            else:
                await require_existing_database(engine, name=name)
            async with _initialized_profile(
                cls(database=database, tables=tables),
                _archive_recovery=_archive_recovery,
                _spawned_worker=_spawned_worker,
            ) as profile:
                yield profile
        finally:
            await database.close()

    @classmethod
    @asynccontextmanager
    async def attach(
        cls,
        engine: AsyncEngine,
        *,
        tables: tuple[Table, ...],
    ) -> AsyncIterator[OceanBaseProfile]:
        """Initialize an explicitly selected caller-owned database without replacing its engine."""
        _validate_oceanbase_url(engine.url)
        if not engine.url.database:
            raise ValueError(  # noqa: TRY003
                "Attached OceanBase engines must select a database; use OceanBaseProfile.open for defaults"
            )
        database = AsyncDatabase.attach(engine)
        async with _initialized_profile(cls(database=database, tables=tables)) as profile:
            yield profile


def sibling_database_engines(config: OceanBaseConfig, database: str) -> tuple[AsyncEngine, Callable[[], AsyncEngine]]:
    """Engines for another database of this tenant and for the tenant itself, with this deployment's settings.

    The second engine creates the database when it is missing; see ``ensure_database``.
    """

    _register_official_dialect()
    url = _validate_oceanbase_url(config.url.get_secret_value())
    return _create_engine(config, url.set(database=database)), lambda: _create_engine(config, url.set(database=""))


def _create_engine(config: OceanBaseConfig, url: URL) -> AsyncEngine:
    return create_async_engine(
        url,
        # Match AsyncDatabase's explicit transaction ownership even when the
        # server handshake omits the autocommit status flag.
        connect_args={"init_command": "SET autocommit = 0"},
        isolation_level="READ COMMITTED",
        echo=config.echo,
        hide_parameters=True,
        pool_pre_ping=config.pool_pre_ping,
        pool_size=config.pool_size,
        max_overflow=config.max_overflow,
        pool_timeout=config.pool_timeout,
    )


@asynccontextmanager
async def vector_backfill_guard(
    config: OceanBaseConfig, url: URL
) -> AsyncIterator[Callable[[], Awaitable[None]] | None]:
    """Serialize online backfill on the immutable profile row, outside the request pool."""
    engine = _create_engine(config, url)
    try:
        async with engine.connect() as owner:
            version = (await owner.exec_driver_sql("SELECT VERSION()")).scalar_one()
            if not supports_online_vector_backfill(version):
                yield None
                return
            await owner.exec_driver_sql("START TRANSACTION")
            try:
                rows = await owner.exec_driver_sql(
                    "SELECT singleton FROM pc_server_storage_profile WHERE singleton = 1 FOR UPDATE NOWAIT"
                )
            except DBAPIError as error:
                if is_transaction_contention(error):
                    raise VectorBackfillError("vector_backfill_requires_single_server") from None
                raise
            if rows.scalars().all() != [1]:
                raise VectorBackfillError("embedding_profile_mismatch")
            # A savepoint predating all writes proves the original transaction
            # still exists. Rolling back to it retains the earlier row lock.
            await owner.exec_driver_sql("SAVEPOINT pc_vector_backfill")
            check_lock = asyncio.Lock()
            lost = False

            async def verify() -> None:
                nonlocal lost
                async with check_lock:
                    if lost or owner.invalidated or owner.closed:
                        raise VectorBackfillError("vector_backfill_lock_lost")
                    try:
                        await owner.exec_driver_sql("ROLLBACK TO SAVEPOINT pc_vector_backfill")
                    except SQLAlchemyError:
                        lost = True
                        raise VectorBackfillError("vector_backfill_lock_lost") from None

            yield verify
    finally:
        await engine.dispose()


@asynccontextmanager
async def _initialized_profile(
    profile: OceanBaseProfile, *, _archive_recovery: bool = False, _spawned_worker: bool = False
) -> AsyncIterator[OceanBaseProfile]:
    try:
        async with profile.database.transaction() as connection:
            await _require_mysql_tenant(connection)
        await assert_dream_schema_ready(
            profile.database.engine, _archive_recovery=_archive_recovery, _spawned_worker=_spawned_worker
        )
        if profile.tables:
            await prepare_topic_memory_recovery_schema(
                profile.database.engine, initialize=any(table.name == BUDGET for table in profile.tables)
            )
        async with profile.database.transaction() as connection:
            await _require_compatible_identity_collations(connection, profile.tables)
            await create_tables(connection, profile.tables)
        yield profile
    finally:
        await profile.database.close()


async def _require_mysql_tenant(connection: AsyncConnection) -> None:
    # OceanBase documents this read-only variable as the authoritative tenant
    # mode marker and SHOW VARIABLES as its supported query surface.
    row = (await connection.exec_driver_sql("SHOW VARIABLES LIKE 'ob_compatibility_mode'")).first()
    mode = normalize_compatibility_mode(row)
    if mode == "MYSQL":
        return
    # Standalone SeekDB 1.4 is MySQL-only and no longer exposes the
    # multi-tenant compatibility variable; a present-but-empty or NULL value
    # means the same, so every non-MySQL mode falls back to the version banner.
    version_row = (await connection.exec_driver_sql("SELECT VERSION()")).first()
    version = version_row[0] if version_row is not None else None
    if classify_compatibility(row, version) != "seekdb":
        raise UnsupportedOceanBaseTenantError(mode)


async def _require_compatible_identity_collations(
    connection: AsyncConnection,
    tables: tuple[Table, ...],
) -> None:
    """Reject legacy PowerContext VARCHAR columns with non-binary identity semantics."""

    identity_columns = {
        (table.name, column.name)
        for table in tables
        for column in table.columns
        if getattr(column.type.dialect_impl(connection.dialect), "collation", None) == MYSQL_IDENTITY_COLLATION
    }
    if not identity_columns:
        return

    result = await connection.exec_driver_sql(_SCHEMA_COLUMNS_QUERY)
    incompatible: list[_IdentityCollationMismatch] = []
    for table_name_value, column_name_value, actual_value in result.all():
        table_name = str(table_name_value)
        column_name = str(column_name_value)
        if (table_name, column_name) not in identity_columns:
            continue
        actual_collation = None if actual_value is None else str(actual_value)
        if actual_collation is None or actual_collation.casefold() != MYSQL_IDENTITY_COLLATION.casefold():
            incompatible.append(_IdentityCollationMismatch(table_name, column_name, actual_collation))

    if incompatible:
        raise IncompatibleOceanBaseSchemaError(tuple(sorted(incompatible, key=lambda item: item.qualified_name)))


def _register_official_dialect() -> None:
    # pyobvector publishes the official AsyncOceanBaseDialect but currently
    # documents explicit SQLAlchemy registry setup instead of an entry point.
    dialect_registry.register(_DIALECT_REGISTRY_NAME, _DIALECT_MODULE, _DIALECT_CLASS)


def _validate_oceanbase_url(value: str | URL) -> URL:
    try:
        url = make_url(value)
    except (ArgumentError, TypeError, ValueError):
        raise ValueError("OceanBase profile URL is invalid") from None  # noqa: TRY003

    if url.drivername != _DIALECT_DRIVER:
        raise ValueError(f"OceanBase profile URL must use {_DIALECT_DRIVER}")  # noqa: TRY003
    if not url.username:
        raise ValueError("OceanBase profile URL must include a username")  # noqa: TRY003
    if not url.host:
        raise ValueError("OceanBase profile URL must include a host")  # noqa: TRY003
    if url.port is None or not 1 <= url.port <= 65535:
        raise ValueError("OceanBase profile URL must include an explicit port from 1 to 65535")  # noqa: TRY003
    if url.database is None or url.database == "":
        url = url.set(database=DEFAULT_DATABASE)
    validate_database_name(url.database or DEFAULT_DATABASE)
    if "db" in url.query or "database" in url.query:
        raise ValueError("Select the OceanBase database in the URL path, not db/database query parameters")  # noqa: TRY003
    if url.query.get("charset") != "utf8mb4":
        raise ValueError("OceanBase profile URL must set charset=utf8mb4")  # noqa: TRY003
    return url
