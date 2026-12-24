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

"""Real HTTP, SQLite and spawned Topic Worker; the model endpoint is a local stub."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast

import httpx
import pytest
from pydantic import AnyHttpUrl
from sqlalchemy import insert, select

from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING as BINDING
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.processing import ArtifactProcessingPendingRepository
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.processing_migration import apply_processing_migration
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import BUILTIN_TABLES
from powercontext.builtin.persistence.tables import TOPIC_MEMORY_WORK_BUDGETS_TABLE as BUDGETS
from powercontext.builtin.runtime.artifact_processing import SpawnArtifactProcessingWorkerLauncher
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from powercontext.client import PowerContextClient
from powercontext.http import (
    CaptureContentSourceRequest,
    FlushTopicMemoryRequest,
    GetTopicMemoryProcessingBlockRequest,
    RetryTopicMemoryProcessingRequest,
    TopicMemoryProcessingStatusRequest,
)
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings


class _Provider(ThreadingHTTPServer):
    calls = 0
    fault_stage: str | None = None
    failures = 0
    last_failure = 0.0
    first_recovery_call = 0.0


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        provider = cast(_Provider, self.server)
        provider.calls += 1
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        arguments = '{"probes":[]}'
        if provider.fault_stage:
            stage = "global" if "Evolve the whole Window" in json.dumps(request["messages"]) else "probe"
            if stage == provider.fault_stage and provider.failures < 3:
                provider.failures += 1
                provider.last_failure = time.monotonic()
                body = b'{"error":{"message":"temporarily unavailable"}}'
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if provider.failures == 3 and not provider.first_recovery_call:
                provider.first_recovery_call = time.monotonic()
            if provider.fault_stage == "global":
                arguments = (
                    '{"probes":[{"query":"zircon","evidence_ids":["evidence-0001"]}]}'
                    if stage == "probe"
                    else '{"ambiguous":false,"proposals":[]}'
                )
        message = {"role": "assistant", "content": arguments}
        finish_reason = "stop"
        if request.get("tools"):
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "probe-result",
                        "type": "function",
                        "function": {"name": request["tools"][0]["function"]["name"], "arguments": arguments},
                    }
                ],
            }
            finish_reason = "tool_calls"
        body = json.dumps({
            "id": "probe-result",
            "object": "chat.completion",
            "created": 0,
            "model": request["model"],
            "choices": [{"index": 0, "finish_reason": finish_reason, "message": message}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib override
        pass


async def _wait(predicate):
    async with asyncio.timeout(60):
        while not predicate():  # noqa: ASYNC110 - bounded observation of real Worker exits
            await asyncio.sleep(0.01)


async def _wait_for_initial_block(database, scope):
    """Wait for the first flush to persist its block and release the claim."""
    async with asyncio.timeout(10):
        while True:
            async with database.transaction() as connection:
                row = await ArtifactProcessingIntentRepository().schedule(connection, scope, BINDING)
            if (
                row is not None
                and row.claim_token is None
                and row.report is not None
                and row.report.category == "blocked"
                and row.report.request_generation == row.requested_generation
            ):
                return row
            await asyncio.sleep(0.02)


async def _flush_while_blocked(client, database, scope, blocked_schedule):
    await client.flush_topic_memory(FlushTopicMemoryRequest(scope_id=scope))
    if blocked_schedule is None:
        blocked_schedule = await _wait_for_initial_block(database, scope)
    for _ in range(3):
        await client.flush_topic_memory(FlushTopicMemoryRequest(scope_id=scope))
        await asyncio.sleep(0.03)
    # Ordinary flushes leave the block in place across restart until a manual retry or a due recheck.
    async with database.transaction() as connection:
        current = await ArtifactProcessingIntentRepository().schedule(connection, scope, BINDING)
    assert current is not None and current.claim_token is None
    assert current.requested_generation > blocked_schedule.requested_generation
    assert current.report == blocked_schedule.report
    assert current.report_generation == blocked_schedule.report_generation
    return current


async def _snapshot(database, scope):
    async with database.transaction() as connection:
        budget = (await connection.execute(select(BUDGETS))).mappings().one_or_none()
        cursor = await SourceCursorRepository().load(connection, scope, BINDING)
        pending = await ArtifactProcessingPendingRepository().load(connection, scope, BINDING)
        intent = await ArtifactProcessingIntentRepository().load(connection, scope, BINDING)
    return None if budget is None else dict(budget), 0 if cursor is None else cursor.cursor.sequence, pending, intent


async def _recovered_snapshot(database, scope, supervisor, launches):
    # A retry may arrive after a Worker claimed an older request generation.
    # Wait for the newer intent and any no-op catch-up Worker to finish too.
    async with asyncio.timeout(60):
        while True:
            snapshot = await _snapshot(database, scope)
            intent = snapshot[3]
            completed = supervisor.family_status["topic-memory"]["completed"]
            if launches and completed == len(launches) and intent.requested_generation == intent.handled_generation:
                return snapshot
            await asyncio.sleep(0.01)


async def _disable_processing(database: SQLiteConfig):
    manifest = canonical_processing_manifest(
        BuiltinConfig(database=database, runtime=RuntimeConfig(artifact_processing_families=()))
    )
    async with SQLiteProfile.open(database, tables=BUILTIN_TABLES) as profile:
        for _ in range(10):
            async with profile.database.transaction() as connection:
                progress = await apply_processing_migration(
                    connection, config_manifest=manifest, migration_id="disable-processing"
                )
            if progress.complete:
                break
        assert progress.complete


@pytest.mark.parametrize("flush_after_claim", [False, True], ids=["concurrent-retry", "newer-intent-after-claim"])
def test_http_recovery_preserves_blocks_across_restart_and_processing_mode_changes(  # noqa: C901 - one recovery lifecycle
    tmp_path, monkeypatch, caplog, flush_after_claim
):
    caplog.set_level(logging.WARNING, logger="powercontext.builtin.runtime.artifact_processing")
    monkeypatch.setenv("OPENAI_API_KEY", "local-test-provider")
    launches = []
    release_worker = asyncio.Event()
    original_start = SpawnArtifactProcessingWorkerLauncher.start

    async def observe_start(self, assignment):
        launches.append(assignment)
        if flush_after_claim and len(launches) == 1:
            async with asyncio.timeout(60):
                await release_worker.wait()
        return await original_start(self, assignment)

    monkeypatch.setattr(SpawnArtifactProcessingWorkerLauncher, "start", observe_start)
    provider = _Provider(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=provider.serve_forever, daemon=True)
    thread.start()

    async def scenario():
        scope = None
        retained = None
        retained_block = None
        blocked_schedule = None
        accepted = None
        retry_request = None
        database_config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'terminal.db'}")
        for model in ("before-restart", "after-restart", None):
            settings = ServerSettings(
                database=database_config,
                inference=InferenceConfig()
                if model is None
                else InferenceConfig(
                    generation_model=f"openai-chat:{model}",
                    generation_base_url=AnyHttpUrl(f"http://127.0.0.1:{provider.server_port}/v1"),
                ),
                runtime=RuntimeConfig(artifact_processing_families=() if model is None else ("topic-memory",)),
                mcp=McpConfig(enabled=False),
            )
            if model is None:
                # Use the supported offline mode switch before disabling processing.
                await _disable_processing(database_config)
            app = create_server_app(
                settings=settings,
            )
            warnings_before = len([
                r for r in caplog.records if getattr(r, "event", None) == "artifact_processing.blocked"
            ])
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as transport,
            ):
                client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
                database = app.state.application._provider.database
                supervisor = app.state.application.artifact_processing_supervisor
                if model is None:
                    assert scope is not None and accepted is not None and retry_request is not None
                    before = await _snapshot(database, scope)
                    calls_before = provider.calls
                    launches_before = tuple(launches)
                    assert await client.retry_topic_memory_processing(retry_request) == accepted
                    assert (
                        await client.get_topic_memory_processing_block(
                            GetTopicMemoryProcessingBlockRequest(scope_id=scope, block_id=accepted.block.block_id)
                        )
                    ) == accepted.block
                    assert await _snapshot(database, scope) == before
                    assert tuple(launches) == launches_before and provider.calls == calls_before
                    continue
                if scope is None:
                    scope = (await client.get_default_scope()).scope_id
                    for number in range(2):
                        await client.capture_content_source(
                            CaptureContentSourceRequest(
                                scope_id=scope,
                                source_id=f"source-{number}",
                                content="private source sentinel",
                            )
                        )
                    async with database.transaction() as connection:
                        await connection.execute(
                            insert(BUDGETS).values(
                                scope_id=scope,
                                binding_name=BINDING,
                                source_after=0,
                                source_through=1,
                                attempt_id="retained-attempt",
                                attempts=3,
                                requests=9,
                                tokens=1000,
                                failure_code="",
                            )
                        )
                    retained = (await _snapshot(database, scope))[0]
                # Startup readiness may probe the endpoint independently of processing.
                calls_before_flush = provider.calls
                blocked_schedule = await _flush_while_blocked(client, database, scope, blocked_schedule)
                budget, cursor, pending, intent = await _snapshot(database, scope)
                assert budget == retained and cursor == 0 and pending.source_through == 2
                assert intent.handled_generation == 0 and intent.requested_generation > 0
                assert not launches and provider.calls == calls_before_flush
                assert supervisor.family_status["topic-memory"]["failed"] == 0
                # The block is stored with the Scope, so it is reported when it is first found and not
                # again by later checks or by a restarted process.
                assert len([
                    r for r in caplog.records if getattr(r, "event", None) == "artifact_processing.blocked"
                ]) == warnings_before + (1 if retained_block is None else 0)
                status = await client.get_topic_memory_processing_status(
                    TopicMemoryProcessingStatusRequest(scope_id=scope)
                )
                assert status.state.value == "blocked"
                assert (status.source_cursor, status.source_head) == (0, 2)
                assert status.block is not None
                assert status.block.error_code == "window_attempt_limit"
                assert status.block.last_error_code is None
                assert (status.block.attempts, status.block.requests, status.block.tokens) == (3, 9, 1000)
                if retained_block is None:
                    retained_block = status.block
                assert status.block == retained_block
                assert (
                    await client.get_topic_memory_processing_block(
                        GetTopicMemoryProcessingBlockRequest(scope_id=scope, block_id=status.block.block_id)
                    )
                    == retained_block
                )
                if model == "after-restart":
                    retry_request = RetryTopicMemoryProcessingRequest(scope_id=scope, block_id=status.block.block_id)
                    accepted, repeated = await asyncio.gather(
                        client.retry_topic_memory_processing(retry_request),
                        client.retry_topic_memory_processing(retry_request),
                    )
                    assert accepted == repeated
                    assert accepted.block.blocked_at == retained_block.blocked_at
                    assert accepted.block.retried_at is not None
                    if flush_after_claim:
                        try:
                            await _wait(lambda: bool(launches))
                            await client.flush_topic_memory(FlushTopicMemoryRequest(scope_id=scope))
                        finally:
                            release_worker.set()
                    budget, cursor, pending, intent = await _recovered_snapshot(database, scope, supervisor, launches)
                    assert budget is None and cursor == 2 and pending is None
                    assert intent.requested_generation == intent.handled_generation
                    assert provider.calls == calls_before_flush + 1
                    assert supervisor.family_status["topic-memory"]["failed"] == 0
                    assert await client.retry_topic_memory_processing(retry_request) == accepted
                    assert (
                        await client.get_topic_memory_processing_block(
                            GetTopicMemoryProcessingBlockRequest(scope_id=scope, block_id=retained_block.block_id)
                        )
                        == accepted.block
                    )
                    assert (
                        await client.get_topic_memory_processing_status(
                            TopicMemoryProcessingStatusRequest(scope_id=scope)
                        )
                    ).state.value == "idle"
        assert "private source sentinel" not in caplog.text

    try:
        asyncio.run(scenario())
    finally:
        provider.shutdown()
        provider.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("stage", ["probe", "global"])
def test_spawned_topic_recovers_last_attempt_after_three_http_503s(tmp_path, monkeypatch, stage):
    monkeypatch.setenv("OPENAI_API_KEY", "local-test-provider")
    provider = _Provider(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=provider.serve_forever, daemon=True)
    thread.start()

    async def scenario():
        app = create_server_app(
            settings=ServerSettings(
                database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'interrupted.db'}"),
                inference=InferenceConfig(
                    generation_model="openai-chat:backoff",
                    generation_base_url=AnyHttpUrl(f"http://127.0.0.1:{provider.server_port}/v1"),
                ),
                runtime=RuntimeConfig(artifact_processing_families=("topic-memory",)),
                mcp=McpConfig(enabled=False),
            )
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as transport,
        ):
            client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
            database = app.state.application._provider.database
            scope = (await client.get_default_scope()).scope_id
            await client.capture_content_source(
                CaptureContentSourceRequest(scope_id=scope, source_id="source", content="zircon changed")
            )
            async with database.transaction() as connection:
                await connection.execute(
                    insert(BUDGETS).values(
                        scope_id=scope,
                        binding_name=BINDING,
                        source_after=0,
                        source_through=1,
                        attempt_id="previous-business-failure",
                        attempts=2,
                        requests=4,
                        tokens=1000,
                        failure_code="",
                    )
                )
            provider.fault_stage = stage
            initial_calls = provider.calls
            await client.flush_topic_memory(FlushTopicMemoryRequest(scope_id=scope))
            async with asyncio.timeout(120):
                while True:
                    budget, cursor, pending, intent = await _snapshot(database, scope)
                    assert intent is not None
                    if provider.failures == 3 and budget and budget["finished_at"] is not None:
                        break
                    await asyncio.sleep(0.1)
                assert cursor == 0 and pending is not None
                assert budget["attempts"] == 3 and budget["failure_code"] == ""
                assert budget["last_error_code"] == f"dependency_interrupted_{stage}"
                assert budget["requests"] > 4 and budget["tokens"] > 1000
                status_request = TopicMemoryProcessingStatusRequest(scope_id=scope)
                status = await client.get_topic_memory_processing_status(status_request)
                assert status.state.value == "pending" and status.block is None
                while True:
                    budget, cursor, pending, intent = await _snapshot(database, scope)
                    if cursor == 1:
                        break
                    assert cursor == 0
                    await asyncio.sleep(0.1)
            assert budget is None and pending is None
            assert intent.handled_generation == intent.requested_generation
            assert provider.first_recovery_call - provider.last_failure >= 30
            # The fourth attempt is a real call. A paused global must also prevent wasted probes.
            assert provider.calls - initial_calls == (4 if stage == "probe" else 8)
            assert (await client.get_topic_memory_processing_status(status_request)).state.value == "idle"
            assert app.state.application.artifact_processing_supervisor.family_status["topic-memory"]["failed"] == 0

    try:
        asyncio.run(scenario())
    finally:
        provider.shutdown()
        provider.server_close()
        thread.join(timeout=5)
