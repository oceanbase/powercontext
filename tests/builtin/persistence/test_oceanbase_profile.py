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

from __future__ import annotations

import asyncio
import os
from contextlib import AbstractAsyncContextManager
from types import TracebackType
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import Column, MetaData, String, Table, select
from sqlalchemy.dialects.mysql import dialect as mysql_dialect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from powercontext.builtin.persistence.oceanbase import (
    IncompatibleOceanBaseSchemaError,
    OceanBaseConfig,
    OceanBaseProfile,
    UnsupportedOceanBaseTenantError,
)
from powercontext.builtin.persistence.oceanbase import profile as oceanbase_profile_module
from powercontext.builtin.persistence.tables import (
    ARTIFACT_LINEAGE_SOURCES_TABLE,
    ARTIFACTS_TABLE,
    SOURCES_TABLE,
    STATISTICS_TABLES,
    identity_string,
)
from powercontext.builtin.persistence.vector_backfill import VectorBackfillError

VALID_URL = "mysql+aoceanbase://root%40tenant:secret@127.0.0.1:2881/powercontext?charset=utf8mb4"


async def _skip_dream_preflight(
    _engine: AsyncEngine, *, _archive_recovery: bool = False, _spawned_worker: bool = False
) -> None:
    """These profile unit tests use engine doubles; read-only preflight has integration coverage."""


class _Result:
    def __init__(self, rows: tuple[tuple[object, ...], ...]) -> None:
        self._rows = rows

    def first(self) -> tuple[object, ...] | None:
        return self._rows[0] if self._rows else None

    def all(self) -> list[tuple[object, ...]]:
        return list(self._rows)

    def scalar_one(self) -> object:
        return self._rows[0][0]


class _Connection:
    def __init__(self, row: tuple[str, str] | None = ("ob_compatibility_mode", "MYSQL")) -> None:
        self.dialect = mysql_dialect()
        self.row = row
        self.statements: list[str] = []

    async def exec_driver_sql(self, statement: str, parameters: object | None = None) -> _Result:
        self.statements.append(statement)
        if statement == "SELECT DATABASE()":
            return _Result((("powercontext",),))
        if "ob_compatibility_mode" in statement:
            return _Result(() if self.row is None else (self.row,))
        return _Result(())


class _SchemaConnection(_Connection):
    def __init__(self, columns: tuple[tuple[object, ...], ...]) -> None:
        super().__init__()
        self.columns = columns

    async def exec_driver_sql(self, statement: str, parameters: object | None = None) -> _Result:
        self.statements.append(statement)
        if statement == "SELECT DATABASE()":
            return _Result((("powercontext",),))
        if "ob_compatibility_mode" in statement:
            return _Result((("ob_compatibility_mode", "MYSQL"),))
        if "LEFT(TABLE_NAME" in statement:
            return _Result(tuple(row for row in self.columns if str(row[0]).startswith("pc_")))
        return _Result(self.columns)


class _Begin(AbstractAsyncContextManager[_Connection]):
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    async def __aenter__(self) -> _Connection:
        return self.connection

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None


class _Engine:
    dialect = mysql_dialect()

    def __init__(
        self,
        *,
        row: tuple[str, str] | None = ("ob_compatibility_mode", "MYSQL"),
        connection: _Connection | None = None,
    ) -> None:
        self.url = make_url(VALID_URL)
        self.connection = connection or _Connection(row)

    def begin(self) -> _Begin:
        return _Begin(self.connection)

    def connect(self) -> _Begin:
        return _Begin(self.connection)

    async def dispose(self) -> None:
        return None


@pytest.mark.parametrize(
    "url",
    [
        "mysql+pymysql://root:secret@127.0.0.1:2881/powercontext?charset=utf8mb4",
        "mysql+aiomysql://root:secret@127.0.0.1:2881/powercontext?charset=utf8mb4",
        "postgresql+asyncpg://root:secret@127.0.0.1:2881/powercontext?charset=utf8mb4",
        "mysql+aoceanbase://root:secret@127.0.0.1/powercontext?charset=utf8mb4",
        "mysql+aoceanbase://root:secret@127.0.0.1:0/powercontext?charset=utf8mb4&unix_socket=/tmp/mysql.sock",
        "mysql+aoceanbase://root:secret@127.0.0.1:2881/powercontext",
    ],
)
def test_config_rejects_non_official_or_incomplete_urls(url: str) -> None:
    with pytest.raises(ValidationError):
        OceanBaseConfig(url=SecretStr(url))


