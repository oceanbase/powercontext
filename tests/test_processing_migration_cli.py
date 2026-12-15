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

"""Offline maintenance commands expose resumable state without settings values."""

import asyncio
import json
import os
import sqlite3
from typing import Any

import pytest
from click import unstyle
from typer.testing import CliRunner

from powercontext.builtin.persistence.bootstrap import MissingDatabaseError
from powercontext.builtin.persistence.processing_migration import (
    ProcessingSchemaNotReadyError,
    assert_processing_schema_ready,
)
from powercontext.builtin.persistence.seekdb import LegacySeekDBDatabaseError
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.supervision import ArtifactProcessingLeaseRepository
from powercontext.builtin.persistence.tables import BUILTIN_TABLES
from powercontext.cli.app import create_cli
from powercontext.server import cli as server_cli
from powercontext.server.cli import app


def test_processing_maintenance_plan_apply_verify_require_maintenance_and_reuse_receipt(tmp_path, monkeypatch):
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'maintenance.db'}")

    async def setup():
        async with SQLiteProfile.open(config, tables=BUILTIN_TABLES):
            pass

    asyncio.run(setup())
    for key in tuple(os.environ):
        if key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "sqlite")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", config.url)
    cli = create_cli([app])
    runner = CliRunner()
    command = ["server", "processing-migrate"]
    plan = runner.invoke(cli, [*command, "--action", "plan"])
    assert plan.exit_code == 0, plan.output
    assert json.loads(plan.output)["required"] is True
    denied = runner.invoke(cli, [*command, "--action", "apply"])
    assert denied.exit_code == 2
    assert "maintenance-confirmed" in unstyle(denied.output)
    applied = runner.invoke(cli, [*command, "--action", "apply", "--maintenance-confirmed", "--batch-size", "1"])
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.output)["ready"] is True
    verified = runner.invoke(cli, [*command, "--action", "verify"])
    assert verified.exit_code == 0, verified.output
    assert json.loads(verified.output)["ready"] is True
    replay = runner.invoke(cli, [*command, "--action", "apply", "--maintenance-confirmed"])
    assert replay.exit_code == 0, replay.output
    assert config.url not in plan.output + applied.output + verified.output + replay.output


class _ReadOnlyInspection:
    """A backend profile whose read-only opener refuses to provision the database."""

    @classmethod
    def open(cls, config, *, tables):
        raise AssertionError("read-only inspection must not use the provisioning opener")  # noqa: TRY003

    @classmethod
    def open_existing(cls, config, *, tables):
        raise MissingDatabaseError("configured_db")


@pytest.mark.parametrize("action", ["plan", "verify"])
@pytest.mark.parametrize("backend", ["oceanbase", "seekdb"])
def test_processing_inspection_never_provisions_the_configured_database(tmp_path, monkeypatch, action, backend):
    for key in tuple(os.environ):
        if key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)
    # Exercise SDK upkeep after the separate Server ownership check.
    monkeypatch.setattr(server_cli, "_managed_storage", lambda _database: False)
    monkeypatch.setattr(server_cli, "OceanBaseProfile", _ReadOnlyInspection)
    monkeypatch.setattr(server_cli, "SeekDBProfile", _ReadOnlyInspection)
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", backend)
    if backend == "oceanbase":
        monkeypatch.setenv(
            "POWERCONTEXT_SERVER_DATABASE_URL",
            "mysql+aoceanbase://user:password@host:2881/configured_db?charset=utf8mb4",
        )
    else:
        monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_PATH", str(tmp_path / "seekdb"))

    result = CliRunner().invoke(create_cli([app]), ["server", "processing-migrate", "--action", action])

    assert result.exit_code == 2, result.output
    assert "require an existing database" in unstyle(result.output)
    assert "configured_db" in unstyle(result.output)


