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
import multiprocessing
import signal
from hashlib import sha256

import httpx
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
from tests.builtin.runtime.test_vector_backfill_pipeline import wait_for
from tests.builtin.runtime.test_vector_online_backfill import PROFILE
from tests.e2e.test_vector_backfill_slice_recovery import _port, _serve, _wait_http

backend = native_migrations.backend


def _progress(backend):
    def read(connection, _identity, _guard):
        state = connection.exec_driver_sql(
            "SELECT status,cursor_json,progress_json FROM pc_vector_backfill_state WHERE family='atomic-memory'"
        ).one()
        vectors = connection.exec_driver_sql(
            "SELECT count(*) FROM pc_atomic_memory_current WHERE embedding IS NOT NULL"
        ).scalar_one()
        return state[0], json.loads(state[1]), json.loads(state[2]), vectors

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
    context = multiprocessing.get_context("spawn")
    checkpoint = tmp_path / "committed-slice.json"
    port = _port()
    process = context.Process(
        target=_serve,
        args=(config, port, str(tmp_path / "before.jsonl"), str(checkpoint)),
    )
    process.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
            _wait_http(client, process, timeout=90)
            wait_for(checkpoint.exists, timeout=90)
            response = client.post(
                "/v1/memory/search", json={"scope_id": scope_id, "query": "Historical pipeline", "mode": "fts"}
            )
            assert response.status_code == 200 and response.json()["hits"], response.text
        process.kill()
        process.join(timeout=10)
        assert process.exitcode == -signal.SIGKILL
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=10)
        process.close()
    # The embedded engine is opened only after the Server process is dead.
    status, cursor, progress, vectors = _progress(backend)
    assert status == "running"
    assert cursor == [scope_id, records[4][0]]
    assert progress["processed"] == progress["written"] == vectors == 5

    config = config.model_copy(
        update={"runtime": config.runtime.model_copy(update={"vector_backfill_write_pause_ms": 0})}
    )
    resumed_calls = tmp_path / "after.jsonl"
    port = _port()
    process = context.Process(target=_serve, args=(config, port, str(resumed_calls)))
    process.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
            _wait_http(client, process, ready=True, timeout=90)
            found = client.post(
                "/v1/memory/search", json={"scope_id": scope_id, "query": "Historical pipeline", "mode": "vector"}
            )
            assert found.status_code == 200 and found.json()["hits"], found.text
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=10)
        if process.is_alive():
            process.kill()
            process.join(timeout=10)
        process.close()
    actual = {item for line in resumed_calls.read_text().splitlines() for item in json.loads(line)}
    assert actual == {sha256(("fact\n" + text).encode()).hexdigest() for _, text in records[5:]}
    status, cursor, progress, vectors = _progress(backend)
    assert status == "completed"
    assert cursor == [scope_id, records[-1][0]]
    assert progress["processed"] == progress["written"] == vectors == 20