def test_config_and_validation_errors_never_render_the_password() -> None:
    password = "do-not-render-this-password"  # noqa: S105
    config = OceanBaseConfig(
        url=SecretStr(f"mysql+aoceanbase://root:{password}@127.0.0.1:2881/powercontext?charset=utf8mb4")
    )

    assert password not in repr(config)
    assert password not in str(config.model_dump())

    with pytest.raises(ValidationError) as caught:
        OceanBaseConfig.model_validate({
            "url": f"mysql+pymysql://root:{password}@127.0.0.1:2881/powercontext?charset=utf8mb4"
        })
    assert password not in str(caught.value)


def test_official_dialect_builds_an_async_engine_without_opening_a_connection() -> None:
    async def scenario() -> None:
        oceanbase_profile_module._register_official_dialect()
        engine = create_async_engine(VALID_URL)
        try:
            assert engine.url.drivername == "mysql+aoceanbase"
            assert engine.dialect.is_async
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_oceanbase_profile_applies_pool_limits_and_hides_sql_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        captured: dict[str, object] = {}
        engine = _Engine()

        def create_engine(_url: object, **options: object) -> AsyncEngine:
            captured.update(options)
            return cast(AsyncEngine, engine)

        async def create_no_tables(_connection: object, _tables: tuple[Table, ...]) -> None:
            return None

        monkeypatch.setattr(oceanbase_profile_module, "create_async_engine", create_engine)
        monkeypatch.setattr(oceanbase_profile_module, "create_tables", create_no_tables)
        monkeypatch.setattr(oceanbase_profile_module, "assert_dream_schema_ready", _skip_dream_preflight)

        config = OceanBaseConfig(url=SecretStr(VALID_URL), pool_size=7, max_overflow=3, pool_timeout=0.25)
        async with OceanBaseProfile.open(config, tables=()):
            pass

        assert (captured["pool_size"], captured["max_overflow"]) == (7, 3)
        assert captured["pool_timeout"] == 0.25
        assert captured["connect_args"] == {"init_command": "SET autocommit = 0"}
        assert captured["isolation_level"] == "READ COMMITTED"
        assert captured["hide_parameters"] is True

    asyncio.run(scenario())


def test_only_oceanbase_versions_support_online_vector_backfill():
    supports = oceanbase_profile_module.supports_online_vector_backfill
    assert supports("5.7.25-OceanBase_CE-v4.3.5.0")
    assert supports("5.7.25-OceanBase-v4.3.5.0")
    assert not supports("5.7.25-OceanBase seekdb-v1.4.1.1")
    assert not supports("5.7.25-OceanSeek-v4.6.3.0")
    assert not supports("unknown")


def test_backfill_guard_distinguishes_contention_from_a_lost_transaction(monkeypatch):
    config = OceanBaseConfig(url=SecretStr(VALID_URL))
    session = AsyncMock()
    session.invalidated = session.closed = False
    engine = _Engine(connection=session)
    monkeypatch.setattr(oceanbase_profile_module, "_create_engine", lambda *_: engine)
    version = _Result((("5.7.25-OceanBase_CE-v4.3.5.6",),))
    locked = MagicMock()
    locked.scalars.return_value.all.return_value = [1]

    async def scenario():
        busy = OperationalError(None, None, RuntimeError(1205, "sensitive driver text"))
        session.exec_driver_sql.side_effect = [version, None, busy]
        with pytest.raises(VectorBackfillError, match=r"^vector_backfill_requires_single_server$"):
            async with oceanbase_profile_module.vector_backfill_guard(config, engine.url):
                pytest.fail("Another Server holds the profile lock")
        lost = OperationalError(None, None, RuntimeError(1305, "sensitive driver text"))
        session.exec_driver_sql.side_effect = [version, None, locked, None, None, lost]
        async with oceanbase_profile_module.vector_backfill_guard(config, engine.url) as verify:
            assert verify is not None
            await verify()
            # Once the transaction ends, a live connection must not re-acquire ownership.
            for _ in range(2):
                with pytest.raises(VectorBackfillError, match=r"^vector_backfill_lock_lost$"):
                    await verify()
        assert "FOR UPDATE NOWAIT" in session.exec_driver_sql.await_args_list[2].args[0]
        session.exec_driver_sql.assert_awaited_with("ROLLBACK TO SAVEPOINT pc_vector_backfill")

    asyncio.run(scenario())