@pytest.mark.parametrize("action", ["plan", "verify"])
@pytest.mark.parametrize("target_state", ["missing", "empty", "file", "unrecognized"])
def test_processing_inspection_preserves_uninitialized_seekdb_target(tmp_path, monkeypatch, action, target_state):
    for key in tuple(os.environ):
        if key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)
    path = tmp_path / "missing-parent" / "seekdb"
    if target_state == "empty":
        path.mkdir(parents=True)
    elif target_state == "file":
        path.parent.mkdir()
        path.write_bytes(b"retained evidence")
    elif target_state == "unrecognized":
        path.mkdir(parents=True)
        (path / "user-content.txt").write_bytes(b"retained evidence")
    original = {
        item.relative_to(tmp_path): item.read_bytes() if item.is_file() else None for item in tmp_path.rglob("*")
    }

    def unexpected_binding():
        pytest.fail("inspection must reject an uninitialized target before starting the native engine")

    monkeypatch.setattr("powercontext.builtin.persistence.seekdb.profile._load_binding", unexpected_binding)
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "seekdb")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_PATH", str(path))
    result = CliRunner().invoke(create_cli([app]), ["server", "processing-migrate", "--action", action])

    if target_state in {"file", "unrecognized"}:
        assert result.exit_code == 1, result.output
        assert json.loads(result.output)["error"] == "unsupported_target"
    else:
        assert result.exit_code == 2, result.output
        assert "existing seekdb instance" in unstyle(result.output)
    # Shared admission retains its coordination lock beside the target. It must
    # not initialize native storage or change any existing target contents.
    lock = path.with_name(path.name + ".pc-migration.lock")
    assert {
        item.relative_to(tmp_path): item.read_bytes() if item.is_file() else None
        for item in tmp_path.rglob("*")
        if item != lock
    } == original


@pytest.mark.parametrize("action", ["plan", "verify", "apply"])
def test_processing_legacy_seekdb_requires_an_explicit_database_choice(tmp_path, monkeypatch, action):
    class _LegacyRefusal:
        @classmethod
        def open(cls, config, *, tables):
            raise LegacySeekDBDatabaseError(config.path)

        @classmethod
        def open_existing(cls, config, *, tables):
            raise LegacySeekDBDatabaseError(config.path)

    for key in tuple(os.environ):
        if key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(server_cli, "SeekDBProfile", _LegacyRefusal)
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "seekdb")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_PATH", str(tmp_path / "seekdb"))

    result = CliRunner().invoke(
        create_cli([app]), ["server", "processing-migrate", "--action", action, "--maintenance-confirmed"]
    )

    assert result.exit_code == 2, result.output
    assert "POWERCONTEXT_SERVER_DATABASE_DATABASE" in unstyle(result.output)
    assert "Traceback" not in result.output


def _isolate_server_environment(monkeypatch, config: SQLiteConfig) -> None:
    for key in tuple(os.environ):
        if key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "sqlite")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", config.url)


