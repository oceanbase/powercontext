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

"""Cold-start admission for built-in workers on managed storage."""

import asyncio
import json
import sqlite3
from contextlib import closing
from functools import partial
from unittest.mock import patch

import pytest

from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING
from powercontext.builtin.persistence.dream import DreamRepository
from powercontext.builtin.persistence.migrations.deployment import deployment_runner
from powercontext.builtin.persistence.migrations.domains import DomainRegistry
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.processing_migration import ProcessingSchemaNotReadyError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.sqlite.atomic_memory_index import SQLiteAtomicMemoryIndex
from powercontext.builtin.persistence.topic_memory import TopicMemoryRepository
from powercontext.builtin.portability import BundleRecoveryRequiredError
from powercontext.builtin.runtime import BuiltinConfig, open_builtin_contexts
from powercontext.builtin.runtime.artifact_processing import SpawnArtifactProcessingWorkerLauncher
from powercontext.builtin.runtime.config import InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS, FamilyWorkerSpec, run_family_worker
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment
from powercontext.builtin.runtime.topic_memory_processing import TopicMemoryWorkerSpec, run_topic_memory_worker
from powercontext.server.settings import ServerSettings
from tests.e2e.server_storage import prepare_server_database


def _observe_worker(entrypoint, probe_dream, assignment):
    # Install observers in the spawned interpreter and let the real checks run if called.
    with (
        patch.object(DomainRegistry, "validate", autospec=True, side_effect=DomainRegistry.validate) as domains,
        patch.object(
            SQLiteAtomicMemoryIndex,
            "validate_current",
            autospec=True,
            side_effect=SQLiteAtomicMemoryIndex.validate_current,
        ) as atomic,
        patch.object(
            TopicMemoryRepository, "initialize", autospec=True, side_effect=TopicMemoryRepository.initialize
        ) as topics,
        patch.object(DreamRepository, "next_pending", autospec=True, side_effect=DreamRepository.next_pending) as dream,
    ):
        result = entrypoint(assignment)
        domains.assert_not_called()
        atomic.assert_not_called()
        assert not any(call.kwargs.get("validate_only") for call in topics.call_args_list)
        if probe_dream:
            dream.assert_awaited()
        return result


@pytest.mark.parametrize(
    ("family", "dream_enabled"), [("memory", False), ("topic-memory", False), ("topic-memory", True)]
)
def test_spawned_worker_completes_with_unregistered_intent(tmp_path, family, dream_enabled):
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}"),
        runtime=RuntimeConfig(dream_enabled=dream_enabled),
        inference=InferenceConfig(generation_model="test"),
    )
    prepare_server_database(settings)
    config = BuiltinConfig(database=settings.database, runtime=settings.runtime, inference=settings.inference)
    if family == "topic-memory":
        binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING
        entrypoint = partial(run_topic_memory_worker, TopicMemoryWorkerSpec(config=config))
    else:
        binding = FAMILY_BINDINGS[family]
        entrypoint = partial(run_family_worker, FamilyWorkerSpec(config=config))

    async def run():
        intents = ArtifactProcessingIntentRepository()
        async with open_builtin_contexts(config) as contexts:
            async with contexts.database.transaction() as connection:
                term = await contexts.repositories.processing_leases.start_single_process_term(connection, "holder")
                accepted = await intents.request(connection, "scope", binding)
                # A domain-wide scan rejects this unrelated row even when Atomic verification is skipped.
                await intents.request(connection, "scope", "unregistered-binding")
            assignment = ArtifactProcessingWorkAssignment(
                binding_name=binding,
                artifact_family=family,
                scope_id="scope",
                worker_id="managed-worker",
                claimed_request_generation=accepted.requested_generation,
                fence=term.fence("single-process"),
            )
            launcher = SpawnArtifactProcessingWorkerLauncher(partial(_observe_worker, entrypoint, dream_enabled))
            handle = await launcher.start(assignment)
            try:
                completion = await asyncio.wait_for(handle.wait(), timeout=60)
                assert completion.outcome == "succeeded"
            finally:
                await handle.terminate()
            async with contexts.database.transaction() as connection:
                acknowledged = await intents.load(connection, "scope", binding)
                assert acknowledged is not None and acknowledged.handled_generation == accepted.requested_generation

        with pytest.raises(MigrationError, match="unsupported_task_format"):
            async with open_builtin_contexts(config):
                pass

    asyncio.run(run())
    with pytest.raises(MigrationError, match="unsupported_task_format"):
        prepare_server_storage(settings)
    with pytest.raises(MigrationError, match="unsupported_task_format"):
        deployment_runner(settings).verify()


@pytest.mark.parametrize(
    ("sql", "error", "match"),
    [
        ("UPDATE pc_schema_revision SET version_num='unknown'", MigrationError, "migration_required"),
        ("DROP INDEX ix_pc_processing_intent_binding_sequence", MigrationError, "incompatible_schema"),
        ("UPDATE pc_artifact_processing_schema SET phase='preparing'", ProcessingSchemaNotReadyError, "not ready"),
        (
            "UPDATE pc_artifact_processing_schema SET config_manifest=json_set(config_manifest, '$.mode', 'dedicated')",
            ProcessingSchemaNotReadyError,
            "configuration differs",
        ),
    ],
    ids=["revision", "layout", "processing-phase", "processing-config"],
)
def test_worker_rejects_unready_database(tmp_path, sql, error, match):
    path = tmp_path / "worker.db"
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    prepare_server_database(ServerSettings(database=config.database))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(sql)
    with pytest.raises(error, match=match):
        asyncio.run(_open_worker(config))


async def _open_worker(config, *, recovery=False):
    async with open_builtin_contexts(config, _topic_memory_worker=True, _archive_recovery=recovery):
        pass


def test_worker_rejects_incomplete_maintenance_history(tmp_path):
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}"))
    settings = ServerSettings(database=config.database)
    prepare_server_database(settings)
    path = tmp_path / "worker.db.pc-migration-state" / "maintenance.json"
    evidence = json.loads(path.read_text())
    evidence["state"] = "active"
    path.write_text(json.dumps(evidence))
    with pytest.raises(MigrationError, match="recovery_required"):
        asyncio.run(_open_worker(config))


def test_worker_rejects_incomplete_restore_even_in_recovery(tmp_path):
    path = tmp_path / "worker.db"
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    prepare_server_database(ServerSettings(database=config.database))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "INSERT INTO pc_portable_restore_receipts "
            "(bundle_id, format_version, total_digest, status, record_count, inserted, already_present, "
            "projections_ready, updated_at) "
            "VALUES ('partial', 1, 'sha256:digest', 'authoritative_restored', 0, 0, 0, false, CURRENT_TIMESTAMP)"
        )
    for recovery in (False, True):
        with pytest.raises(BundleRecoveryRequiredError):
            asyncio.run(_open_worker(config, recovery=recovery))
