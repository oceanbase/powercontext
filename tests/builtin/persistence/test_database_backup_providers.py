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

"""Recovery point behavior; simulated feature versions do not certify a backend."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import Connection

from powercontext.builtin.persistence.migrations.backup import (
    BackupContext,
    ForkBackupProvider,
    ForkWorkflowAcceptance,
    SQLiteBackupProvider,
    expected_fork_products,
    identify_fork_server,
)
from powercontext.builtin.persistence.migrations.models import MigrationError, digest


def context(*, writers_stopped: bool = True) -> BackupContext:
    return BackupContext(
        database_id="scratch-database",
        source_revision="p0001",
        bundle_checksum="package-checksum",
        maintenance_window_id="window-1",
        objects=("pc_artifacts",),
        writers_stopped=writers_stopped,
    )


def test_sqlite_online_backup_restores_committed_wal_data_and_keeps_original_point(tmp_path: Path) -> None:
    database = tmp_path / "source.db"
    with closing(sqlite3.connect(database)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE pc_artifacts (id INTEGER PRIMARY KEY, content TEXT)")
        writer.execute("INSERT INTO pc_artifacts VALUES (1, 'original')")
        writer.commit()
        assert database.with_name(database.name + "-wal").stat().st_size > 0
        provider = SQLiteBackupProvider(database)
        ref = provider.create_backup(context())
        assert provider.inspect_backup(ref).state == "completed"
        assert provider.inspect_backup(ref).check_level == "integrity_checked"
        assert not provider.inspect_backup(ref).recovery_verified

        writer.execute("UPDATE pc_artifacts SET content='changed'")
        writer.execute("ALTER TABLE pc_artifacts ADD COLUMN changed INTEGER")
        writer.commit()
        restored = tmp_path / "restored.db"
        with closing(sqlite3.connect(ref.location)) as source, closing(sqlite3.connect(restored)) as destination:
            source.backup(destination)
            assert destination.execute("SELECT content FROM pc_artifacts").fetchall() == [("original",)]

        assert provider.create_backup(context()) == ref
        with pytest.raises(MigrationError) as changed_plan:
            provider.create_backup(context().model_copy(update={"bundle_checksum": "different-package"}))
        assert changed_plan.value.code == "backup_failed"
        assert tuple(provider.directory.glob("*.sqlite3")) == (Path(ref.location),)
        second = provider.create_backup(context().model_copy(update={"maintenance_window_id": "window-2"}))
        assert second.location != ref.location
        assert provider.inspect_backup(ref).state == "completed"
        assert provider.restore_plan(ref).automatic is False
        assert Path(ref.location).is_file()


def test_sqlite_rejects_unstopped_writers_before_creating_backup_files(tmp_path: Path) -> None:
    database = tmp_path / "source.db"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("CREATE TABLE pc_artifacts (id INTEGER)")
    provider = SQLiteBackupProvider(database)
    with pytest.raises(MigrationError) as error:
        provider.create_backup(context(writers_stopped=False))
    assert error.value.code == "active_writers"
    assert not provider.directory.exists()


def test_sqlite_changed_original_recovery_point_blocks_inspection_and_restore(tmp_path: Path) -> None:
    database = tmp_path / "source.db"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("CREATE TABLE pc_artifacts (id INTEGER)")
    provider = SQLiteBackupProvider(database)
    ref = provider.create_backup(context())
    with Path(ref.location).open("ab") as changed:
        changed.write(b"modified")
    assert provider.inspect_backup(ref).state == "failed"
    with pytest.raises(MigrationError) as error:
        provider.restore_plan(ref)
    assert error.value.code == "backup_failed"
    assert Path(ref.location).is_file()


def test_sqlite_missing_original_manifest_blocks_retry_without_replacing_snapshot(tmp_path: Path) -> None:
    database = tmp_path / "source.db"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("CREATE TABLE pc_artifacts (id INTEGER)")
    provider = SQLiteBackupProvider(database)
    ref = provider.create_backup(context())
    original = Path(ref.location).read_bytes()
    (provider.directory / f"{ref.ref_id}.json").unlink()
    with pytest.raises(MigrationError) as error:
        provider.create_backup(context())
    assert error.value.code == "backup_failed"
    assert Path(ref.location).read_bytes() == original


def test_sqlite_invalid_target_reports_unsupported_without_creating_anything(tmp_path: Path) -> None:
    database = tmp_path / "invalid.db"
    database.write_text("not a database", encoding="utf-8")
    provider = SQLiteBackupProvider(database)
    assert not provider.capabilities(context()).available
    with pytest.raises(MigrationError) as error:
        provider.create_backup(context())
    assert error.value.code == "backup_unsupported"
    assert not provider.directory.exists()


@pytest.mark.parametrize(
    ("version", "comment", "product", "expected"),
    [
        ("5.7.25-OceanBase seekdb-v1.4.0.0", "OceanBase 4.3.5.3 seekdb (r1.4.0.0)", "seekdb", (1, 4, 0)),
        ("5.7.25", "OceanBase seekdb (r1.1.0.0)", "seekdb", (1, 1, 0)),
        ("5.7.25-OceanBase_CE-v4.6.2.0", "OceanBase", "oceanbase_ai", (4, 6, 2)),
        ("5.7.25-OceanSeek-v4.6.3.0", "OceanSeek", "oceanseek", (4, 6, 3)),
        ("5.7.25-OceanSeek-v4.6.3.0", "OceanBase", "oceanseek", (4, 6, 3)),
        ("5.7.25", "OceanSeek (v4.6.3.0)", "oceanseek", (4, 6, 3)),
        ("8.0.36", "MySQL Community Server", None, None),
        ("5.7.25-OceanBase", "OceanBase seekdb", "seekdb", None),
        ("5.7.25-OceanSeek", "OceanSeek", "oceanseek", None),
    ],
)
def test_server_identity_uses_product_version_instead_of_mysql_handshake_version(
    version: str, comment: str, product: str | None, expected: tuple[int, int, int] | None
) -> None:
    assert identify_fork_server(version, comment) == (product, expected)


class _ReadResult:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self.rows

    def one(self) -> tuple[Any, ...]:
        assert len(self.rows) == 1
        return self.rows[0]

    def scalar_one(self) -> Any:
        return self.one()[0]


class _ReadOnlyServer:
    """Simulated server responses exercise refusal, not successful Fork support."""

    class dialect:
        name = "oceanbase"

    def __init__(
        self,
        version: str,
        comment: str,
        *,
        compatibility_mode: str = "MYSQL",
        grants: list[str] | None = None,
        table_type: str = "BASE TABLE",
    ) -> None:
        self.version = version
        self.comment = comment
        self.compatibility_mode = compatibility_mode
        self.grants = grants if grants is not None else ["GRANT ALL PRIVILEGES ON *.* TO 'root'@'%'"]
        self.table_type = table_type
        self.queries: list[str] = []

    def exec_driver_sql(self, query: str) -> _ReadResult:
        self.queries.append(query)
        if query == "SELECT VERSION()":
            return _ReadResult([(self.version,)])
        if query == "SELECT @@version_comment":
            return _ReadResult([(self.comment,)])
        if query == "SELECT DATABASE()":
            return _ReadResult([("test",)])
        if query == "SHOW VARIABLES LIKE 'ob_compatibility_mode'":
            return _ReadResult([("ob_compatibility_mode", self.compatibility_mode)])
        if query == "SHOW GRANTS":
            return _ReadResult([(grant,) for grant in self.grants])
        if query.startswith("SHOW CREATE TABLE"):
            return _ReadResult([("pc_artifacts", "CREATE TABLE pc_artifacts (id INT PRIMARY KEY)")])
        raise AssertionError(query)

    def execute(self, query: object, parameters: object) -> _ReadResult:
        sql = str(query)
        self.queries.append(sql)
        if "TABLE_NAME, TABLE_TYPE" in sql:
            return _ReadResult([("pc_artifacts", self.table_type)])
        if "COUNT(*)" in sql:
            return _ReadResult([(0,)])
        raise AssertionError(sql)


@pytest.mark.parametrize(
    ("product", "version", "table_available", "database_available"),
    [
        ("seekdb", "1.0.0", False, False),
        ("seekdb", "1.1.0", True, False),
        ("seekdb", "1.2.0", True, True),
        ("oceanbase_ai", "4.6.1", False, False),
        ("oceanbase_ai", "4.6.2", True, True),
        ("oceanseek", "4.6.2", False, False),
        ("oceanseek", "4.6.3", True, True),
    ],
)
def test_product_specific_fork_minimum_never_enables_unaccepted_recovery(
    tmp_path: Path, product: str, version: str, table_available: bool, database_available: bool
) -> None:
    marker = "seekdb" if product == "seekdb" else "OceanSeek" if product == "oceanseek" else "OceanBase_CE"
    server = _ReadOnlyServer(f"5.7.25-{marker}-v{version}", marker)
    provider = ForkBackupProvider(
        cast(Connection, server),
        database_name="test",
        expected_product=cast(Any, product),
        directory=tmp_path / "manifests",
    )
    capability = provider.capabilities(context())
    assert capability.product == product
    assert capability.table_fork_available == table_available
    assert capability.database_fork_available == database_available
    assert not capability.available
    with pytest.raises(MigrationError) as error:
        provider.create_backup(context())
    assert error.value.code == "backup_unsupported"
    assert all(query.startswith(("SELECT", "SHOW")) for query in server.queries)
    assert not provider.directory.exists()


def test_oceanbase_expected_products_accept_oceanseek_and_reject_mismatched_engines(tmp_path: Path) -> None:
    oceanseek = _ReadOnlyServer("5.7.25-OceanSeek-v4.6.3.0", "OceanSeek")
    provider = ForkBackupProvider(
        cast(Connection, oceanseek),
        database_name="test",
        expected_product=expected_fork_products("oceanbase"),
        directory=tmp_path / "manifests",
    )
    capability = provider.capabilities(context())
    assert capability.product == "oceanseek"
    assert capability.server_version == "4.6.3"
    assert capability.table_fork_minimum == "4.6.3"
    assert capability.database_fork_minimum == "4.6.3"
    assert capability.table_fork_available
    assert capability.database_fork_available
    assert not capability.available
    assert capability.reasons == (
        "PC has no accepted object, DDL, restart, and configured-target recovery workflow for this engine.",
    )

    seekdb = _ReadOnlyServer("5.7.25-OceanBase seekdb-v1.4.0.0", "OceanBase seekdb (r1.4.0.0)")
    mismatched = ForkBackupProvider(
        cast(Connection, seekdb),
        database_name="test",
        expected_product=expected_fork_products("oceanbase"),
        directory=tmp_path / "manifests",
    )
    mismatch_capability = mismatched.capabilities(context())
    assert mismatch_capability.product == "seekdb"
    assert not mismatch_capability.available
    assert mismatch_capability.reasons == ("The actual server product or version does not match the selected backend.",)


def test_oceanseek_fork_capabilities_enforce_mysql_mode_grants_and_object_types(tmp_path: Path) -> None:
    version = "5.7.25-OceanSeek-v4.6.3.0"
    comment = "OceanSeek"
    definition = "CREATE TABLE pc_artifacts (id INT PRIMARY KEY)"
    acceptance = ForkWorkflowAcceptance(
        product="oceanseek",
        server_version="4.6.3",
        server_identity_digest=digest([version, comment]),
        method="fork_table",
        schema_fingerprint=digest({"pc_artifacts": definition}),
        bundle_checksum=context().bundle_checksum,
        covered_objects=("pc_artifacts",),
        evidence_reference="oceanseek-unit-acceptance",
        restore_steps=("Restore via FORK TABLE and atomic RENAME TABLE.",),
        ddl_verified=True,
        restart_verified=True,
        restore_to_original_database=True,
        cross_table_consistency_verified=True,
    )

    oracle_tenant = _ReadOnlyServer(version, comment, compatibility_mode="ORACLE")
    oracle_cap = ForkBackupProvider(
        cast(Connection, oracle_tenant),
        database_name="test",
        expected_product=expected_fork_products("oceanbase"),
        directory=tmp_path / "oracle",
        acceptance=acceptance,
    ).capabilities(context())
    assert not oracle_cap.available
    assert oracle_cap.reasons == ("OceanBase and OceanSeek Fork require a verified MySQL user tenant.",)

    no_create = _ReadOnlyServer(version, comment, grants=["GRANT SELECT ON `test`.* TO 'app'@'%'"])
    grant_cap = ForkBackupProvider(
        cast(Connection, no_create),
        database_name="test",
        expected_product=expected_fork_products("oceanbase"),
        directory=tmp_path / "grants",
        acceptance=acceptance,
    ).capabilities(context())
    assert not grant_cap.available
    assert grant_cap.reasons == (
        "Required Fork SELECT/CREATE permissions could not be verified from the current user's direct grants.",
    )

    with_view = _ReadOnlyServer(version, comment, table_type="VIEW")
    view_cap = ForkBackupProvider(
        cast(Connection, with_view),
        database_name="test",
        expected_product=expected_fork_products("oceanbase"),
        directory=tmp_path / "view",
        acceptance=acceptance,
    ).capabilities(context())
    assert not view_cap.available
    assert view_cap.reasons == ("Server product, permissions, objects, or recovery conditions could not be verified.",)

    eligible = _ReadOnlyServer(version, comment, grants=["GRANT SELECT, CREATE ON `test`.* TO 'app'@'%'"])
    eligible_cap = ForkBackupProvider(
        cast(Connection, eligible),
        database_name="test",
        expected_product=expected_fork_products("oceanbase"),
        directory=tmp_path / "ok",
        acceptance=acceptance,
    ).capabilities(context())
    assert eligible_cap.available
    assert eligible_cap.product == "oceanseek"
    assert eligible_cap.method == "fork_table"
    assert eligible_cap.recovery_workflow_accepted


@pytest.mark.skipif(os.environ.get("POWERCONTEXT_TEST_MIGRATION_SEEKDB") != "1", reason="real seekdb probe not enabled")
def test_real_seekdb_reports_engine_fork_version_without_claiming_recovery_acceptance(short_tmp_path: Path) -> None:
    from powercontext.builtin.persistence.seekdb import SeekDBConfig, SeekDBProfile

    async def scenario() -> None:
        async with (
            SeekDBProfile.open(SeekDBConfig(path=short_tmp_path / "seekdb"), tables=()) as profile,
            profile.database.engine.connect() as connection,
        ):
            await connection.exec_driver_sql("CREATE TABLE pc_artifacts (id INT PRIMARY KEY)")
            await connection.commit()

            def inspect_provider(sync: Connection) -> None:
                provider = ForkBackupProvider(
                    sync,
                    database_name=str(sync.exec_driver_sql("SELECT DATABASE()").scalar_one()),
                    expected_product="seekdb",
                    directory=short_tmp_path / "manifests",
                )
                capability = provider.capabilities(context())
                assert capability.product == "seekdb"
                assert capability.server_version is not None
                assert not capability.available
                with pytest.raises(MigrationError) as error:
                    provider.create_backup(context())
                assert error.value.code == "backup_unsupported"
                assert not provider.directory.exists()

            await connection.run_sync(inspect_provider)

    asyncio.run(scenario())


@pytest.mark.skipif(os.environ.get("POWERCONTEXT_TEST_MIGRATION_SEEKDB") != "1", reason="real seekdb probe not enabled")
@pytest.mark.parametrize("database_name", [None, "test", "backup_context"])
def test_real_seekdb_fork_simple_table_survives_ddl_restart_and_original_name_restore(
    short_tmp_path: Path, database_name: str | None
) -> None:
    """Acceptance for one scratch-table shape, not the complete PC schema."""
    from powercontext.builtin.persistence.migrations.connections import MaintenanceConnections
    from powercontext.builtin.persistence.seekdb import SeekDBConfig

    path = short_tmp_path / "seekdb"
    config = SeekDBConfig(path=path) if database_name is None else SeekDBConfig(path=path, database=database_name)
    adapter = MaintenanceConnections(config)

    def create_and_change(connection, identity, _verify):
        assert connection is not None
        assert connection.exec_driver_sql("SELECT DATABASE()").scalar_one() == identity.database_name
        connection.exec_driver_sql("CREATE TABLE pc_artifacts (id INT PRIMARY KEY, content VARCHAR(40))")
        connection.exec_driver_sql("INSERT INTO pc_artifacts VALUES (1, 'original')")
        connection.commit()
        version = str(connection.exec_driver_sql("SELECT VERSION()").scalar_one())
        comment = str(connection.exec_driver_sql("SELECT @@version_comment").scalar_one())
        number = identify_fork_server(version, comment)[1]
        assert number is not None
        definition = str(connection.exec_driver_sql("SHOW CREATE TABLE pc_artifacts").one()[1])
        # This test performs every claimed DDL/restart/restore check below.
        # It does not install this evidence in any production adapter.
        acceptance = ForkWorkflowAcceptance(
            product="seekdb",
            server_version=".".join(str(part) for part in number),
            server_identity_digest=digest([version, comment]),
            method="fork_database",
            schema_fingerprint=digest({"pc_artifacts": definition}),
            bundle_checksum=context().bundle_checksum,
            covered_objects=("pc_artifacts",),
            evidence_reference="scratch-table acceptance executed by this integration test",
            restore_steps=(
                "While stopped, Fork the retained table into a new table in the original configured database.",
                "Rename the current table to a retained name, then atomically give the restored table its original name.",
                "Verify original data and revision; preserve the original Fork database and failed table.",
            ),
            ddl_verified=True,
            restart_verified=True,
            restore_to_original_database=True,
            events_not_supported=True,
        )
        provider = ForkBackupProvider(
            connection,
            database_name=identity.database_name,
            expected_product="seekdb",
            directory=short_tmp_path / "manifests",
            acceptance=acceptance,
        )
        assert provider.capabilities(context()).available
        ref = provider.create_backup(context())
        connection.exec_driver_sql("ALTER TABLE pc_artifacts ADD COLUMN changed INT")
        connection.exec_driver_sql("UPDATE pc_artifacts SET content='changed'")
        connection.commit()
        return ref, acceptance

    # Each maintenance connection closes the engine and embedded instance. The
    # second one reopens the scratch schema without initializing business tables.
    ref, acceptance = adapter.run(create_and_change, writable=True)

    def inspect_and_restore(connection, identity, _verify):
        assert connection is not None
        assert connection.exec_driver_sql("SELECT DATABASE()").scalar_one() == identity.database_name
        provider = ForkBackupProvider(
            connection,
            database_name=identity.database_name,
            expected_product="seekdb",
            directory=short_tmp_path / "manifests",
            acceptance=acceptance,
        )
        assert provider.inspect_backup(ref).state == "completed"
        assert provider.inspect_backup(ref).check_level == "metadata_checked"
        assert not provider.inspect_backup(ref).recovery_verified
        assert not provider.restore_plan(ref).automatic
        # Source DDL and process restart must not replace the original
        # point if the executor lost its own post-backup receipt.
        assert provider.create_backup(context()) == ref
        quote = connection.dialect.identifier_preparer.quote_identifier
        connection.exec_driver_sql(
            f"FORK TABLE {quote(ref.location)}.`pc_artifacts` TO {quote(identity.database_name)}.`pc_restore_probe`"
        )
        connection.exec_driver_sql("RENAME TABLE pc_artifacts TO pc_failed_retained, pc_restore_probe TO pc_artifacts")
        connection.commit()
        assert connection.exec_driver_sql("SELECT id,content FROM pc_artifacts").all() == [(1, "original")]
        assert connection.exec_driver_sql("SELECT content FROM pc_failed_retained").all() == [("changed",)]
        assert connection.exec_driver_sql(
            f"SELECT id,content FROM {quote(ref.location)}.`pc_artifacts`"  # noqa: S608 -- dialect-quoted identifier
        ).all() == [(1, "original")]

    adapter.run(inspect_and_restore, writable=True)


def test_sqlite_backup_rejects_unrecorded_wal_even_when_main_checksum_matches(tmp_path: Path) -> None:
    import hashlib
    import subprocess
    import sys

    database = tmp_path / "source.db"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("CREATE TABLE pc_artifacts (id INTEGER)")
    provider = SQLiteBackupProvider(database)
    ref = provider.create_backup(context())
    # Simulate an older WAL-mode backup and record its main-file checksum.
    with closing(sqlite3.connect(ref.location)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
    ref = ref.model_copy(update={"checksum": hashlib.sha256(Path(ref.location).read_bytes()).hexdigest()})
    (provider.directory / f"{ref.ref_id}.json").write_text(ref.model_dump_json())
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import os,sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
            "c.execute('INSERT INTO pc_artifacts VALUES (7)'); c.commit(); os._exit(0)",
            ref.location,
        ],
        check=True,
    )
    assert hashlib.sha256(Path(ref.location).read_bytes()).hexdigest() == ref.checksum
    assert provider.inspect_backup(ref).state == "failed"
    with pytest.raises(MigrationError, match="backup_failed"):
        provider.restore_plan(ref)