def test_processing_maintenance_plan_does_not_create_a_missing_database(tmp_path, monkeypatch):
    database = tmp_path / "absent" / "maintenance.db"
    _isolate_server_environment(monkeypatch, SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"))

    result = CliRunner().invoke(create_cli([app]), ["server", "processing-migrate", "--action", "plan"])

    assert result.exit_code != 0
    assert not database.parent.exists()
    assert not database.exists()


def test_processing_maintenance_plan_leaves_the_stored_journal_mode_unchanged(tmp_path, monkeypatch):
    path = tmp_path / "maintenance.db"
    asyncio.run(_create_plain_database(SQLiteConfig(url=f"sqlite+aiosqlite:///{path}", journal_mode="DELETE")))
    # The command is configured for WAL but must not write that setting while planning.
    _isolate_server_environment(monkeypatch, SQLiteConfig(url=f"sqlite+aiosqlite:///{path}", journal_mode="WAL"))

    result = CliRunner().invoke(create_cli([app]), ["server", "processing-migrate", "--action", "plan"])

    assert result.exit_code == 0, result.output
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("delete",)


async def _create_plain_database(config: SQLiteConfig) -> None:
    async with SQLiteProfile.open(config, tables=BUILTIN_TABLES):
        pass


def _released_sdk_database(tmp_path, monkeypatch) -> tuple[SQLiteConfig, CliRunner, list[str]]:
    """An unmanaged database as the 1.6.2 SDK leaves it: migrated, a Lease at generation 2, intents, none of the
    intent columns added since (markers, claim and report)."""

    path = tmp_path / "released-sdk.db"
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{path}")

    async def setup():
        async with (
            SQLiteProfile.open(config, tables=BUILTIN_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            await ArtifactProcessingLeaseRepository().start_single_process_term(connection, "holder")

    asyncio.run(setup())
    _isolate_server_environment(monkeypatch, config)
    runner, command = CliRunner(), ["server", "processing-migrate"]
    migrated = runner.invoke(create_cli([app]), [*command, "--action", "apply", "--maintenance-confirmed"])
    assert migrated.exit_code == 0, migrated.output
    with sqlite3.connect(path) as connection:
        for marker in ("requested", "dirty"):
            connection.execute(f"DROP INDEX ix_pc_processing_intent_{marker}")
            connection.execute(f"ALTER TABLE pc_artifact_processing_intents DROP COLUMN is_{marker}")
        for column in ("claim_token", "claim_expires_at", "last_report", "report_generation"):
            connection.execute(f"ALTER TABLE pc_artifact_processing_intents DROP COLUMN {column}")
        # Pending work of every kind: requested, dirty, both, and handled.
        for sequence, (scope, requested, handled, dirty, clean) in enumerate(
            (("requested", 2, 1, 0, 0), ("dirty", 0, 0, 3, 1), ("both", 1, 0, 1, 0), ("handled", 1, 1, 2, 2)), 1
        ):
            connection.execute(
                "INSERT INTO pc_artifact_processing_intents (binding_name, scope_id, pending_sequence, "
                "requested_generation, handled_generation, dirty_generation, clean_generation) VALUES (?,?,?,?,?,?,?)",
                ("memory-source-window", scope, sequence, requested, handled, dirty, clean),
            )
        connection.execute(
            "INSERT OR REPLACE INTO pc_artifact_processing_sequences (singleton, sequence) VALUES (1, 4)"
        )
    return config, runner, command


def _processing_state(config: SQLiteConfig) -> dict[str, Any]:
    with sqlite3.connect(config.url.removeprefix("sqlite+aiosqlite:///")) as connection:
        return {
            "leases": connection.execute(
                "SELECT supervisor_group, supervisor_generation FROM pc_artifact_processing_leases"
            ).fetchall(),
            "marker": connection.execute("SELECT phase, migration_id FROM pc_artifact_processing_schema").fetchall(),
            "dump": tuple(connection.iterdump()),
        }


def _markers(config: SQLiteConfig) -> dict[str, tuple[int, int]]:
    with sqlite3.connect(config.url.removeprefix("sqlite+aiosqlite:///")) as connection:
        rows = connection.execute("SELECT scope_id, is_requested, is_dirty FROM pc_artifact_processing_intents")
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(pc_artifact_processing_intents)")}
    assert {"ix_pc_processing_intent_requested", "ix_pc_processing_intent_dirty"} <= indexes
    return {scope: (requested, dirty) for scope, requested, dirty in rows}


_DERIVED_MARKERS = {"requested": (1, 0), "dirty": (0, 1), "both": (1, 1), "handled": (0, 0)}


@pytest.mark.parametrize("mode_switch", [False, True])
def test_processing_maintenance_adds_the_intent_markers_of_a_released_sdk_database(tmp_path, monkeypatch, mode_switch):
    config, runner, command = _released_sdk_database(tmp_path, monkeypatch)
    cli = create_cli([app])
    identity = ["--migration-id", "mode-switch"] if mode_switch else []
    if mode_switch:
        monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_SUPERVISOR_MODE", "dedicated")
    before = _processing_state(config)
    assert before["leases"] == [("global", 2)] and before["marker"] == [("complete", "rfc1515")]

    plan = runner.invoke(cli, [*command, "--action", "plan", *identity])
    assert plan.exit_code == 0, plan.output
    planned = json.loads(plan.output)
    assert planned["required"] is True and planned["unsupported_schema"] == []
    assert planned["missing_intent_columns"] == [
        "is_requested",
        "is_dirty",
        "claim_token",
        "claim_expires_at",
        "last_report",
        "report_generation",
    ]
    # Planning reads only.
    assert _processing_state(config) == before

    applied = runner.invoke(cli, [*command, "--action", "apply", "--maintenance-confirmed", *identity])
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.output) == {"ready": True, "issues": []}
    assert _markers(config) == _DERIVED_MARKERS
    with sqlite3.connect(config.url.removeprefix("sqlite+aiosqlite:///")) as connection:
        # No claim and no report: every Scope may be put at once.
        assert connection.execute(
            "SELECT DISTINCT claim_token, claim_expires_at, last_report, report_generation "
            "FROM pc_artifact_processing_intents"
        ).fetchall() == [(None, None, None, 0)]
    after = _processing_state(config)
    # Only a mode switch invalidates the Lease, and only once.
    assert after["leases"] == [("global", 3 if mode_switch else 2)]
    assert after["marker"] == [("complete", "mode-switch" if mode_switch else "rfc1515")]

    replanned = json.loads(runner.invoke(cli, [*command, "--action", "plan", *identity]).output)
    assert replanned["required"] is False and replanned["missing_intent_columns"] == []
    again = runner.invoke(cli, [*command, "--action", "apply", "--maintenance-confirmed", *identity])
    assert again.exit_code == 0, again.output
    assert _processing_state(config)["dump"] == after["dump"]


# The intent columns the released SDK predates, in the order the migration adds them.
_LATER_INTENT_COLUMNS = (
    ("is_requested", "BOOLEAN NOT NULL DEFAULT 0"),
    ("is_dirty", "BOOLEAN NOT NULL DEFAULT 0"),
    ("claim_token", "VARCHAR(36)"),
    ("claim_expires_at", "DATETIME"),
    ("last_report", "BLOB"),
    ("report_generation", "BIGINT NOT NULL DEFAULT 0"),
)


def _assert_startup_refused(config: SQLiteConfig) -> None:
    async def check():
        async with SQLiteProfile.open(config, tables=()) as profile, profile.database.transaction() as connection:
            await assert_processing_schema_ready(connection)

    with pytest.raises(ProcessingSchemaNotReadyError):
        asyncio.run(check())


@pytest.mark.parametrize("added", [0, 1, 2, len(_LATER_INTENT_COLUMNS)])
def test_processing_maintenance_reports_an_interrupted_marker_upgrade_until_it_completes(tmp_path, monkeypatch, added):
    config, runner, command = _released_sdk_database(tmp_path, monkeypatch)
    cli = create_cli([app])
    with sqlite3.connect(config.url.removeprefix("sqlite+aiosqlite:///")) as connection:
        # MySQL commits each ADD COLUMN: an interrupted upgrade leaves its phase and some of the
        # columns it added, with every marker at its default and no index.
        connection.execute("UPDATE pc_artifact_processing_schema SET phase = 'intent_columns:complete'")
        for column, definition in _LATER_INTENT_COLUMNS[:added]:
            connection.execute(f"ALTER TABLE pc_artifact_processing_intents ADD COLUMN {column} {definition}")

    plan = runner.invoke(cli, [*command, "--action", "plan"])
    assert plan.exit_code == 0, plan.output
    planned = json.loads(plan.output)
    assert planned["required"] is True and planned["unsupported_schema"] == []
    verified = runner.invoke(cli, [*command, "--action", "verify"])
    assert verified.exit_code == 1
    assert json.loads(verified.output) == {"ready": False, "issues": ["intent marker backfill is not complete"]}
    _assert_startup_refused(config)

    applied = runner.invoke(cli, [*command, "--action", "apply", "--maintenance-confirmed"])
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.output) == {"ready": True, "issues": []}
    assert _markers(config) == _DERIVED_MARKERS
    assert _processing_state(config)["leases"] == [("global", 2)]
    assert _processing_state(config)["marker"] == [("complete", "rfc1515")]


@pytest.mark.parametrize("foreign", [("is_dirty",), ("is_requested", "is_dirty"), ("claim_token",)])
def test_processing_maintenance_refuses_a_marker_column_it_did_not_add(tmp_path, monkeypatch, foreign):
    config, runner, command = _released_sdk_database(tmp_path, monkeypatch)
    cli = create_cli([app])
    with sqlite3.connect(config.url.removeprefix("sqlite+aiosqlite:///")) as connection:
        # An extension column of the same name, holding its owner's values.
        for marker in foreign:
            connection.execute(
                f"ALTER TABLE pc_artifact_processing_intents ADD COLUMN {marker} {dict(_LATER_INTENT_COLUMNS)[marker]}"
            )
            connection.execute(f"UPDATE pc_artifact_processing_intents SET {marker} = 1 WHERE scope_id = 'handled'")  # noqa: S608
    before = _processing_state(config)

    plan = runner.invoke(cli, [*command, "--action", "plan"])
    assert plan.exit_code == 1, plan.output
    assert json.loads(plan.output)["unsupported_schema"] == [
        f"pc_artifact_processing_intents.{marker} was not added by this migration" for marker in foreign
    ]
    for _ in range(2):
        refused = runner.invoke(cli, [*command, "--action", "apply", "--maintenance-confirmed"])
        assert refused.exit_code == 1, refused.output
        assert "Nothing was changed" in refused.output
        assert _processing_state(config) == before
    _assert_startup_refused(config)


def _marked_release_database(tmp_path, monkeypatch) -> tuple[SQLiteConfig, CliRunner, list[str]]:
    """An unmanaged database as the 1.6.3 SDK leaves it: the released SDK's state plus the derived markers and their
    indexes, without the claim and report columns."""

    config, runner, command = _released_sdk_database(tmp_path, monkeypatch)
    with sqlite3.connect(config.url.removeprefix("sqlite+aiosqlite:///")) as connection:
        for marker, condition in (
            ("requested", "requested_generation > handled_generation"),
            ("dirty", "dirty_generation > clean_generation"),
        ):
            connection.execute(
                f"ALTER TABLE pc_artifact_processing_intents ADD COLUMN is_{marker} BOOLEAN NOT NULL DEFAULT 0"
            )
            connection.execute(f"UPDATE pc_artifact_processing_intents SET is_{marker} = {condition}")  # noqa: S608
            connection.execute(
                f"CREATE INDEX ix_pc_processing_intent_{marker} ON pc_artifact_processing_intents "
                f"(binding_name, is_{marker}, pending_sequence)"
            )
    return config, runner, command


def test_processing_maintenance_adds_the_claim_columns_to_a_marked_release_database(tmp_path, monkeypatch):
    config, runner, command = _marked_release_database(tmp_path, monkeypatch)
    cli = create_cli([app])
    before = _processing_state(config)
    verified = runner.invoke(cli, [*command, "--action", "verify"])
    assert json.loads(verified.output) == {
        "ready": False,
        "issues": [
            f"missing pc_artifact_processing_intents.{column}"
            for column in ("claim_token", "claim_expires_at", "last_report", "report_generation")
        ],
    }
    _assert_startup_refused(config)

    plan = runner.invoke(cli, [*command, "--action", "plan"])
    assert plan.exit_code == 0, plan.output
    planned = json.loads(plan.output)
    assert planned["required"] is True and planned["unsupported_schema"] == []
    assert planned["missing_intent_columns"] == ["claim_token", "claim_expires_at", "last_report", "report_generation"]
    assert _processing_state(config) == before

    applied = runner.invoke(cli, [*command, "--action", "apply", "--maintenance-confirmed"])
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.output) == {"ready": True, "issues": []}
    assert _markers(config) == _DERIVED_MARKERS
    with sqlite3.connect(config.url.removeprefix("sqlite+aiosqlite:///")) as connection:
        assert connection.execute(
            "SELECT DISTINCT claim_token, claim_expires_at, last_report, report_generation "
            "FROM pc_artifact_processing_intents"
        ).fetchall() == [(None, None, None, 0)]
    assert _processing_state(config)["leases"] == [("global", 2)]
    assert _processing_state(config)["marker"] == [("complete", "rfc1515")]


