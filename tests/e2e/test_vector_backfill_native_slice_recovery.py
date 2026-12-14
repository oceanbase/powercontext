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

"""Opt-in native backend recovery from a killed, partially committed scan batch."""

import asyncio
import json
import signal

import pytest
from fastapi.testclient import TestClient

from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.mysql import MySQLMigrationRunner
from powercontext.builtin.runtime.composition import open_builtin_contexts
from powercontext.builtin.runtime.config import BuiltinConfig, RuntimeConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from powercontext.builtin.scope import ScopeDraft
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings
from tests.builtin.persistence import test_mysql_migration_runner as native_migrations
from tests.builtin.persistence.test_mysql_migration_runner import _apply, _full_server_runner
from tests.builtin.runtime.test_vector_online_backfill import PROFILE
from tests.e2e.test_vector_backfill_slice_recovery import assert_slice_recovery

backend = native_migrations.backend


def _progress(backend):
    def read(connection, _identity, _guard):
        state = connection.exec_driver_sql(
            "SELECT status,cursor_json,progress_json FROM pc_vector_backfill_state WHERE family='atomic-memory'"
        ).one()
        vectors = connection.exec_driver_sql(
            "SELECT count(*) FROM pc_atomic_memory_current WHERE embedding IS NOT NULL"
        ).scalar_one()
        return {
            "status": state[0],
            "cursor": json.loads(state[1]),
            "progress": json.loads(state[2]),
            "vectors": vectors,
        }

    return backend.connections().run(read)


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="Requires an uncatchable process termination signal")
def test_native_sigkill_between_write_slices_resumes_committed_cursor(backend, tmp_path):
    _apply(_full_server_runner(backend), policy="skip")
    config = ServerSettings(database=backend.config, mcp=McpConfig(enabled=False))

    async def create_scope():
        async with open_builtin_contexts(BuiltinConfig(database=backend.config)) as contexts:
            return await contexts.scopes.create(
                ScopeDraft(title="Backfill", summary="Slice recovery", idempotency_key="native-slice-recovery")
            )

    scope_id = asyncio.run(create_scope()).scope_id
    with TestClient(create_server_app(settings=config)) as client:
        for number in range(20):
            created = client.post(
                "/v1/memory/remember",
                json={"scope_id": scope_id, "kind": "fact", "text": f"Historical pipeline record {number:03d}."},
            )
            assert created.status_code == 200, created.text
    records = backend.connections().run(
        lambda connection, _identity, _guard: connection.exec_driver_sql(
            "SELECT artifact_id,text FROM pc_atomic_memory_current ORDER BY artifact_id"
        ).all()
    )
    runner = MySQLMigrationRunner(
        backend.connections(),
        server_bundle(embedding_profile=PROFILE),
        evidence_directory=backend.evidence_directory,
        configuration={
            "processing_manifest": canonical_processing_manifest(BuiltinConfig()),
            "embedding_enabled": True,
            "embedding_profile": PROFILE.model_dump(mode="json"),
        },
    )
    _apply(runner, policy="skip")
    config = config.model_copy(
        update={
            "runtime": RuntimeConfig(
                vector_backfill_batch_size=20,
                vector_backfill_request_max_items=20,
                vector_backfill_request_max_tokens=8192,
                vector_backfill_concurrency=3,
                vector_backfill_requests_per_second=1000,
                vector_backfill_commit_max_vectors=5,
                vector_backfill_write_pause_ms=10_000,
            )
        }
    )
    assert_slice_recovery(tmp_path, config, scope_id, records, lambda: _progress(backend), timeout=90)
