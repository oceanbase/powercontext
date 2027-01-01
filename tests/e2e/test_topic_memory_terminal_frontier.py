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
import os
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast

import httpx
import pytest
from pydantic import AnyHttpUrl
from sqlalchemy import insert, select
from typer.testing import CliRunner

from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING as BINDING
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.processing import ArtifactProcessingPendingRepository
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.processing_migration import apply_processing_migration
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import BUILTIN_TABLES
from powercontext.builtin.persistence.tables import TOPIC_MEMORY_WORK_BUDGETS_TABLE as BUDGETS
from powercontext.builtin.runtime import CaptureSource, open_builtin_runtime
from powercontext.builtin.runtime.artifact_processing import SpawnArtifactProcessingWorkerLauncher
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from powercontext.builtin.scope import ScopeDraft
from powercontext.cli.app import create_cli
from powercontext.client import PowerContextClient
from powercontext.http import (
    CaptureContentSourceRequest,
    FlushTopicMemoryRequest,
    GetTopicMemoryProcessingBlockRequest,
    RetryTopicMemoryProcessingRequest,
    TopicMemoryProcessingStatusRequest,
)
from powercontext.server.cli import app as server_app
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings


class _Provider(ThreadingHTTPServer):
    calls = 0


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        cast(_Provider, self.server).calls += 1
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        message = {"role": "assistant", "content": '{"probes":[]}'}
        finish_reason = "stop"
        if request.get("tools"):
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "probe-result",
                        "type": "function",
                        "function": {"name": request["tools"][0]["function"]["name"], "arguments": '{"probes":[]}'},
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


def test_idle_recovery_cursor_survives_offline_checks_and_restart(tmp_path, monkeypatch):
    class UnavailableOnce(_Handler):
        def do_POST(self):
            provider = cast(_Provider, self.server)
            if provider.calls == 0:
                provider.calls += 1
                self.send_error(503)
                return
            super().do_POST()

    monkeypatch.setenv("OPENAI_API_KEY", "local-test-provider")
    for key in tuple(os.environ):
        if key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)
    database = tmp_path / "idle.db"
    url = f"sqlite+aiosqlite:///{database}"
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "sqlite")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", url)
    provider = _Provider(("127.0.0.1", 0), UnavailableOnce)
    thread = threading.Thread(target=provider.serve_forever, daemon=True)
    thread.start()
    config = BuiltinConfig(
        database=SQLiteConfig(url=url),
        inference=InferenceConfig(
            generation_model="openai-chat:test",
            generation_base_url=AnyHttpUrl(f"http://127.0.0.1:{provider.server_port}/v1"),
        ),
        runtime=RuntimeConfig(
            artifact_processing_families=("topic-memory",), profile_schedule_enabled=False, dream_enabled=False
        ),
    )

    async def flush(start, end):
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Recovery", summary="Offline", idempotency_key="offline")
            )
            for index in range(start, end):
                await runtime.sources.for_scope(scope.scope_id).capture(
                    CaptureSource(source_id=f"source-{index}", content=f"Example {index}", metadata={})
                )
            topic = runtime.topic_memory.for_scope(scope.scope_id)
            await topic.flush()
            async with asyncio.timeout(90):
                while (status := await topic.processing_status()).state != "idle":
                    assert status.block is None
                    await asyncio.sleep(0.05)
            assert status.source_cursor == end

    try:
        asyncio.run(flush(0, 1))
        with closing(sqlite3.connect(database)) as connection:
            cursor = connection.execute(
                "SELECT cursor FROM pc_source_cursors WHERE binding_name=?", (BINDING,)
            ).fetchone()
            assert json.loads(cursor[0]) == {"sequence": 1, "topic_window_limit": 2}
        original = database.read_bytes()
        results = [
            CliRunner().invoke(create_cli([server_app]), ["server", "atomic-memory-migrate", "--action", action])
            for action in ("plan", "verify")
        ]
        assert [r.exit_code for r in results] == [0, 0], [json.loads(r.output)["errors"] for r in results]
        assert database.read_bytes() == original
        assert provider.calls == 2
        asyncio.run(flush(1, 4))
        # Three more sources need two probes under the retained cap of two.
        assert provider.calls == 4
    finally:
        provider.shutdown()
        provider.server_close()
        thread.join()
