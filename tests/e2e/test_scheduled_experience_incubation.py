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

from __future__ import annotations

import asyncio
from pathlib import Path
from time import monotonic
from typing import cast

import httpx
import pytest

from powercontext.builtin.artifacts.experience import (
    EXPERIENCE_INCUBATION_CURSOR_NAME,
    ExperienceCandidateInput,
    ExperienceContent,
)
from powercontext.builtin.authz.composition import open_builtin_access_control
from powercontext.builtin.authz.worker import open_worker_security
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import (
    ApproveCandidateRequest,
    BuiltinConfig,
    CaptureSource,
    GetExperienceRequest,
    InferenceConfig,
    RuntimeConfig,
    open_builtin_runtime,
)
from powercontext.builtin.runtime import (
    ListCandidatesRequest as RuntimeListCandidatesRequest,
)
from powercontext.builtin.runtime.composition import open_builtin_contexts
from powercontext.builtin.runtime.family_processing import process_family_invocation
from powercontext.builtin.runtime.relational import RelationalContexts
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.sources import ContentSource
from powercontext.client import PowerContextClient
from powercontext.http import (
    CandidateFamily,
    CandidateStatus,
    CaptureContentSourceRequest,
    ListCandidatesRequest,
    PrepareContextRequest,
)
from powercontext.http._generated.models import PreparedContext
from powercontext.server.app import ServerApplication, create_app
from powercontext.server.factory import create_server_app
from powercontext.server.settings import DashboardConfig, McpConfig, ServerSettings
from powercontext.sources import Source, SourceRef
from tests.e2e.atomic_memory_migration_backend import MigrationBackend


class _TaskOutcomePipeline:
    async def incubate(self, sources: tuple[Source, ...], /) -> tuple[ExperienceCandidateInput, ...]:
        return tuple(
            ExperienceCandidateInput(
                proposal=ExperienceContent(
                    situation="A strict configuration fixture failed.",
                    action="Set the configuration mode to strict.",
                    outcome=source.content,
                    lesson="Run the strict fixture after configuration changes.",
                ),
                sources=(SourceRef(source_type="content", source_id=source.name),),
            )
            for source in sources
            if isinstance(source, ContentSource) and source.metadata.get("kind") == "task-outcome"
        )


def test_source_batch_incubation_review_and_artifact_readback(migration_backend: MigrationBackend) -> None:
    async def scenario() -> None:
        async with open_builtin_runtime(
            BuiltinConfig(database=migration_backend.config), experience_pipeline=_TaskOutcomePipeline()
        ) as runtime:
            assert runtime.scopes is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="Experience", summary="Source batch readback", idempotency_key="source-batch")
                )
            ).scope_id
            sources = runtime.sources.for_scope(scope)
            receipts = await sources.capture_many(
                tuple(
                    CaptureSource(
                        source_id=f"task-{index}",
                        content=f"Verified result {index}",
                        metadata={"kind": "task-outcome"},
                    )
                    for index in range(20)
                )
            )
            assert tuple(receipt.sequence for receipt in receipts) == tuple(range(1, 21))
            assert (
                await sources.capture_many(
                    tuple(
                        CaptureSource(
                            source_id=f"task-{index}",
                            content=f"Verified result {index}",
                            metadata={"kind": "task-outcome"},
                        )
                        for index in range(20)
                    )
                )
                == receipts
            )
            result = await runtime.experience.for_scope(scope).incubate(limit=20)
            inbox = await runtime.review.for_scope(scope).list(
                RuntimeListCandidatesRequest(family="experience", limit=100)
            )
            assert result.candidate_count == len(inbox.candidates) == 20
            candidate = inbox.candidates[0]
            approved = await runtime.review.for_scope(scope).approve(
                ApproveCandidateRequest(candidate_id=candidate.candidate_id, expected_version=candidate.version)
            )
            assert approved.result_artifact is not None
            experience = await runtime.experience.for_scope(scope).get(
                GetExperienceRequest(artifact=approved.result_artifact)
            )
            assert experience.lineage.sources == candidate.sources

    asyncio.run(scenario())


def test_enforced_binding_rejects_unsecured_experience_auto_approval_worker(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'standalone.db'}")
        config = BuiltinConfig(
            database=database,
            inference=InferenceConfig(generation_model="test"),
            runtime=RuntimeConfig(
                experience_schedule_seconds=60,
                artifact_processing_families=("experience",),
                experience_auto_approve_scopes=("team",),
            ),
        )
        async with open_builtin_runtime(config) as runtime, open_builtin_access_control(database) as access:
            with pytest.raises(ValueError, match="Experience worker"):
                create_app(application=cast(ServerApplication, runtime), access_control=access, access_mode="enforced")

    asyncio.run(scenario())


