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

"""Generic diagnostics are read-only. Specialized migrations retain explicit plan acceptance."""

import asyncio
import json
import os
import socket
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import typer
from click import unstyle
from pymysql.err import OperationalError as MySQLError
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine
from typer.testing import CliRunner

from powercontext.builtin.persistence.migrations import connections
from powercontext.builtin.persistence.migrations.connections import BackendIdentity, MaintenanceConnections
from powercontext.builtin.persistence.migrations.deployment import production_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError, MigrationResult
from powercontext.builtin.persistence.migrations.mysql import MySQLMigrationRunner
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import BUILTIN_TABLES
from powercontext.builtin.persistence.topic_memory_recovery_schema import recovery_statements
from powercontext.cli.app import create_cli
from powercontext.server import database_migration
from powercontext.server.cli import app


def _configure(
    tmp_path: Path, monkeypatch, *, existing: bool = False, complete: bool = False
) -> tuple[Path, typer.Typer]:
    for key in tuple(os.environ):
        if key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)
    database = tmp_path / "database" / "server.db"
    environment = tmp_path / "deployment.env"
    environment.write_text(
        f"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nPOWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{database.as_posix()}\n",
        encoding="utf-8",
    )
    if existing:
        database.parent.mkdir(parents=True)
        bundle = production_bundle()
        schema = json.loads((bundle.snapshot_directory / "schemas/pre_dream.json").read_text())
        with closing(sqlite3.connect(database)) as connection, connection:
            for statement in schema["sqlite"]:
                connection.execute(statement)
    if complete:

        async def initialize() -> None:
            async with SQLiteProfile.open(SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"), tables=BUILTIN_TABLES):
                pass

        asyncio.run(initialize())
    # Exercise domain helpers with Typer's actual option parsing and prompts.
    # This group is deliberately separate from the public Server commands.
    helpers = typer.Typer()
    helpers.command()(database_migration.plan)
    helpers.command()(database_migration.apply)
    helpers.command()(database_migration.verify)
    return database, helpers


def _invoke(
    command: typer.Typer,
    action: str,
    tmp_path: Path,
    *options: str,
    bundle: str = "artifacts",
    prompt_input: str | None = None,
):
    return CliRunner().invoke(
        command,
        [action, "--bundle", bundle, "--env-file", str(tmp_path / "deployment.env"), *options],
        input=prompt_input,
    )


@pytest.mark.parametrize(
    "arguments",
    [
        ["plan"],
        ["apply", "--yes", "--maintenance-confirmed"],
        ["verify", "--manage-service"],
        ["status", "--bundle", "artifacts"],
        ["status", "--evidence-dir", "unused"],
        ["verify", "--lock-coordination", "single-host"],
        ["status", "--shared-database"],
        ["verify", "--backup", "auto"],
    ],
)
def test_retired_upgrade_interface_is_rejected_before_loading_configuration(tmp_path, arguments):
    cli = create_cli([app])
    result = CliRunner().invoke(cli, ["server", "db-migrate", *arguments, "--env-file", str(tmp_path / "absent")])
    assert result.exit_code == 2, result.output
    assert "No such" in result.output
    if arguments[0] in {"plan", "apply"}:
        stderr = unstyle(result.stderr)
        assert "powercontext service start" in stderr
        assert "powercontext server run --env-file PATH" in stderr
        assert "db-migrate status" in stderr
        assert not result.stdout
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("command", ["run", "db-migrate status", "db-migrate verify", "prepare-vectors"])
def test_server_commands_reject_conflicting_database_targets(tmp_path, monkeypatch, command):
    database, _ = _configure(tmp_path, monkeypatch)
    other = tmp_path / "private.db"
    if command in {"run", "db-migrate status"}:
        monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", f"sqlite+aiosqlite:///{other}")
    else:
        monkeypatch.setenv("powercontext_server_database", json.dumps({"url": f"sqlite+aiosqlite:///{other}"}))
    monkeypatch.setattr("powercontext.server.cli._run_configured_server", lambda _: pytest.fail("started wrong Server"))
    result = CliRunner().invoke(
        create_cli([app]), ["server", *command.split(), "--env-file", str(tmp_path / "deployment.env")]
    )
    assert result.exit_code == (2 if command == "run" else 1), result.output
    assert "database target" in result.output
    assert "private.db" not in result.output
    assert not database.exists() and not other.exists()


def test_server_commands_compare_effective_database_paths(tmp_path, monkeypatch):
    database, _ = _configure(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "process"))
    env = tmp_path / ".env"
    home = f"POWERCONTEXT_HOME={tmp_path / 'file'}\n"
    env.write_text(home)
    cli = create_cli([app])
    args = ["server", "db-migrate", "status"]
    blocked = CliRunner().invoke(cli, args)
    assert json.loads(blocked.stdout)["error"] == "configuration_invalid"
    # Different home directories and diagnostic settings can still select the same explicit database.
    env.write_text(home + (tmp_path / "deployment.env").read_text())
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_ECHO", "true")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", "sqlite+aiosqlite:///./database/server.db")
    result = CliRunner().invoke(cli, args)
    assert json.loads(result.stdout)["state"] == "uninitialized"
    assert not database.exists()