@pytest.mark.parametrize("row", [None, ("ob_compatibility_mode", "ORACLE")])
def test_profile_requires_an_oceanbase_mysql_tenant(
    row: tuple[str, str] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        engine = _Engine(row=row)

        async def create_no_tables(_connection: object, _tables: tuple[Table, ...]) -> None:
            return None

        monkeypatch.setattr(oceanbase_profile_module, "create_tables", create_no_tables)
        with pytest.raises(UnsupportedOceanBaseTenantError):
            async with OceanBaseProfile.attach(cast(AsyncEngine, engine), tables=()):
                pass

    asyncio.run(scenario())


@pytest.mark.parametrize("version", ["5.7.25-OceanBase seekdb-v1.4.0.0", "8.0.40", "unknown"])
def test_profile_recognizes_mysql_only_seekdb_without_tenant_variable(version, monkeypatch) -> None:
    class Connection(_Connection):
        async def exec_driver_sql(self, statement, parameters=None):
            if statement == "SELECT VERSION()":
                return _Result(((version,),))
            return await super().exec_driver_sql(statement, parameters)

    async def create_no_tables(_connection, _tables):
        pass

    async def scenario():
        engine = _Engine(connection=Connection(row=None))
        monkeypatch.setattr(oceanbase_profile_module, "create_tables", create_no_tables)
        monkeypatch.setattr(oceanbase_profile_module, "assert_dream_schema_ready", _skip_dream_preflight)
        if "seekdb" in version:
            async with OceanBaseProfile.attach(cast(AsyncEngine, engine), tables=()):
                pass
        else:
            with pytest.raises(UnsupportedOceanBaseTenantError):
                async with OceanBaseProfile.attach(cast(AsyncEngine, engine), tables=()):
                    pass

    asyncio.run(scenario())


def test_profile_accepts_an_empty_compatibility_mode_on_a_seekdb_version() -> None:
    class Connection(_Connection):
        async def exec_driver_sql(self, statement, parameters=None):
            if statement == "SELECT VERSION()":
                return _Result((("5.7.25-OceanBase seekdb-v1.4.0.0",),))
            return await super().exec_driver_sql(statement, parameters)

    asyncio.run(
        oceanbase_profile_module._require_mysql_tenant(
            cast(AsyncConnection, Connection(row=("ob_compatibility_mode", "")))
        )
    )


@pytest.mark.parametrize(
    ("row", "version", "expected"),
    [
        (("ob_compatibility_mode", "MYSQL"), "8.0.36", "mysql"),
        (("ob_compatibility_mode", "mysql"), "5.7.25-OceanBase seekdb-v1.4.0.0", "mysql"),
        (None, "5.7.25-OceanBase seekdb-v1.4.0.0", "seekdb"),
        (("ob_compatibility_mode", ""), "5.7.25-OceanBase seekdb-v1.4.0.0", "seekdb"),
        (("ob_compatibility_mode", None), "5.7.25-OceanBase seekdb-v1.4.0.0", "seekdb"),
        (("ob_compatibility_mode", "ORACLE"), "5.7.25-OceanBase seekdb-v1.4.0.0", "unsupported"),
        (None, "8.0.36", "unsupported"),
        (None, None, "unsupported"),
        (("ob_compatibility_mode", ""), "8.0.36", "unsupported"),
    ],
)
def test_classify_compatibility_matrix(row, version, expected) -> None:
    assert oceanbase_profile_module.classify_compatibility(row, version) == expected


def test_profile_rejects_legacy_identity_column_collation(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        extension_table = Table(
            "owned_extensions",
            MetaData(),
            Column("extension_id", identity_string(64)),
            Column("display_name", String(64)),
        )
        engine = _Engine(
            connection=_SchemaConnection((
                ("owned_extensions", "extension_id", "utf8mb4_general_ci"),
                ("owned_extensions", "display_name", "utf8mb4_general_ci"),
                ("pc_sources", "source_id", "utf8mb4_unicode_ci"),
                ("pc_sources", "scope_id", "utf8mb4_general_ci"),
                ("pc_artifacts", "family", "utf8mb4_general_ci"),
                ("pc_artifact_lineage_sources", "source_type", "utf8mb4_general_ci"),
                ("pc_sources", "display_name", "utf8mb4_general_ci"),
                ("pc_notes", "display_name", "utf8mb4_general_ci"),
            ))
        )
        created = False

        async def create_no_tables(_connection: object, _tables: tuple[Table, ...]) -> None:
            nonlocal created
            created = True

        monkeypatch.setattr(oceanbase_profile_module, "create_tables", create_no_tables)
        monkeypatch.setattr(oceanbase_profile_module, "assert_dream_schema_ready", _skip_dream_preflight)
        # Migration acceptance tests exercise schema readiness with real database connections.
        monkeypatch.setattr(oceanbase_profile_module, "prepare_topic_memory_recovery_schema", AsyncMock())
        with pytest.raises(IncompatibleOceanBaseSchemaError, match="utf8mb4_general_ci") as caught:
            async with OceanBaseProfile.attach(
                cast(AsyncEngine, engine),
                tables=(SOURCES_TABLE, ARTIFACTS_TABLE, ARTIFACT_LINEAGE_SOURCES_TABLE, extension_table),
            ):
                pass

        assert not created
        assert caught.value.columns == (
            "owned_extensions.extension_id",
            "pc_artifact_lineage_sources.source_type",
            "pc_artifacts.family",
            "pc_sources.scope_id",
            "pc_sources.source_id",
        )
        message = str(caught.value)
        assert "owned_extensions.extension_id" in message
        assert "pc_artifact_lineage_sources.source_type" in message
        assert "pc_artifacts.family" in message
        assert "pc_sources.scope_id" in message
        assert "pc_sources.source_id" in message
        assert "display_name" not in message
        assert "back up" in message.casefold()
        assert "recreate" in message.casefold()
        assert "restore" in message.casefold()
        assert "secret" not in message

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "columns",
    [
        (),
        (("pc_sources", "scope_id", "UTF8MB4_BIN"),),
        (
            ("pc_notes", "display_name", "utf8mb4_general_ci"),
            ("pc_sources", "display_name", "utf8mb4_general_ci"),
        ),
    ],
)
def test_profile_creates_tables_for_empty_or_compatible_schema(
    columns: tuple[tuple[object, ...], ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        engine = _Engine(connection=_SchemaConnection(columns))
        created: list[tuple[Table, ...]] = []

        async def create_selected_tables(_connection: object, tables: tuple[Table, ...]) -> None:
            created.append(tables)

        monkeypatch.setattr(oceanbase_profile_module, "create_tables", create_selected_tables)
        monkeypatch.setattr(oceanbase_profile_module, "assert_dream_schema_ready", _skip_dream_preflight)
        monkeypatch.setattr(oceanbase_profile_module, "prepare_topic_memory_recovery_schema", AsyncMock())
        selected = (SOURCES_TABLE, *STATISTICS_TABLES)
        async with OceanBaseProfile.attach(cast(AsyncEngine, engine), tables=selected):
            pass

        assert created == [selected]

    asyncio.run(scenario())


LIVE_URL = os.environ.get("POWERCONTEXT_TEST_OCEANBASE_URL")


@pytest.mark.skipif(
    not LIVE_URL,
    reason="set POWERCONTEXT_TEST_OCEANBASE_URL to a dedicated OceanBase MySQL-mode test database",
)
def test_live_oceanbase_profile_smoke() -> None:
    async def scenario() -> None:
        assert LIVE_URL is not None
        async with (
            OceanBaseProfile.open(OceanBaseConfig(url=SecretStr(LIVE_URL)), tables=()) as profile,
            profile.database.transaction() as connection,
        ):
            assert await connection.scalar(select(1)) == 1

    asyncio.run(scenario())


@pytest.mark.skipif(
    not LIVE_URL,
    reason="set POWERCONTEXT_TEST_OCEANBASE_URL to an OceanBase MySQL-mode URL with database creation and deletion privileges",
)
def test_live_oceanbase_profile_rejects_old_schema_collation() -> None:
    async def scenario() -> None:
        assert LIVE_URL is not None
        config = OceanBaseConfig(url=SecretStr(LIVE_URL))
        database_name = f"pc_test_{uuid4().hex}"
        database_created = False
        async with OceanBaseProfile.open(config, tables=()) as server_profile:
            try:
                async with server_profile.database.transaction() as connection:
                    await connection.exec_driver_sql(f"CREATE DATABASE `{database_name}`")
                    database_created = True

                test_url = make_url(LIVE_URL).set(database=database_name).render_as_string(hide_password=False)
                async with OceanBaseProfile.open(
                    OceanBaseConfig(url=SecretStr(test_url)),
                    tables=(),
                ) as setup_profile:
                    async with setup_profile.database.transaction() as connection:
                        await connection.exec_driver_sql(
                            "CREATE TABLE `pc_sources` ("
                            "scope_id VARCHAR(256) CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci NOT NULL, "
                            "source_type VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci NOT NULL, "
                            "source_id VARCHAR(256) CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci NOT NULL, "
                            "payload MEDIUMBLOB NOT NULL, journal_position BIGINT NOT NULL, "
                            "PRIMARY KEY (scope_id, source_type, source_id))"
                        )

                    with pytest.raises(IncompatibleOceanBaseSchemaError) as caught:
                        async with OceanBaseProfile.attach(setup_profile.database.engine, tables=(SOURCES_TABLE,)):
                            pass

                    assert caught.value.columns == (
                        "pc_sources.scope_id",
                        "pc_sources.source_id",
                        "pc_sources.source_type",
                    )
            finally:
                if database_created:
                    async with server_profile.database.transaction() as connection:
                        await connection.exec_driver_sql(f"DROP DATABASE `{database_name}`")

    asyncio.run(scenario())
