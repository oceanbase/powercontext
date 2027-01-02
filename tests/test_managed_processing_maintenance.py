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

"""Offline configuration changes must share managed database maintenance."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event
from typer.testing import CliRunner

from powercontext.builtin.persistence.migrations.deployment import deployment_runner, server_bundle
from powercontext.builtin.persistence.migrations.locking import local_migration_lock
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from powercontext.cli.app import create_cli
from powercontext.server.cli import app
from powercontext.server.configuration import server_settings_context
from powercontext.server.factory import create_server_app
from powercontext.server.managed_configuration import open_configuration
from powercontext.server.settings import ServerSettings


@pytest.fixture
def managed(tmp_path):
    path = tmp_path / "managed.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    runner = deployment_runner(settings)
    plan = runner.plan()
    runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "INSERT INTO pc_artifact_processing_leases "
            "(supervisor_group,holder_id,supervisor_generation,lease_expires_at) VALUES ('global','old-worker',7,NULL)"
        )
    return path, settings


def switched(settings):
    return settings.model_copy(update={"runtime": RuntimeConfig(artifact_processing_supervisor_mode="dedicated")})


def test_first_generation_migration_survives_managed_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "local-test")
    env_file = tmp_path / "server.env"
    deployment = (
        f"POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{tmp_path}/server.db\n"
        "POWERCONTEXT_SERVER_AUTH_ENABLED=true\nPOWERCONTEXT_SERVER_AUTH_TOKEN=local-test\n"
        "POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS=8\n"
    )
    env_file.write_text(deployment)
    headers = {"Authorization": "Bearer local-test"}
    with (
        server_settings_context(env_file=env_file, managed=True) as settings,
        TestClient(create_server_app(settings=settings), headers=headers) as client,
    ):
        assert client.put("/v1/config", json={"items": [{"name": "memory_max_workers", "value": 4}]}).is_success
        initial = client.get("/v1/config?name=generation_model").json()["items"][0]
        assert initial["value"] is None

    cli = create_cli([app])
    command = ["server", "processing-migrate", "--env-file", str(env_file), "--migration-id", "add-generation"]
    proposal = (
        deployment
        + "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4.1-mini\n"
        + "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:9999/v1\n"
    )
    env_file.write_text(proposal)
    runner = CliRunner()
    # Until the switch commits, the stored null still wins over the proposed model and endpoint.
    verified = runner.invoke(cli, ["server", "db-migrate", "verify", "--env-file", str(env_file)])
    assert verified.exit_code == 0, verified.output
    plan = runner.invoke(cli, [*command, "--action", "plan"])
    assert plan.exit_code == 0, plan.output
    plan_id = json.loads(plan.output)["plan_id"]
    apply = [
        *command,
        "--action",
        "apply",
        "--plan-id",
        plan_id,
        "--backup",
        "auto",
        "--maintenance-confirmed",
        "--yes",
    ]
    # The two endpoints imply the same capabilities, but only one was reviewed.
    env_file.write_text(proposal.replace(":9999", ":9998"))
    rejected = runner.invoke(cli, apply)
    assert rejected.exit_code != 0 and "plan_changed" in rejected.output
    env_file.write_text(proposal)
    applied = runner.invoke(cli, apply)
    assert applied.exit_code == 0, applied.output
    assert not json.loads(runner.invoke(cli, apply).output)["changed"]
    env_file.write_text(deployment)
    assert runner.invoke(cli, [*command, "--action", "verify"]).exit_code == 0

    # The original deployment file supplies neither the new model nor its endpoint.
    for action in ("verify", "plan"):
        result = runner.invoke(cli, ["server", "db-migrate", action, "--env-file", str(env_file)])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["state"] == "ready"

    with (
        server_settings_context(env_file=env_file, managed=True) as settings,
        TestClient(create_server_app(settings=settings), headers=headers) as client,
    ):
        assert client.get("/health/ready").is_success
        items = {item["name"]: item for item in client.get("/v1/config").json()["items"]}
        assert items["generation_model"]["value"] == "openai:gpt-4.1-mini"
        assert items["generation_base_url"]["value"] == "http://127.0.0.1:9999/v1"
        assert items["generation_model"]["revision"] == initial["revision"] + 1
        assert items["generation_model"]["is_explicit"]
        assert "memory" in items["artifact_processing_families"]["value"]
        assert items["memory_max_workers"]["value"] == 4


async def _load_inference(settings):
    async with open_configuration(settings) as process:
        assert process is not None
        return process.settings.inference


def test_generation_and_processing_rollback_together_and_survive_mode_switch(managed):
    path, settings = managed
    assert asyncio.run(_load_inference(settings)).generation_model is None
    proposal = settings.model_copy(update={"inference": InferenceConfig(generation_model="openai:gpt-4.1-mini")})
    runner = deployment_runner(proposal, bundle="processing", migration_id="add-model")
    plan = runner.plan()
    with closing(sqlite3.connect(path)) as connection:
        before = tuple(connection.iterdump())

    def interrupt(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE pc_config_parameters "):
            raise InterruptedError

    event.listen(Engine, "after_cursor_execute", interrupt)
    try:
        with pytest.raises(InterruptedError):
            runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    finally:
        event.remove(Engine, "after_cursor_execute", interrupt)
    with closing(sqlite3.connect(path)) as connection:
        assert tuple(connection.iterdump()) == before

    recovery = runner.plan()
    assert recovery.state == "recovery_required"
    runner.apply(plan_id=recovery.plan_id, accepted=True, maintenance_confirmed=True)
    assert runner.verify().state == "ready"
    stale = InferenceConfig.model_validate({
        "generation_model": "openai:stale",
        "generation_base_url": "https://stale.example/v1",
    })
    switch = deployment_runner(switched(settings).model_copy(update={"inference": stale}), bundle="processing")
    switch.apply(plan_id=switch.plan().plan_id, accepted=True, maintenance_confirmed=True)
    assert switch.verify().state == "ready"
    with pytest.raises(MigrationError, match="incompatible_processing_configuration"):
        deployment_runner(settings).verify()
    inference = asyncio.run(_load_inference(switched(settings)))
    assert inference.generation_model == "openai:gpt-4.1-mini"
    assert inference.generation_base_url is None
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute(
            "SELECT value, is_explicit FROM pc_config_parameters WHERE name='generation_base_url'"
        ).fetchone() == ("null", False)
        assert connection.execute(
            "SELECT value, is_explicit FROM pc_config_parameters WHERE name='artifact_processing_supervisor_mode'"
        ).fetchone() == ('"dedicated"', None)


def test_model_only_switch_recovers_after_commit_before_receipt(managed, monkeypatch):
    from powercontext.builtin.persistence.migrations.mysql import _Journal

    _, settings = managed
    # The explicit empty set keeps Processing ownership unchanged when adding the model.
    settings = settings.model_copy(update={"runtime": RuntimeConfig(artifact_processing_families=())})
    assert asyncio.run(_load_inference(settings)).generation_model is None
    proposal = settings.model_copy(update={"inference": InferenceConfig(generation_model="openai:gpt-4.1-mini")})
    runner = deployment_runner(proposal, bundle="processing", migration_id="model-only")
    plan = runner.plan()
    write = _Journal.write

    def interrupt(journal, evidence):
        if evidence.state == "complete":
            raise InterruptedError
        write(journal, evidence)

    with monkeypatch.context() as patch:
        patch.setattr(_Journal, "write", interrupt)
        with pytest.raises(InterruptedError):
            runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    resumed = deployment_runner(proposal, bundle="processing", migration_id="model-only")
    recovery = resumed.plan()
    assert recovery.state == "recovery_required"
    resumed.apply(plan_id=recovery.plan_id, accepted=True, maintenance_confirmed=True)
    assert resumed.verify().state == "ready"
    assert asyncio.run(_load_inference(settings)).generation_model == "openai:gpt-4.1-mini"


def test_registered_mode_switch_backs_up_preserves_revision_and_fences_old_worker(managed):
    path, settings = managed
    runner = deployment_runner(switched(settings), bundle="processing")
    plan = runner.plan()
    assert plan.state == "migration_required"
    with closing(sqlite3.connect(path)) as connection:
        assert (
            json.loads(connection.execute("SELECT config_manifest FROM pc_artifact_processing_schema").fetchone()[0])[
                "mode"
            ]
            == "global"
        )

    result = runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)

    assert result.backup_state == "completed"
    assert result.backup_ref and Path(result.backup_ref).is_file()
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT version_num FROM pc_schema_revision").fetchall() == [(server_bundle().head,)]
        assert (
            json.loads(connection.execute("SELECT config_manifest FROM pc_artifact_processing_schema").fetchone()[0])[
                "mode"
            ]
            == "dedicated"
        )
        assert connection.execute("SELECT supervisor_generation FROM pc_artifact_processing_leases").fetchone()[0] > 7
        after = tuple(connection.iterdump())
    with closing(sqlite3.connect(result.backup_ref)) as connection:
        assert (
            json.loads(connection.execute("SELECT config_manifest FROM pc_artifact_processing_schema").fetchone()[0])[
                "mode"
            ]
            == "global"
        )
    assert deployment_runner(switched(settings)).verify().state == "ready"
    assert not runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True).changed
    with closing(sqlite3.connect(path)) as connection:
        assert tuple(connection.iterdump()) == after


@pytest.mark.parametrize(
    ("bundle", "missing", "recorded"),
    [
        ("processing", "pc_retained_dream_candidate_heads", True),
        ("atomic-projection", "pc_retained_dream_candidate_versions", False),
    ],
)
def test_partial_maintenance_rejects_missing_required_history(managed, bundle, missing, recorded):
    path, settings = managed
    full = deployment_runner(settings)
    journal = path.with_name(path.name + ".pc-migration-state") / "maintenance.json"
    evidence = json.loads(journal.read_text())
    assert missing in evidence["retained_objects"]
    if not recorded:
        # The source-to-head transition still requires retention when its final
        # inventory has not been recorded in the external journal.
        del evidence["retained_objects"]
        journal.write_text(json.dumps(evidence))
    partial = deployment_runner(switched(settings) if bundle == "processing" else settings, bundle=bundle)
    reviewed = partial.plan()
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(f"DROP TABLE {missing}")
    original = path.read_bytes()
    original_evidence = journal.read_bytes()
    with pytest.raises(MigrationError, match="recovery_required"):
        full.verify()

    for operation in (
        partial.plan,
        partial.verify,
        lambda: partial.apply(plan_id=reviewed.plan_id, accepted=True, maintenance_confirmed=True),
    ):
        with pytest.raises(MigrationError, match="recovery_required"):
            operation()
    assert path.read_bytes() == original
    assert journal.read_bytes() == original_evidence
    assert not list(journal.parent.glob("*/*/maintenance.json"))
    assert not list(path.parent.glob("*.pc-migration-backups/*"))


@pytest.mark.parametrize("bundle", ["processing", "atomic-projection"])
def test_partial_maintenance_accepts_current_storage_without_external_evidence(managed, bundle):
    path, settings = managed
    full = deployment_runner(settings)
    (path.with_name(path.name + ".pc-migration-state") / "maintenance.json").unlink()
    # A current-layout database without an upgrade journal has no recorded
    # historical retention obligation, matching the full runner's admission.
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TABLE pc_retained_dream_candidate_heads")
        connection.execute("DROP TABLE pc_retained_dream_candidate_versions")
    original = path.read_bytes()
    assert full.verify().state == "ready"
    assert deployment_runner(settings, bundle=bundle).verify().state == "ready"
    assert path.read_bytes() == original


def test_mode_switch_uses_the_whole_database_migration_lock(managed):
    path, settings = managed
    runner = deployment_runner(switched(settings), bundle="processing")
    plan = runner.plan()
    with local_migration_lock(path), pytest.raises(MigrationError, match="migration_locked"):
        runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    assert deployment_runner(settings).verify().state == "ready"


def test_reused_mode_switch_id_is_rejected_before_creating_new_recovery_evidence(managed):
    path, settings = managed
    first = deployment_runner(switched(settings), bundle="processing", migration_id="first-switch")
    plan = first.plan()
    first.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    journal = next(path.parent.glob("*.pc-migration-state/processing_configuration/*/maintenance.json"))
    completed = journal.read_bytes()
    reused = deployment_runner(settings, bundle="processing", migration_id="first-switch")
    with pytest.raises(MigrationError, match="migration_id_reused"):
        reused.plan()
    assert journal.read_bytes() == completed
    reverse = deployment_runner(settings, bundle="processing", migration_id="second-switch")
    plan = reverse.plan()
    reverse.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    assert deployment_runner(settings).verify().state == "ready"


def test_process_exit_during_mode_switch_rolls_back_and_reuses_original_backup(managed):
    path, settings = managed
    runner = deployment_runner(switched(settings), bundle="processing")
    plan = runner.plan()
    environment = {key: value for key, value in os.environ.items() if not key.startswith("POWERCONTEXT_SERVER_")}
    environment.update(
        POWERCONTEXT_SERVER_DATABASE_KIND="sqlite",
        POWERCONTEXT_SERVER_DATABASE_URL=f"sqlite+aiosqlite:///{path}",
        POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_SUPERVISOR_MODE="dedicated",
    )
    interrupted = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os
from sqlalchemy import event, Engine
from powercontext.cli.app import main
@event.listens_for(Engine, "after_cursor_execute")
def interrupt(connection, cursor, statement, parameters, context, executemany):
    if statement.startswith("UPDATE pc_artifact_processing_leases "):
        os._exit(73)
main()
""",
            "server",
            "db-migrate",
            "apply",
            "--bundle",
            "processing",
            "--plan-id",
            plan.plan_id,
            "--backup",
            "auto",
            "--yes",
            "--maintenance-confirmed",
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert interrupted.returncode == 73, interrupted.stdout + interrupted.stderr
    journal = next(path.parent.glob("*.pc-migration-state/processing_configuration/*/maintenance.json"))
    original = json.loads(journal.read_text())
    assert original["state"] == "active"
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT supervisor_generation FROM pc_artifact_processing_leases").fetchone() == (7,)
        assert (
            json.loads(connection.execute("SELECT config_manifest FROM pc_artifact_processing_schema").fetchone()[0])[
                "mode"
            ]
            == "global"
        )
    recovery = runner.plan()
    assert recovery.state == "recovery_required"
    result = runner.apply(plan_id=recovery.plan_id, accepted=True, maintenance_confirmed=True)
    finished = json.loads(journal.read_text())
    assert finished["state"] == "complete"
    assert finished["maintenance_window_id"] == original["maintenance_window_id"]
    assert result.backup_ref == original["backup"]["location"]
    assert deployment_runner(switched(settings)).verify().state == "ready"