def test_oceanbase_target_ignores_connect_timeout_but_keeps_routing_options(tmp_path, monkeypatch):
    _configure_oceanbase_inspection(tmp_path, monkeypatch)
    env = tmp_path / "deployment.env"
    url = "mysql+aoceanbase://operator:secret@database.invalid:2881/pc_probe?charset=utf8mb4"
    env.write_text(
        f"POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase\nPOWERCONTEXT_SERVER_DATABASE_URL={url}&connect_timeout=3\n"
    )
    cli = create_cli([app])
    run = Mock()
    monkeypatch.setattr("powercontext.server.cli._run_configured_server", run)
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", f"{url}&connect_timeout=5")
    result = CliRunner().invoke(cli, ["server", "run", "--env-file", str(env)])
    assert result.exit_code == 0, result.output
    assert "connect_timeout=5" in run.call_args.args[0].database.url.get_secret_value()

    args = ["server", "db-migrate", "status", "--env-file", str(env)]
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", f"{url}&connect_timeout=03")
    assert json.loads(CliRunner().invoke(cli, args).stdout)["state"] == "uninitialized"
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", f"{url}&connect_timeout=5&host=other.invalid")
    blocked = CliRunner().invoke(cli, args)
    assert json.loads(blocked.stdout)["error"] == "configuration_invalid"
    assert "secret" not in blocked.output and "other.invalid" not in blocked.output


@pytest.mark.parametrize("backend", ["sqlite", "seekdb", "oceanbase"])
def test_read_only_server_inspection_of_empty_database(tmp_path, monkeypatch, backend):
    database, _ = _configure(tmp_path, monkeypatch)
    env = tmp_path / "deployment.env"
    if backend == "oceanbase":
        _configure_oceanbase_inspection(tmp_path, monkeypatch)
    elif backend == "seekdb":
        env.write_text(
            f"POWERCONTEXT_SERVER_DATABASE_KIND=seekdb\nPOWERCONTEXT_SERVER_DATABASE_PATH={tmp_path / 'seekdb'}\n"
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_PATH", "./seekdb")
    cli = create_cli([app])
    for action in ("status", "verify"):
        result = CliRunner().invoke(cli, ["server", "db-migrate", action, "--env-file", str(env)])
        assert result.exit_code == (0 if action == "status" else 1), result.output
        payload = json.loads(result.stdout)
        if action == "status":
            assert payload["state"] == "uninitialized"
            assert payload["execution"] == "unknown"
            assert not {"server_ready", "plan_id", "backup_policy", "coordination"} & payload.keys()
        else:
            assert payload["error"] in {"uninitialized", "migration_required"}
            assert "service start" in payload["message"]
        assert not database.exists()
        assert set(tmp_path.iterdir()) == {env}


@pytest.mark.parametrize("action", ["status", "verify"])
def test_sqlite_diagnostics_preserve_orphaned_wal(tmp_path, monkeypatch, action):
    database, _ = _configure(tmp_path, monkeypatch)
    database.parent.mkdir()
    database.touch()
    wal = database.with_name(database.name + "-wal")
    wal.write_bytes(b"preserve")
    result = CliRunner().invoke(
        create_cli([app]), ["server", "db-migrate", action, "--env-file", str(tmp_path / "deployment.env")]
    )
    assert database.read_bytes() == b""
    assert wal.read_bytes() == b"preserve"
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"] == "recovery_required"


@pytest.mark.parametrize("action", ["status", "verify"])
def test_seekdb_diagnostics_leave_a_running_engine_alone(tmp_path, monkeypatch, action):
    _configure(tmp_path, monkeypatch)
    path = tmp_path / "seekdb"
    path.mkdir()
    (path / "data").touch()
    env = tmp_path / "deployment.env"
    env.write_text(f"POWERCONTEXT_SERVER_DATABASE_KIND=seekdb\nPOWERCONTEXT_SERVER_DATABASE_PATH={path}\n")
    cli = create_cli([app])
    args = ["server", "db-migrate", action, "--env-file", str(env)]
    lock = path.with_name("seekdb.pc-migration.lock")
    lock.write_text("preserve")
    monkeypatch.setattr(connections.seekdb_profile, "has_native_storage", lambda _path: True)
    load = Mock(side_effect=connections.seekdb_profile.SeekDBUnavailableError)
    monkeypatch.setattr(connections.seekdb_profile, "_load_binding", load)

    with connections.read_migration_lock(path):
        result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["state"] == "blocked" and payload["error"] == "migration_locked"
    assert "service status" in payload["message"]
    assert lock.read_text() == "preserve"
    load.assert_not_called()

    # A stale lock file must not prevent inspection after shutdown.
    result = CliRunner().invoke(cli, args)
    assert json.loads(result.stdout)["error"] == "backend_unavailable"
    load.assert_called_once()


@pytest.mark.parametrize("revisions", [("v1_6_0", "v1_6_3"), ("unknown_release",)])
def test_status_rejects_multiple_or_unknown_heads_without_modifying_them(tmp_path, monkeypatch, revisions):
    target, _ = _configure(tmp_path, monkeypatch)
    target.parent.mkdir()
    with closing(sqlite3.connect(target)) as connection, connection:
        connection.execute("CREATE TABLE pc_schema_revision (version_num VARCHAR(32) PRIMARY KEY)")
        connection.executemany("INSERT INTO pc_schema_revision VALUES (?)", [(revision,) for revision in revisions])
    before = target.read_bytes()
    result = CliRunner().invoke(
        create_cli([app]), ["server", "db-migrate", "status", "--env-file", str(tmp_path / "deployment.env")]
    )
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"] == "incompatible_schema"
    assert before == target.read_bytes()


def _configure_oceanbase_inspection(tmp_path: Path, monkeypatch) -> tuple[typer.Typer, list[str], Path]:
    _database, command = _configure(tmp_path, monkeypatch)
    (tmp_path / "deployment.env").write_text(
        "POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase\n"
        "POWERCONTEXT_SERVER_DATABASE_URL=mysql+aoceanbase://operator:secret@database.invalid:2881/pc_probe"
        "?charset=utf8mb4\n",
        encoding="utf-8",
    )
    identity = BackendIdentity("oceanbase", "simulated-oceanbase-database-identity", "pc_probe")

    def inspect_empty_database(_connections, operation, *, writable=False):
        assert not writable, "This CLI fixture must never connect to or mutate a real database"
        return operation(None, identity, lambda: None)

    monkeypatch.setattr(MaintenanceConnections, "run", inspect_empty_database)
    evidence = tmp_path / "persistent-evidence"
    options = ["--evidence-dir", str(evidence), "--lock-coordination", "single-host"]
    return command, options, evidence / identity.database_id / "active-run.json"


def _record_pending_run(path: Path, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({
            "version": 1,
            "database_id": path.parent.name,
            "hostname": socket.gethostname().casefold(),
            "token": token,
            "previous_run": None,
        }),
        encoding="utf-8",
    )


def test_topic_domain_helpers_plan_apply_and_verify(tmp_path, monkeypatch):
    database, command = _configure(tmp_path, monkeypatch)
    database.parent.mkdir(parents=True)
    with sqlite3.connect(database) as connection:
        connection.execute(recovery_statements("budget_v0", "sqlite")[0])
        connection.execute(
            "INSERT INTO pc_topic_memory_work_budgets VALUES ('scope','topic-memory-source-window',0,2,'old',3,9,1000,'')"
        )
    bundle = "topic-memory-recovery"
    planned = _invoke(command, "plan", tmp_path, bundle=bundle)
    assert planned.exit_code == 0, planned.output
    plan = json.loads(planned.output)
    assert plan["state"] == "migration_required" and plan["server_ready"] is False
    applied = _invoke(
        command,
        "apply",
        tmp_path,
        "--backup",
        "auto",
        "--plan-id",
        plan["plan_id"],
        "--yes",
        "--maintenance-confirmed",
        bundle=bundle,
    )
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.output)["backup_state"] == "completed"
    verified = _invoke(command, "verify", tmp_path, bundle=bundle)
    assert verified.exit_code == 0, verified.output
    assert json.loads(verified.output)["state"] == "ready"
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT attempts,requests,tokens,attempt_source_through FROM pc_topic_memory_work_budgets"
        ).fetchone() == (3, 9, 1000, None)


