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

"""Deferred and superseded collections leave the target status alone."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest
from sqlalchemy import select

from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.source_collection import SERVER_RUNNER, SourceCollectionRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import BUILTIN_TABLES, SOURCE_COLLECT_TARGETS_TABLE
from powercontext.builtin.plugins import collector
from powercontext.builtin.plugins.executor import PluginWorkerSpec
from powercontext.builtin.plugins.manifest import load_plugin
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment
from powercontext.builtin.runtime.processing_recovery import ProcessingPaused
from tests.processing_claims import claim_intent, expire_claim

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "source_plugins"
SUCCESSOR = "successor"


@pytest.mark.parametrize("outcome", ["successor_running", "successor_finished", "paused"])
def test_deferred_or_superseded_collection_preserves_target_status(tmp_path, monkeypatch, outcome):
    directory = tmp_path / "plugins" / "tickets"
    shutil.copytree(EXAMPLES / "tickets", directory)
    manifest, _ = load_plugin(directory)
    binding = manifest.binding_name
    intents = ArtifactProcessingIntentRepository()
    targets = SourceCollectionRepository()

    async def scenario():
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile:
            database = profile.database
            async with database.transaction() as connection:
                target, _ = await targets.add_target(
                    connection,
                    scope_id="scope",
                    runner=SERVER_RUNNER,
                    capability=manifest.name,
                    target_key="tickets",
                    parameters={"file": "/tickets.json"},
                    actor="service:admin",
                )
                # An earlier collection left more to collect, which keeps the target ahead in the rotation.
                await targets.record_status(connection, "scope", target.target_id, SERVER_RUNNER, has_more=True)
                previous = await targets.target(connection, "scope", target.target_id)
                await intents.request(connection, "scope", binding)
                await claim_intent(connection, "scope", binding, "old-worker")

            class Collector:
                async def collect(self, request):
                    if outcome == "paused":
                        raise ProcessingPaused(("generation", ""))
                    # Another invocation takes the Scope over while this one collects, then this one fails.
                    async with database.transaction() as connection:
                        await expire_claim(connection, "scope", binding)
                        await claim_intent(connection, "scope", binding, SUCCESSOR)
                        if outcome == "successor_finished":
                            await intents.acknowledge(connection, "scope", binding, 1, claim_token=SUCCESSOR)
                    raise RuntimeError

            async def setup(_context):
                return Collector()

            load = collector.load_plugin

            def load_with_collector(plugin_directory, name):
                loaded, declaration = load(plugin_directory, name)
                return loaded, declaration.model_copy(update={"setup": setup})

            monkeypatch.setattr(collector, "load_plugin", load_with_collector)
            assignment = ArtifactProcessingWorkAssignment(
                binding_name=binding,
                scope_id="scope",
                artifact_family=collector.collection_family(manifest.name),
                claimed_request_generation=1,
                worker_id="old-worker",
            )
            spec = PluginWorkerSpec(
                database=SQLiteConfig(),
                directory=str(directory),
                manifest=manifest.model_dump(mode="json"),
                storage_root=str(tmp_path / "plugin-storage"),
            )
            with pytest.raises(ProcessingPaused if outcome == "paused" else RuntimeError):
                await collector.execute_collect(spec, assignment, database=database)
            table = SOURCE_COLLECT_TARGETS_TABLE
            async with database.transaction() as connection:
                assert await targets.target(connection, "scope", target.target_id) == previous
                stored = (
                    await connection.execute(
                        select(table.c.has_more, table.c.consecutive_failures, table.c.last_error_code).where(
                            table.c.target_id == target.target_id
                        )
                    )
                ).one()
            assert tuple(stored) == (True, 0, None)

    asyncio.run(scenario())
