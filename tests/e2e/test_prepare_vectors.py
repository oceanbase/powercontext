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

"""First enablement on a current Server, including upgrades with legacy recovery evidence."""

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from powercontext.builtin.persistence.migrations import MigrationError
from powercontext.builtin.persistence.migrations import sqlite as migration
from powercontext.builtin.persistence.migrations.locking import local_migration_lock
from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage
from powercontext.cli.app import create_cli
from powercontext.server.cli import app
from powercontext.server.factory import create_server_app
from tests.builtin.runtime.test_vector_online_backfill import (
    PROFILE,
    BlockingEmbedding,
    seed_history,
    settings,
    wait_ready,
)


def _prepare(path, *, model=PROFILE.model, verify=False):
    env = path.with_suffix(".env")
    env.write_text(
        f"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nPOWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{path}\n"
        + (
            f"POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL={model}\n"
            f"POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID={PROFILE.profile_id}\n"
            f"POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION={PROFILE.dimension}\n"
            if model
            else ""
        )
    )
    command = ["db-migrate", "verify"] if verify else ["prepare-vectors"]
    return CliRunner().invoke(create_cli([app]), ["server", *command, "--env-file", str(env)], catch_exceptions=False)


def _tasks(path):
    with sqlite3.connect(path) as connection:
        return dict(connection.execute("SELECT family, status FROM pc_vector_backfill_state"))


def test_only_explicit_preparation_enables_vectors_and_preserves_history(tmp_path):
    path = tmp_path / "current.db"
    seed_history(path)
    journal = tmp_path / "current.db.pc-migration-state/maintenance.json"
    original = json.loads(journal.read_text())
    result = _prepare(path, verify=True)
    assert result.exit_code == 1
    blocked = json.loads(result.stdout)
    assert blocked["error"] == "embedding_profile_mismatch" and "server prepare-vectors" in blocked["message"]
    with pytest.raises(MigrationError, match="server prepare-vectors"):
        prepare_server_storage(settings(path), embedding_profile=PROFILE)
    with local_migration_lock(path):
        assert json.loads(_prepare(path).stdout)["error"] == "migration_locked"
    with sqlite3.connect(path) as connection:
        head = connection.execute("SELECT version_num FROM pc_schema_revision").fetchone()[0]
        assert not connection.execute("SELECT 1 FROM sqlite_schema WHERE name='pc_server_storage_profile'").fetchone()
    result = _prepare(path)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["revision"] == head
    assert _tasks(path) == {"atomic-memory": "running", "topic-memory": "completed"}
    evidence = json.loads(journal.read_text())
    assert evidence["embedding_enablement"]["source_release_checksums"] == original["release_checksums"]
    assert evidence["backup"] == original["backup"]
    assert _prepare(path).exit_code == 0
    assert json.loads(_prepare(path, model="different").stdout)["error"] == "embedding_profile_mismatch"
    model = BlockingEmbedding()
    model.release.set()
    with TestClient(create_server_app(settings=settings(path), embedding_model=model)) as client:
        wait_ready(client)
    assert _tasks(path)["atomic-memory"] == "completed"


@pytest.mark.parametrize("failure", ["before_validation", "before_commit", "after_commit"])
def test_retry_explicit_preparation_after_interruption(tmp_path, monkeypatch, failure):
    path = tmp_path / "legacy.db"
    seed_history(path)

    def interrupt(*args):
        raise MigrationError("interrupted", "Simulated failure")

    with monkeypatch.context() as patch:
        if failure == "before_validation":
            patch.setattr(migration, "ensure_vector_backfill", interrupt)
        elif failure == "before_commit":
            write = migration.SQLiteMigrationRunner._write_evidence

            def interrupted_write(self, evidence):
                write(self, evidence)
                interrupt()

            patch.setattr(migration.SQLiteMigrationRunner, "_write_evidence", interrupted_write)
        else:
            patch.setattr(migration.SQLiteMigrationRunner, "_complete_evidence", interrupt)
        assert json.loads(_prepare(path).stdout)["error"] == "interrupted"
    with sqlite3.connect(path) as connection:
        stored = connection.execute("SELECT 1 FROM sqlite_schema WHERE name='pc_server_storage_profile'").fetchone()
        assert bool(stored) == (failure == "after_commit")
    if failure == "before_validation":
        prepare_server_storage(settings(path))
    else:
        assert json.loads(_prepare(path, model="different").stdout)["error"] == "embedding_profile_mismatch"
    result = _prepare(path)
    assert result.exit_code == 0, result.output
    assert _tasks(path)["atomic-memory"] == "running"
    prepare_server_storage(settings(path), embedding_profile=PROFILE)


def test_no_implicit_initialization_or_new_journal(tmp_path):
    path = tmp_path / "managed.db"
    assert json.loads(_prepare(path).stdout)["error"] == "uninitialized"
    assert not path.exists()
    prepare_server_storage(settings(path))
    assert json.loads(_prepare(path, model=None).stdout)["error"] == "embedding_profile_mismatch"
    result = _prepare(path)
    assert result.exit_code == 0, result.output
    assert _tasks(path) == {"atomic-memory": "completed", "topic-memory": "completed"}
    assert not (tmp_path / "managed.db.pc-migration-state/maintenance.json").exists()


def test_startup_persists_tasks_before_runtime_and_repairs_missing_rows(tmp_path):
    path = tmp_path / "fresh.db"
    prepare_server_storage(settings(path), embedding_profile=PROFILE)
    assert _tasks(path) == {"atomic-memory": "completed", "topic-memory": "completed"}
    with sqlite3.connect(path) as connection:
        connection.execute("DELETE FROM pc_vector_backfill_state WHERE family='topic-memory'")
        connection.execute(
            "UPDATE pc_vector_backfill_state SET status='failed', verified_at=NULL, last_error_code='inference_timeout' WHERE family='atomic-memory'"
        )
    prepare_server_storage(settings(path), embedding_profile=PROFILE)
    assert _tasks(path) == {"atomic-memory": "failed", "topic-memory": "completed"}
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE pc_vector_backfill_state SET profile_fingerprint=? WHERE family='atomic-memory'", ("0" * 64,)
        )
    result = _prepare(path)
    assert json.loads(result.stdout)["error"] == "embedding_profile_mismatch"
    assert _tasks(path)["atomic-memory"] == "failed"
