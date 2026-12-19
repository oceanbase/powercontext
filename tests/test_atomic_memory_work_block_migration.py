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

"""Install budget recovery without restoring the removed historical alias projection."""

import sqlite3
from contextlib import closing

import pytest

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest


@pytest.mark.parametrize("source_release", [None, "1.4.0"])
@pytest.mark.parametrize("vectors", [False, True])
def test_registered_upgrade_installs_budget_recovery_without_aliases(tmp_path, source_release, vectors):
    embedding = EmbeddingProfile(profile_id="work-block", model="fixture", dimension=3) if vectors else None
    bundle = server_bundle(source_release=source_release, embedding_profile=embedding)
    configuration = {
        "embedding_enabled": vectors,
        "processing_manifest": canonical_processing_manifest(BuiltinConfig()),
    }
    if embedding is not None:
        configuration["embedding_profile"] = embedding.model_dump(mode="json")
    database = tmp_path / "memory.db"
    runner = SQLiteMigrationRunner(database, bundle, configuration=configuration)
    plan = runner.plan()
    runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)

    with closing(sqlite3.connect(database)) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        assert "pc_memory_work_blocks" in tables
        assert "pc_atomic_memory_alias" not in tables
        assert connection.execute("SELECT COUNT(*) FROM pc_memory_work_blocks").fetchone() == (0,)
    assert runner.verify().state == "ready"
    assert not runner.apply().changed
