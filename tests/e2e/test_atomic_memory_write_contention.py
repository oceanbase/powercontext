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

"""Same-Scope Atomic Memory writes wait on the Scope lease, not SQLite's busy timeout."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from powercontext.builtin.persistence.artifacts import ArtifactRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import RuntimeConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, MetricsConfig, ServerSettings
from tests.e2e.server_storage import prepare_server_database


@asynccontextmanager
async def _client(tmp_path: Path, *, busy_timeout_ms: int):
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'contention.db'}", busy_timeout_ms=busy_timeout_ms),
        runtime=RuntimeConfig(artifact_processing_families=()),
        mcp=McpConfig(enabled=False),
        metrics=MetricsConfig(enabled=False),
    )
    await asyncio.to_thread(prepare_server_database, settings)
    app = create_server_app(settings=settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as client,
    ):
        yield client


def test_create_waits_for_same_scope_revision_instead_of_failing_on_sqlite_busy(tmp_path: Path, monkeypatch) -> None:
    """A create arriving while one revision holds the writer succeeds after the commit.

    The reported load keeps a revision open long enough that a concurrent create
    reaches SQLite's writer slot, waits ``busy_timeout`` and returns HTTP 500.
    Both operations must serialize on the Scope lease before touching the writer.
    """

    async def scenario() -> None:
        async with _client(tmp_path, busy_timeout_ms=100) as client:
            scope = await client.post(
                "/v1/scopes",
                json={"title": "Write contention", "summary": "Same Scope", "idempotency_key": "contention"},
            )
            assert scope.status_code == 201, scope.text
            scope_id = scope.json()["scope_id"]
            saved = await client.post(
                "/v1/memory/remember", json={"scope_id": scope_id, "kind": "fact", "text": "Initial fact."}
            )
            assert saved.status_code == 200, saved.text
            artifact = saved.json()["records"][0]["artifact"]
            current = await client.get(f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact['artifact_id']}")
            assert current.status_code == 200, current.text

            entered = asyncio.Event()
            release = asyncio.Event()
            original_revise = ArtifactRepository.revise
            paused = False

            async def revise_with_held_writer(self, *args, **kwargs):
                nonlocal paused
                if not paused:
                    paused = True
                    entered.set()
                    await release.wait()
                return await original_revise(self, *args, **kwargs)

            monkeypatch.setattr(ArtifactRepository, "revise", revise_with_held_writer)
            revision = asyncio.create_task(
                client.put(
                    f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact['artifact_id']}",
                    json={"content": {"kind": "fact", "text": "Revised fact."}},
                    headers={"If-Match": current.headers["etag"]},
                )
            )
            await asyncio.wait_for(entered.wait(), 5)
            remembering = asyncio.create_task(
                client.post(
                    "/v1/memory/remember", json={"scope_id": scope_id, "kind": "fact", "text": "Concurrent fact."}
                )
            )
            # The base create reaches SQLite's writer here and exhausts busy_timeout.
            await asyncio.sleep(0.35)
            release.set()
            revised, remembered = await asyncio.gather(revision, remembering)
            assert revised.status_code == 200, revised.text
            assert remembered.status_code == 200, remembered.text
            assert remembered.json()["records"][0]["text"] == "Concurrent fact."

    asyncio.run(scenario())