def test_processing_alias_delegates_with_reviewed_plan_and_preserves_operator_migration_id(managed, monkeypatch):
    path, _settings = managed
    for key in tuple(os.environ):
        if key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "sqlite")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_SUPERVISOR_MODE", "dedicated")
    command = ["server", "processing-migrate", "--migration-id", "operator-switch"]
    cli = create_cli([app])
    result = CliRunner().invoke(cli, [*command, "--action", "plan"])
    assert result.exit_code == 0, result.output
    plan = json.loads(result.output)
    assert plan["domain_steps"] == ["processing_configuration"]
    denied = CliRunner().invoke(cli, [*command, "--action", "apply", "--maintenance-confirmed"])
    assert denied.exit_code != 0
    applied = CliRunner().invoke(
        cli,
        [
            *command,
            "--action",
            "apply",
            "--maintenance-confirmed",
            "--plan-id",
            plan["plan_id"],
            "--backup",
            "auto",
            "--yes",
        ],
    )
    assert applied.exit_code == 0, applied.output
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT migration_id FROM pc_artifact_processing_schema").fetchone() == (
            "operator-switch",
        )


def test_processing_alias_does_not_modify_an_unversioned_complete_historical_server(tmp_path, monkeypatch):
    path = tmp_path / "historical.db"
    bundle = server_bundle()
    engine = create_engine(f"sqlite:///{path}")
    with engine.connect() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        config = bundle.config(connection)
        config.attributes["configuration"] = {"processing_manifest": canonical_processing_manifest(BuiltinConfig())}
        command.upgrade(config, "s1300")
        connection.exec_driver_sql("DROP TABLE pc_schema_revision")
        connection.commit()
    engine.dispose()
    original = path.read_bytes()
    for key in tuple(os.environ):
        if key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "sqlite")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    result = CliRunner().invoke(
        create_cli([app]),
        [
            "server",
            "processing-migrate",
            "--action",
            "apply",
            "--maintenance-confirmed",
            "--migration-id",
            "wrong-owner",
        ],
    )
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["error"] == "migration_required"
    assert path.read_bytes() == original


def test_processing_alias_inspection_and_execution_use_the_same_discovered_environment(managed, monkeypatch):
    path, _settings = managed
    monkeypatch.chdir(path.parent)
    (path.parent / ".env").write_text(
        f'POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nPOWERCONTEXT_SERVER_DATABASE_URL="sqlite+aiosqlite:///{path.as_posix()}"\n'
        "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_SUPERVISOR_MODE=dedicated\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "sqlite")
    other = path.parent / "other.db"
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", f"sqlite+aiosqlite:///{other}")
    result = CliRunner().invoke(create_cli([app]), ["server", "processing-migrate", "--action", "plan"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["domain_steps"] == ["processing_configuration"]
    assert not other.exists()