def test_read_only_commands_never_create_missing_target(tmp_path, monkeypatch):
    database, command = _configure(tmp_path, monkeypatch)
    for action in ("plan", "verify"):
        result = _invoke(command, action, tmp_path)
        payload = json.loads(result.output)
        if action == "verify":
            assert result.exit_code == 1
            assert payload["error"] in {"migration_required", "uninitialized"}
        else:
            assert result.exit_code == 0, result.output
            assert payload["state"] == "uninitialized"
        assert not database.parent.exists()


@pytest.mark.parametrize(
    "declaration",
    [
        """POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES='["memory"]'""",
        "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_SUPERVISOR_MODE=dedicated",
    ],
)
def test_processing_ownership_changes_invalidate_an_accepted_migration_plan(tmp_path, monkeypatch, declaration):
    database, command = _configure(tmp_path, monkeypatch)
    original = _invoke(command, "plan", tmp_path)
    assert original.exit_code == 0, original.output
    reviewed = json.loads(original.output)
    environment = tmp_path / "deployment.env"
    environment.write_text(environment.read_text(encoding="utf-8") + declaration + "\n", encoding="utf-8")
    changed = _invoke(command, "plan", tmp_path)
    assert changed.exit_code == 0, changed.output
    current = json.loads(changed.output)
    assert current["configuration_digest"] != reviewed["configuration_digest"]
    assert current["plan_id"] != reviewed["plan_id"]
    rejected = _invoke(
        command,
        "apply",
        tmp_path,
        "--backup",
        "auto",
        "--plan-id",
        reviewed["plan_id"],
        "--yes",
        "--maintenance-confirmed",
    )
    assert rejected.exit_code == 1, rejected.output
    assert json.loads(rejected.output)["error"] == "plan_changed"
    assert not database.parent.exists()


