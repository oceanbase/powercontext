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

"""Released SQLite collection status remains unconfirmed across the managed upgrade."""

import asyncio
import json
import shutil
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

from powercontext.builtin.persistence.migrations import MigrationBundle, SQLiteMigrationRunner
from powercontext.builtin.persistence.source_collection import SourceCollectionRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("released_revision", "pending_revisions"),
    [("v1_6_3", ("v1_6_4", "v1_6_5", "000")), ("v1_6_4", ("v1_6_5", "000")), ("v1_6_5", ("000",))],
)
def test_released_device_completion_requires_a_new_report_after_upgrade(
    tmp_path: Path, released_revision: str, pending_revisions: tuple[str, ...]
) -> None:
    database = tmp_path / "released.db"
    bundle = MigrationBundle(ROOT / "src/powercontext/builtin/persistence/migrations/server_resources")
    configuration = {"processing_manifest": canonical_processing_manifest(BuiltinConfig())}
    released = tmp_path / "released-bundle"
    shutil.copytree(bundle.directory, released)
    retained = set(bundle.revisions[: bundle.revisions.index(released_revision) + 1])
    for directory in (released, released / "mysql"):
        for revision in list(ScriptDirectory(str(directory)).walk_revisions()):
            if revision.revision not in retained:
                Path(revision.path).unlink()
    manifest_path = released / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["domain_steps"] = [step for step in manifest["domain_steps"] if step["revision"] in retained]
    if manifest["gateway_state"]["revision"] not in retained:
        del manifest["gateway_state"]
    for key in ("revision_resources", "sqlite_fingerprints", "domain_readiness"):
        manifest[key] = {revision: value for revision, value in manifest[key].items() if revision in retained}
    manifest["mysql_state_layouts"] = [
        resource
        for resource in manifest["mysql_state_layouts"]
        if set(json.loads((released / resource).read_text())["revisions"]) <= retained
    ]
    manifest_path.write_text(json.dumps(manifest))
    released_runner = SQLiteMigrationRunner(database, MigrationBundle(released), configuration=configuration)
    assert released_runner.bundle.head == released_revision
    released_plan = released_runner.plan()
    released_runner.apply(plan_id=released_plan.plan_id, accepted=True, maintenance_confirmed=True)
    engine = create_engine(f"sqlite:///{database}")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO pc_source_collect_targets "
                "(scope_id, target_id, runner, capability, target_key, parameters, enabled, config_version, "
                "updated_at, updated_by, last_attempt_at, last_success_at, consecutive_failures, has_more) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "scope",
                    "history",
                    "device",
                    "codex-memory",
                    "memory",
                    b"{}",
                    1,
                    7,
                    "2026-11-01 00:00:00",
                    "service:device",
                    "2026-11-02 00:00:00",
                    "2026-11-02 00:00:00",
                    0,
                    0,
                ),
            )
            original = dict(connection.exec_driver_sql("SELECT * FROM pc_source_collect_targets").mappings().one())
        runner = SQLiteMigrationRunner(database, bundle, configuration=configuration)
        plan = runner.plan()
        assert plan.source_revision == released_revision
        assert plan.target_revision == "000"
        assert plan.revisions == pending_revisions
        runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
        assert runner.verify().state == "ready"
        assert not runner.apply().changed
        with engine.connect() as connection:
            upgraded = dict(connection.exec_driver_sql("SELECT * FROM pc_source_collect_targets").mappings().one())
            assert {name: upgraded[name] for name in original} == original
            assert upgraded["completion_reported"] == 0
    finally:
        engine.dispose()

    async def inspect_and_report() -> None:
        repository = SourceCollectionRepository()
        async with (
            SQLiteProfile.open(SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"), tables=()) as profile,
            profile.database.transaction() as connection,
        ):
            historical = await repository.target(connection, "scope", "history")
            assert historical is not None and historical.status.has_more is True
            assert historical.status.last_success_at is not None
            assert historical.status.last_success_at >= historical.updated_at
            assert historical.status.last_error_code is None
            assert await repository.record_status(connection, "scope", "history", "device", has_more=False)
            reported = await repository.target(connection, "scope", "history")
            assert reported is not None and reported.status.has_more is False

    asyncio.run(inspect_and_report())