@pytest.mark.parametrize("added", [0, 2, 4])
def test_processing_maintenance_resumes_an_interrupted_claim_column_upgrade(tmp_path, monkeypatch, added):
    config, runner, command = _marked_release_database(tmp_path, monkeypatch)
    cli = create_cli([app])
    with sqlite3.connect(config.url.removeprefix("sqlite+aiosqlite:///")) as connection:
        # Interrupted after some of the claim columns were added; with all four the physical schema is complete.
        connection.execute("UPDATE pc_artifact_processing_schema SET phase = 'intent_columns:complete'")
        for column, definition in _LATER_INTENT_COLUMNS[2 : 2 + added]:
            connection.execute(f"ALTER TABLE pc_artifact_processing_intents ADD COLUMN {column} {definition}")

    verified = runner.invoke(cli, [*command, "--action", "verify"])
    assert verified.exit_code == 1
    assert json.loads(verified.output) == {"ready": False, "issues": ["intent marker backfill is not complete"]}
    _assert_startup_refused(config)

    applied = runner.invoke(cli, [*command, "--action", "apply", "--maintenance-confirmed"])
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.output) == {"ready": True, "issues": []}
    assert _markers(config) == _DERIVED_MARKERS
    assert _processing_state(config)["leases"] == [("global", 2)]
    assert _processing_state(config)["marker"] == [("complete", "rfc1515")]