def test_sqlite_url_authority_is_rejected_without_creating_a_local_target(tmp_path, monkeypatch):
    _database, command = _configure(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    filename = f"pc-migration-{uuid4().hex}.db"
    private_host = "private-database-host.example"
    (tmp_path / "deployment.env").write_text(
        "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\n"
        f"POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite://{private_host}/{filename}\n",
        encoding="utf-8",
    )
    for action in ("plan", "apply"):
        options = (
            ["--yes", "--backup", "auto", "--plan-id", "unaccepted-plan", "--maintenance-confirmed"]
            if action == "apply"
            else []
        )
        result = _invoke(command, action, tmp_path, *options)
        assert result.exit_code == 1, result.output
        assert json.loads(result.output)["error"] == "unsupported_target"
        assert private_host not in result.output
        assert filename not in result.output
        assert not list(tmp_path.glob(f"{filename}*"))


@pytest.mark.parametrize(
    ("directory", "url_directory"),
    [
        pytest.param("~", "~", id="literal-tilde"),
        pytest.param("relative", "relative", id="relative-path"),
        pytest.param(
            "relative",
            "linked/../relative",
            id="lexical-parent-through-symlink",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="creating symlinks may require elevated Windows privileges"
            ),
        ),
    ],
)
def test_migration_commands_use_the_configured_sqlite_url_target(tmp_path, monkeypatch, directory, url_directory):
    original_database, command = _configure(tmp_path, monkeypatch, existing=True)
    monkeypatch.chdir(tmp_path)
    filename = f"pc-migration-{uuid4().hex}.db"
    home_database = Path.home() / filename
    assert not home_database.exists()
    database = tmp_path / directory / filename
    database.parent.mkdir()
    original_database.rename(database)
    if url_directory != directory:
        link_target = tmp_path / "other" / "link-target"
        link_target.mkdir(parents=True)
        (tmp_path / "linked").symlink_to(link_target, target_is_directory=True)
    url = f"sqlite+aiosqlite:///{url_directory}/{filename}"
    (tmp_path / "deployment.env").write_text(
        f"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nPOWERCONTEXT_SERVER_DATABASE_URL={url}\n",
        encoding="utf-8",
    )

    planned = _invoke(command, "plan", tmp_path)
    assert planned.exit_code == 0, planned.output
    plan = json.loads(planned.output)
    assert plan["state"] == "migration_required"
    assert plan["source_revision"] == "p0001"
    applied = _invoke(
        command,
        "apply",
        tmp_path,
        "--yes",
        "--backup",
        "auto",
        "--plan-id",
        plan["plan_id"],
        "--maintenance-confirmed",
    )
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.output)["backup_state"] == "completed"

    async def inspect_configured_database() -> tuple[Path, str]:
        engine = create_async_engine(url)
        try:
            async with engine.connect() as connection:
                target = (await connection.exec_driver_sql("PRAGMA database_list")).all()[0][2]
                revision = (await connection.exec_driver_sql("SELECT version_num FROM pc_schema_revision")).scalar_one()
                return Path(target), revision
        finally:
            await engine.dispose()

    target, revision = asyncio.run(inspect_configured_database())
    assert target == database
    assert revision == production_bundle().head
    # Status opens a separate read-only connection. It must resolve ".."
    # lexically, just like the runtime, before following any symlinks.
    inspected = MaintenanceConnections(SQLiteConfig(url=url)).run(
        lambda connection, *_: connection.exec_driver_sql("PRAGMA database_list").one()[2] if connection else None
    )
    assert inspected and Path(inspected) == target
    verified = _invoke(command, "verify", tmp_path)
    assert verified.exit_code == 0, verified.output
    assert json.loads(verified.output)["state"] == "ready"
    assert not home_database.exists()


def test_apply_requires_exact_plan_and_explicit_noninteractive_consent(tmp_path, monkeypatch):
    database, command = _configure(tmp_path, monkeypatch)
    plan = json.loads(_invoke(command, "plan", tmp_path).output)
    denied = _invoke(command, "apply", tmp_path, "--yes", "--backup", "auto")
    assert denied.exit_code == 1
    assert json.loads(denied.output)["error"] == "confirmation_required"
    changed = _invoke(
        command,
        "apply",
        tmp_path,
        "--yes",
        "--backup",
        "auto",
        "--plan-id",
        "wrong",
        "--maintenance-confirmed",
    )
    assert changed.exit_code == 1
    assert json.loads(changed.output)["error"] == "plan_changed"
    assert not database.exists()
    applied = _invoke(
        command,
        "apply",
        tmp_path,
        "--yes",
        "--backup",
        "auto",
        "--plan-id",
        plan["plan_id"],
        "--maintenance-confirmed",
    )
    assert applied.exit_code == 0, applied.output
    payload = json.loads(applied.output)
    assert payload["state"] == "ready"
    assert payload["changed"] is True
    assert payload["backup_state"] == "not_required"
    with sqlite3.connect(database) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "pc_artifacts" in tables
    assert "pc_schema_revision" in tables
    assert "pc_migration_runs" not in tables
    assert "pc_migration_steps" not in tables
    assert _invoke(command, "verify", tmp_path).exit_code == 0
    no_op = _invoke(command, "apply", tmp_path, "--manage-service")
    assert no_op.exit_code == 0, no_op.output
    assert json.loads(no_op.output)["changed"] is False
    assert not list(database.parent.glob("*backup*"))