def _experience_worker(spec, assignment):
    async def run():
        async with (
            open_builtin_contexts(spec.config, experience_pipeline=_TaskOutcomePipeline()) as contexts,
            open_worker_security(spec.worker_security, contexts.database) as security,
        ):
            return await process_family_invocation(contexts, assignment, config=spec.config, security=security)

    return asyncio.run(run())


def _app(database: Path, *, auto_scopes: tuple[str, ...] = ()):
    return create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
            runtime=RuntimeConfig(
                experience_schedule_seconds=0.02,
                artifact_processing_families=("experience",),
                experience_auto_approve_scopes=auto_scopes,
            ),
            inference=InferenceConfig(generation_model="test"),
            dashboard=DashboardConfig(enabled=True),
            mcp=McpConfig(enabled=False),
        ),
    )


async def _scheduled_experience(client: PowerContextClient, scope_id: str, status: CandidateStatus):
    deadline = monotonic() + 30
    while monotonic() < deadline:
        page = await client.list_candidates(
            ListCandidatesRequest(
                scope_id=scope_id,
                family=CandidateFamily.EXPERIENCE,
                status=status,
            )
        )
        if page.candidates:
            return page.candidates
        await asyncio.sleep(0.02)
    raise AssertionError("scheduled Experience Candidate did not reach the Review Inbox")  # noqa: TRY003


async def _wait_for_handled(app, scope_id: str, minimum_generation: int) -> int:
    contexts = app.state.application._provider
    assert isinstance(contexts, RelationalContexts)
    async with asyncio.timeout(30):
        while True:
            async with contexts.database.transaction() as connection:
                intent = await ArtifactProcessingIntentRepository().load(
                    connection, scope_id, EXPERIENCE_INCUBATION_CURSOR_NAME
                )
            if (
                intent is not None
                and intent.handled_generation >= minimum_generation
                and intent.handled_generation == intent.requested_generation
                and intent.clean_generation == intent.dirty_generation
            ):
                return intent.handled_generation
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("auto_approve", [False, True])
def test_scheduler_incubates_task_outcome_once_and_preserves_review_gating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auto_approve: bool
) -> None:
    # The deterministic adapter is rebuilt in the spawned child. Discovery,
    # the Scope invocation transaction, durable acknowledgement and Inbox are real.
    monkeypatch.setattr("powercontext.builtin.runtime.composition.run_family_worker", _experience_worker)

    async def scenario() -> None:
        database = tmp_path / "powercontext.db"
        initial = _app(database)
        async with initial.router.lifespan_context(initial):
            scope = await initial.state.application.scopes.default_scope_id()
        app = _app(database, auto_scopes=(scope,) if auto_approve else ())
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as transport,
        ):
            client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
            scope_id = (await client.get_default_scope()).scope_id
            captured = await client.capture_content_source(
                CaptureContentSourceRequest(
                    scope_id=scope_id,
                    source_id="task-1",
                    content="python test_config.py passed",
                    metadata={"kind": "task-outcome"},
                )
            )
            candidates = await _scheduled_experience(
                client, scope_id, CandidateStatus.APPROVED if auto_approve else CandidateStatus.PENDING
            )
            handled_generation = await _wait_for_handled(app, scope_id, 1)
            prepared = await client.prepare_context(
                PrepareContextRequest(
                    scope_id=scope_id,
                    query="strict fixture configuration",
                )
            )
            assert isinstance(prepared, PreparedContext)

            assert len(candidates) == 1
            assert candidates[0].source_refs == [captured.source]
            assert (candidates[0].result_artifact is not None) == auto_approve
            assert candidates[0].auto_approved_by == ("runtime" if auto_approve else None)
            assert (prepared.status != "empty") == auto_approve
            params = {"scope": scope_id, "candidate_id": candidates[0].candidate_id, "view": "history", "lang": "en"}
            for path in ("/dashboard/review", "/dashboard/review/inspect"):
                page = await transport.get(path, params=params)
                assert page.status_code == 200, page.text
                assert ("Automatically approved by runtime" in page.text) == auto_approve

        restored = _app(database)
        async with (
            restored.router.lifespan_context(restored),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=restored),
                base_url="http://testserver",
            ) as transport,
        ):
            client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
            await client.capture_content_source(
                CaptureContentSourceRequest(
                    scope_id=scope_id,
                    source_id="follow-up",
                    content="The recorded outcome remains available after restarting the Server.",
                )
            )
            await _wait_for_handled(restored, scope_id, handled_generation + 1)
            candidates = await _scheduled_experience(
                client, scope_id, CandidateStatus.APPROVED if auto_approve else CandidateStatus.PENDING
            )
            assert len(candidates) == 1

    asyncio.run(scenario())