def test_processing_maintenance_refuses_a_claim_column_no_release_added(tmp_path, monkeypatch):
    config, runner, command = _marked_release_database(tmp_path, monkeypatch)
    cli = create_cli([app])
    with sqlite3.connect(config.url.removeprefix("sqlite+aiosqlite:///")) as connection:
        connection.execute("ALTER TABLE pc_artifact_processing_intents ADD COLUMN claim_token VARCHAR(36)")
    before = _processing_state(config)

    plan = runner.invoke(cli, [*command, "--action", "plan"])
    assert plan.exit_code == 1, plan.output
    assert json.loads(plan.output)["unsupported_schema"] == [
        "pc_artifact_processing_intents.claim_token was not added by this migration"
    ]
    refused = runner.invoke(cli, [*command, "--action", "apply", "--maintenance-confirmed"])
    assert refused.exit_code == 1, refused.output
    assert _processing_state(config) == before


@pytest.mark.parametrize("mode_switch", [False, True])
def test_processing_maintenance_refuses_a_schema_it_cannot_upgrade_before_changing_anything(
    tmp_path, monkeypatch, mode_switch
):
    config, runner, command = _released_sdk_database(tmp_path, monkeypatch)
    cli = create_cli([app])
    with sqlite3.connect(config.url.removeprefix("sqlite+aiosqlite:///")) as connection:
        # A difference in an existing table that this migration does not repair.
        connection.execute("ALTER TABLE pc_artifact_processing_migration_receipts DROP COLUMN source_through")
    identity = ["--migration-id", "mode-switch"] if mode_switch else []
    if mode_switch:
        monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_SUPERVISOR_MODE", "dedicated")
    before = _processing_state(config)

    plan = runner.invoke(cli, [*command, "--action", "plan", *identity])
    assert plan.exit_code == 1, plan.output
    planned = json.loads(plan.output)
    assert planned["unsupported_schema"] == ["missing pc_artifact_processing_migration_receipts.source_through"]
    for _ in range(2):
        refused = runner.invoke(cli, [*command, "--action", "apply", "--maintenance-confirmed", *identity])
        assert refused.exit_code == 1, refused.output
        assert "Nothing was changed" in refused.output
        # Neither the markers nor the Lease or the phase changed.
        assert _processing_state(config) == before