def test_interactive_manual_backup_combines_declarations_in_one_confirmation(tmp_path, monkeypatch):
    database, command = _configure(tmp_path, monkeypatch, existing=True)
    monkeypatch.setattr(database_migration, "_interactive", lambda: True)
    result = _invoke(command, "apply", tmp_path, "--backup", "manual", prompt_input="y\n")
    assert result.exit_code == 0, result.output
    assert result.output.count("Accept this plan and the declarations above?") == 1
    assert "PC will not verify that backup" in result.output
    assert '"backup_state": "user_confirmed"' in result.output
    assert database.exists()


def test_existing_database_manual_backup_is_only_an_explicit_declaration(tmp_path, monkeypatch):
    database, command = _configure(tmp_path, monkeypatch, existing=True)
    original = database.read_bytes()
    planned = _invoke(command, "plan", tmp_path, "--backup", "manual")
    assert planned.exit_code == 0, planned.output
    plan = json.loads(planned.output)
    missing = _invoke(
        command,
        "apply",
        tmp_path,
        "--yes",
        "--backup",
        "manual",
        "--plan-id",
        plan["plan_id"],
        "--maintenance-confirmed",
    )
    assert missing.exit_code == 1
    assert json.loads(missing.output)["error"] == "confirmation_required"
    assert database.read_bytes() == original
    result = _invoke(
        command,
        "apply",
        tmp_path,
        "--yes",
        "--backup",
        "manual",
        "--plan-id",
        plan["plan_id"],
        "--maintenance-confirmed",
        "--backup-confirmed",
        "--backup-ref",
        "operator-reference",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["backup_state"] == "user_confirmed"
    assert payload["backup_ref"] == "operator-reference"


def test_invalid_sqlite_file_reports_payload_free_json(tmp_path, monkeypatch):
    database, command = _configure(tmp_path, monkeypatch)
    database.parent.mkdir()
    private_value = "private-database-content-do-not-print"
    database.write_text(private_value, encoding="utf-8")
    result = _invoke(command, "plan", tmp_path)
    assert result.exit_code == 1
    assert json.loads(result.output)["error"] == "invalid_database"
    assert private_value not in result.output
    assert "Traceback" not in result.output


def test_incomplete_external_evidence_is_a_structured_recovery_error(tmp_path, monkeypatch):
    database, command = _configure(tmp_path, monkeypatch, existing=True)
    inspected = json.loads(_invoke(command, "plan", tmp_path).output)
    evidence = database.with_name(database.name + ".pc-migration-state") / "maintenance.json"
    evidence.parent.mkdir()
    evidence.write_text(
        json.dumps({"database_id": inspected["database_id"], "state": "active", "backup_policy": "auto"}),
        encoding="utf-8",
    )
    before = database.read_bytes()
    result = _invoke(command, "plan", tmp_path)
    assert result.exit_code == 1
    assert json.loads(result.output)["error"] == "recovery_required"
    assert "Traceback" not in result.output
    assert database.read_bytes() == before


def test_invalid_configuration_does_not_print_credentials(tmp_path, monkeypatch):
    _database, command = _configure(tmp_path, monkeypatch)
    private_value = "private-token-do-not-print"
    (tmp_path / "deployment.env").write_text(
        f"POWERCONTEXT_SERVER_DATABASE_KIND=unknown\nPOWERCONTEXT_SERVER_AUTH_TOKEN={private_value}\n",
        encoding="utf-8",
    )
    result = _invoke(command, "plan", tmp_path)
    assert result.exit_code == 1
    assert json.loads(result.output)["error"] == "configuration_invalid"
    assert private_value not in result.output
    assert "Traceback" not in result.output


def test_complete_server_database_is_not_silently_adopted_by_acceptance_bundle(tmp_path, monkeypatch):
    database, command = _configure(tmp_path, monkeypatch, complete=True)
    before = database.read_bytes()
    result = _invoke(command, "plan", tmp_path)
    assert result.exit_code == 1
    assert json.loads(result.output)["error"] == "unknown_baseline"
    assert database.read_bytes() == before


def test_partial_bundle_rejects_business_service_management_before_writing(tmp_path, monkeypatch):
    database, command = _configure(tmp_path, monkeypatch)
    result = _invoke(command, "apply", tmp_path, "--manage-service")
    assert result.exit_code == 1
    assert json.loads(result.output)["error"] == "service_unsupported"
    assert not database.exists()


def test_missing_seekdb_is_inspected_without_initializing_the_engine(tmp_path, monkeypatch):
    _database, command = _configure(tmp_path, monkeypatch)
    directory = tmp_path / "seekdb"
    (tmp_path / "deployment.env").write_text(
        f"POWERCONTEXT_SERVER_DATABASE_KIND=seekdb\nPOWERCONTEXT_SERVER_DATABASE_PATH={directory}\n",
        encoding="utf-8",
    )
    result = _invoke(command, "plan", tmp_path)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["state"] == "uninitialized"
    assert json.loads(result.output)["server_ready"] is False
    assert not directory.exists()
    assert not directory.with_name(directory.name + ".pc-migration.lock").exists()


@pytest.mark.parametrize("action", ["plan", "apply", "verify"])
@pytest.mark.parametrize("missing", ["evidence", "coordination"])
def test_oceanbase_requires_evidence_and_explicit_coordination_before_connecting(
    tmp_path, monkeypatch, action, missing
):
    _database, command = _configure(tmp_path, monkeypatch)
    private_value = "private-password-do-not-print"
    private_host = "private-database-host.invalid"
    (tmp_path / "deployment.env").write_text(
        "POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase\n"
        f"POWERCONTEXT_SERVER_DATABASE_URL=mysql+aoceanbase://operator:{private_value}@{private_host}:2881/pc_probe"
        "?charset=utf8mb4\n",
        encoding="utf-8",
    )

    def refuse_connection(*_args, **_kwargs):
        pytest.fail("Missing migration coordination must be rejected before contacting a database")

    monkeypatch.setattr(MaintenanceConnections, "run", refuse_connection)
    evidence = tmp_path / "persistent-evidence"
    options = ["--evidence-dir", str(evidence)] if missing == "coordination" else []
    result = _invoke(command, action, tmp_path, *options)
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["error"] == f"{missing}_required"
    assert ("--lock-coordination single-host" if missing == "coordination" else "--evidence-dir") in result.output
    assert private_value not in result.output
    assert private_host not in result.output
    assert "Traceback" not in result.output
    assert not evidence.exists()


@pytest.mark.parametrize("kind", ["seekdb", "oceanbase"])
def test_remote_cli_uses_the_configured_maintenance_identity_and_coordination_scope(
    tmp_path, monkeypatch, kind: Literal["seekdb", "oceanbase"]
):
    _database, command = _configure(tmp_path, monkeypatch)
    database_name = "powercontext" if kind == "seekdb" else "pc_probe"
    environment = f"POWERCONTEXT_SERVER_DATABASE_KIND={kind}\n"
    if kind == "seekdb":
        environment += f"POWERCONTEXT_SERVER_DATABASE_PATH={(tmp_path / 'seekdb').as_posix()}\n"
    else:
        environment += (
            "POWERCONTEXT_SERVER_DATABASE_URL=mysql+aoceanbase://operator:secret@database.invalid:2881/pc_probe"
            "?charset=utf8mb4\n"
        )
    (tmp_path / "deployment.env").write_text(environment, encoding="utf-8")
    identity = BackendIdentity(kind, f"simulated-{kind}-database-identity", database_name)

    def inspect_empty_database(_connections, operation, *, writable=False, **_options):
        assert not writable
        return operation(None, identity, lambda: None)

    monkeypatch.setattr(MaintenanceConnections, "run", inspect_empty_database)
    evidence = tmp_path / "persistent-evidence"
    for policy in ("auto", "manual"):
        options = ["--evidence-dir", str(evidence)]
        if kind == "oceanbase":
            options.extend(["--lock-coordination", "single-host"])
        options.extend(["--backup", policy])
        result = _invoke(command, "plan", tmp_path, *options)
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["database_id"] == identity.database_id
        assert payload["state"] == "uninitialized"
        assert payload["readiness_scope"] == "registered_bundle"
        assert payload["server_ready"] is False
        if kind == "oceanbase":
            assert payload["coordination"] == {
                "mode": "single-host",
                "host": socket.gethostname(),
                "directory": str(evidence.resolve() / identity.database_id),
            }
        else:
            assert payload["coordination"] == {
                "mode": "engine-directory",
                "directory": str((tmp_path / "seekdb").resolve()),
            }
    if kind == "oceanbase":
        original_plan = payload["plan_id"]
        relocated = _invoke(
            command,
            "plan",
            tmp_path,
            "--evidence-dir",
            str(tmp_path / "other-evidence"),
            "--lock-coordination",
            "single-host",
            "--backup",
            "manual",
        )
        assert relocated.exit_code == 0, relocated.output
        assert json.loads(relocated.output)["plan_id"] != original_plan
        with monkeypatch.context() as patch:
            patch.setattr(socket, "gethostname", lambda: "replacement-maintenance-host")
            replanned = _invoke(command, "plan", tmp_path, *options)
            assert replanned.exit_code == 0, replanned.output
            assert json.loads(replanned.output)["plan_id"] != original_plan
            refused = _invoke(
                command,
                "apply",
                tmp_path,
                *options,
                "--yes",
                "--plan-id",
                original_plan,
                "--backup-confirmed",
                "--maintenance-confirmed",
            )
            assert refused.exit_code == 1, refused.output
            assert json.loads(refused.output)["error"] == "plan_changed"
    assert not evidence.exists()
    assert not (tmp_path / "other-evidence").exists()


@pytest.mark.parametrize("kind", ["sqlite", "seekdb"])
def test_previous_run_acknowledgement_is_rejected_for_other_backends_before_writing(tmp_path, monkeypatch, kind):
    database, command = _configure(tmp_path, monkeypatch)
    if kind == "seekdb":
        (tmp_path / "deployment.env").write_text(
            f"POWERCONTEXT_SERVER_DATABASE_KIND=seekdb\nPOWERCONTEXT_SERVER_DATABASE_PATH={tmp_path / 'seekdb'}\n",
            encoding="utf-8",
        )

    def refuse_connection(*_args, **_kwargs):
        pytest.fail("Unsupported acknowledgement must be rejected before opening a backend")

    monkeypatch.setattr(MaintenanceConnections, "run", refuse_connection)
    result = _invoke(command, "apply", tmp_path, "--acknowledge-previous-run", uuid4().hex)
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["error"] == "unsupported_option"
    assert not database.parent.exists()
    assert not (tmp_path / "seekdb").exists()


@pytest.mark.parametrize("acknowledgement", [None, "incorrect-run-token"])
def test_oceanbase_pending_run_requires_exact_acknowledgement_before_prompting(tmp_path, monkeypatch, acknowledgement):
    command, options, receipt = _configure_oceanbase_inspection(tmp_path, monkeypatch)
    _record_pending_run(receipt, uuid4().hex)
    original = receipt.read_bytes()
    monkeypatch.setattr(database_migration, "_interactive", lambda: True)
    if acknowledgement is not None:
        options.extend(["--acknowledge-previous-run", acknowledgement])
    result = _invoke(command, "apply", tmp_path, *options, "--backup", "manual", prompt_input="y\n")
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["error"] == "recovery_required"
    assert "Accept this plan" not in result.output
    assert receipt.read_bytes() == original


def test_oceanbase_rejects_a_stale_previous_run_acknowledgement(tmp_path, monkeypatch):
    command, options, receipt = _configure_oceanbase_inspection(tmp_path, monkeypatch)
    result = _invoke(command, "apply", tmp_path, *options, "--acknowledge-previous-run", uuid4().hex)
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["error"] == "stale_ack"
    assert not receipt.parent.exists()


def test_oceanbase_plan_binds_pending_run_and_forwards_explicit_acknowledgement_in_one_confirmation(
    tmp_path, monkeypatch
):
    command, options, receipt = _configure_oceanbase_inspection(tmp_path, monkeypatch)
    before = _invoke(command, "plan", tmp_path, *options, "--backup", "manual")
    assert before.exit_code == 0, before.output
    original_plan = json.loads(before.output)
    token = uuid4().hex
    _record_pending_run(receipt, token)
    recorded = receipt.read_bytes()
    planned = _invoke(command, "plan", tmp_path, *options, "--backup", "manual")
    assert planned.exit_code == 0, planned.output
    plan = json.loads(planned.output)
    assert plan["state"] == "recovery_required"
    assert plan["coordination"]["pending_run_id"] == token
    assert plan["plan_id"] != original_plan["plan_id"]
    verified = _invoke(command, "verify", tmp_path, *options)
    assert verified.exit_code == 1, verified.output
    assert json.loads(verified.output)["error"] == "recovery_required"
    assert receipt.read_bytes() == recorded

    def accepted_migration(runner, **accepted):
        assert runner.connections.acknowledge_previous_run == token
        assert accepted["plan_id"] == plan["plan_id"]
        return MigrationResult(revision=production_bundle().head, changed=True)

    monkeypatch.setattr(MySQLMigrationRunner, "apply", accepted_migration)
    monkeypatch.setattr(database_migration, "_interactive", lambda: True)
    result = _invoke(
        command,
        "apply",
        tmp_path,
        *options,
        "--backup",
        "manual",
        "--acknowledge-previous-run",
        token,
        prompt_input="y\n",
    )
    assert result.exit_code == 0, result.output
    assert result.output.count("Accept this plan and the declarations above?") == 1
    assert "DBA confirmed all previous remote execution and background DDL ended" in result.output
    assert "PC does not verify that declaration" in result.output
    assert '"server_ready": false' in result.output


def test_sqlite_commands_use_the_explicit_external_evidence_directory(tmp_path, monkeypatch):
    database, command = _configure(tmp_path, monkeypatch, existing=True)
    evidence = tmp_path / "persistent-evidence"
    options = ["--evidence-dir", str(evidence)]
    before = database.read_bytes()
    inspected = _invoke(command, "plan", tmp_path, *options)
    assert inspected.exit_code == 0, inspected.output
    assert json.loads(inspected.output)["state"] == "migration_required"
    planned = _invoke(command, "plan", tmp_path, *options, "--backup", "manual")
    assert planned.exit_code == 0, planned.output
    plan = json.loads(planned.output)
    assert not evidence.exists()
    assert database.read_bytes() == before

    applied = _invoke(
        command,
        "apply",
        tmp_path,
        *options,
        "--yes",
        "--backup",
        "manual",
        "--plan-id",
        plan["plan_id"],
        "--maintenance-confirmed",
        "--backup-confirmed",
    )
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.output)["backup_state"] == "user_confirmed"
    assert (evidence / "maintenance.json").is_file()
    assert not database.with_name(database.name + ".pc-migration-state").exists()
    verified = _invoke(command, "verify", tmp_path, *options)
    assert verified.exit_code == 0, verified.output
    assert json.loads(verified.output)["revision"] == production_bundle().head

    # All read paths must use the selected journal, rather than silently
    # verifying against an empty default directory after the migration.
    (evidence / "maintenance.json").write_text('{"state":"active"}', encoding="utf-8")
    migrated = database.read_bytes()
    for action in ("plan", "verify"):
        result = _invoke(command, action, tmp_path, *options)
        assert result.exit_code == 1, result.output
        assert json.loads(result.output)["error"] == "recovery_required"
        assert "Traceback" not in result.output
        assert database.read_bytes() == migrated


def test_no_backup_requires_separate_risk_consent_and_policy_is_plan_bound(tmp_path, monkeypatch):
    database, command = _configure(tmp_path, monkeypatch, existing=True)
    before = database.read_bytes()
    auto = json.loads(_invoke(command, "plan", tmp_path, "--backup", "auto").output)
    skip = json.loads(_invoke(command, "plan", tmp_path, "--backup", "skip").output)
    assert auto["plan_id"] != skip["plan_id"]
    missing = _invoke(
        command,
        "apply",
        tmp_path,
        "--yes",
        "--backup",
        "skip",
        "--plan-id",
        skip["plan_id"],
        "--maintenance-confirmed",
    )
    assert missing.exit_code == 1
    assert json.loads(missing.output)["error"] == "confirmation_required"
    assert database.read_bytes() == before
    result = _invoke(
        command,
        "apply",
        tmp_path,
        "--yes",
        "--backup",
        "skip",
        "--plan-id",
        skip["plan_id"],
        "--maintenance-confirmed",
        "--accept-no-backup",
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["backup_state"] == "skipped"


@pytest.mark.parametrize("action", ["plan", "verify"])
def test_legacy_seekdb_refusal_is_the_documented_blocked_json(tmp_path, monkeypatch, action):
    _database, command = _configure(tmp_path, monkeypatch)

    class _RefusingRunner:
        def plan(self, **_options):
            raise MigrationError("explicit_database_required", "Existing PowerContext tables were found in 'test'")

        def verify(self):
            raise MigrationError("explicit_database_required", "Existing PowerContext tables were found in 'test'")

    monkeypatch.setattr(database_migration, "deployment_runner", lambda *_args, **_options: _RefusingRunner())

    result = _invoke(command, action, tmp_path)

    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    assert payload["state"] == "blocked"
    assert payload["error"] == "explicit_database_required"
    assert "Traceback" not in result.output


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (sqlite3.SQLITE_CANTOPEN, "storage_connection_unavailable"),
        (sqlite3.SQLITE_READONLY, "database_access_denied"),
        (sqlite3.SQLITE_READONLY_ROLLBACK, "invalid_database"),
        (sqlite3.SQLITE_READONLY_DBMOVED, "invalid_database"),
    ],
)
def test_sqlite_inspection_classifies_extended_driver_codes(tmp_path, monkeypatch, code, expected):
    _database, command = _configure(tmp_path, monkeypatch, existing=True)
    error = sqlite3.OperationalError("private driver details")
    error.sqlite_errorcode = code

    def fail_connect(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(sqlite3, "connect", fail_connect)
    result = _invoke(command, "verify", tmp_path)
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["error"] == expected
    assert "private driver details" not in result.output


def test_sqlite_inspection_identifies_a_locked_database(tmp_path, monkeypatch):
    database, command = _configure(tmp_path, monkeypatch, existing=True)
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        result = _invoke(command, "verify", tmp_path)
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["error"] == "storage_lock_contention"
    assert str(database) not in result.output


@pytest.mark.parametrize(
    ("phase", "code", "expected"),
    [
        ("connect", 2003, "storage_connection_unavailable"),
        ("connect", 1040, "storage_connection_unavailable"),
        ("connect", 1203, "storage_connection_unavailable"),
        ("connect", 1045, "database_access_denied"),
        ("connect", 1130, "database_access_denied"),
        ("identity", 2013, "storage_connection_unavailable"),
        ("identity", 1142, "target_identity_unavailable"),
    ],
)
def test_oceanbase_inspection_reports_safe_connection_and_identity_errors(tmp_path, monkeypatch, phase, code, expected):
    _, command = _configure(tmp_path, monkeypatch)
    sentinel = "private-database-password"
    (tmp_path / "deployment.env").write_text(
        "POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase\n"
        f"POWERCONTEXT_SERVER_DATABASE_URL=mysql+aoceanbase://operator:{sentinel}@private-host:2881/pc_probe?charset=utf8mb4\n"
    )
    error = OperationalError("private SQL", None, MySQLError(code, sentinel))

    @asynccontextmanager
    async def connect():
        if phase == "connect":
            raise error
        sync = Mock()
        sync.exec_driver_sql.side_effect = error
        connection = AsyncMock()
        connection.run_sync.side_effect = lambda operation: operation(sync)
        yield connection

    monkeypatch.setattr(
        connections, "create_async_engine", lambda *_args, **_kwargs: Mock(connect=connect, dispose=AsyncMock())
    )
    result = _invoke(command, "verify", tmp_path, "--evidence-dir", str(tmp_path), "--lock-coordination", "single-host")
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["error"] == expected
    assert all(value not in result.output for value in (sentinel, "private-host", "private SQL", str(tmp_path)))
