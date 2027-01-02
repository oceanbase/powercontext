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

"""Scope completion must agree with domain progress and Server ownership."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import partial

import pytest
from sqlalchemy import func, select

from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryCandidate, AtomicMemoryExtractionOutput
from powercontext.builtin.artifacts.experience import ExperienceCandidateInput, ExperienceContent
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.artifacts.topic_memory import TopicMemoryCapabilityError
from powercontext.builtin.authz import AccessConflictError, AccessDeniedError, PrincipalRef
from powercontext.builtin.authz.repository import ACCESS_OWNERS_TABLE, ACCESS_TABLES
from powercontext.builtin.authz.worker import WorkerSecuritySpec, open_worker_security
from powercontext.builtin.inference import InferenceTimeoutError
from powercontext.builtin.inference.models import GenerationResult, InferenceUsage
from powercontext.builtin.inference.usage import UsageReportingStructuredGenerator
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.processing_migration import bootstrap_processing_schema
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import (
    ARTIFACT_HEADS_TABLE,
    BUILTIN_TABLES,
    CANDIDATE_HEADS_TABLE,
    MODEL_USAGE_DAILY_TABLE,
)
from powercontext.builtin.runtime.artifact_processing import SpawnArtifactProcessingWorkerLauncher
from powercontext.builtin.runtime.composition import _initialize_atomic_memory_authority, open_builtin_contexts
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.family_processing import (
    FAMILY_BINDINGS,
    FamilyWorkerSpec,
    _process_family_invocation,
    _run_family_worker,
    process_family_invocation,
    run_family_worker,
)
from powercontext.builtin.runtime.models import MemoryFlushResult
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerOutcome,
)
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from powercontext.builtin.runtime.relational import RelationalContexts
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.sources import SourceCursor
from powercontext.sources import SourceRef
from tests.e2e.dream_support import atomic_memory_pipeline, memory_source_text
from tests.processing_claims import claim_intent

# Observe cold child imports, execution, and natural exit separately from fault deadlines.
_WORKER_LIFECYCLE_TIMEOUT_SECONDS = 60


def _open_sqlite(config: BuiltinConfig, *, tables):
    assert isinstance(config.database, SQLiteConfig)
    return SQLiteProfile.open(config.database, tables=tables)


class MemoryPipeline:
    async def generate(self, request):
        return GenerationResult(
            output=AtomicMemoryExtractionOutput(
                candidates=tuple(
                    AtomicMemoryCandidate(
                        kind="fact", text=text, evidence_ids=(source.evidence_id,), description="Extracted fixture fact"
                    )
                    for source in request.evidence
                    if (text := memory_source_text(source)) is not None
                )
            )
        )


class ExperiencePipeline:
    async def incubate(self, sources):
        return tuple(
            ExperienceCandidateInput(
                proposal=ExperienceContent(
                    situation="Configuration", action="Test", outcome=source.content, lesson="Verify"
                ),
                sources=(SourceRef(source_type="content", source_id=source.name),),
            )
            for source in sources
        )


class ProfileGenerator:
    async def generate(self, value):
        return "# Preferences\n\nVerify every change."


class _FakeDecisionModel:
    policy_id = "test.worker.decision.v1"

    async def evaluate(self, request, /):
        raise AssertionError


class _HeldMemoryContexts(RelationalContexts):
    async def process_memory(self, *_args, **_kwargs):
        return MemoryFlushResult(
            previous_cursor=0,
            high_watermark=1,
            current_cursor=1,
            source_count=1,
            memory_ref=None,
            held_count=1,
            hold_codes=("evidence_limit_exceeded",),
        )


async def prepare(profile, family, *, runtime: RuntimeConfig | None = None):
    runtime = runtime or RuntimeConfig()
    contexts = RelationalContexts(
        database=profile.database,
        candidate_pipeline=atomic_memory_pipeline(MemoryPipeline()),
        experience_pipeline=ExperiencePipeline(),
        model_usage_write_timeout_seconds=runtime.model_usage_write_timeout_seconds,
        model_usage_flush_timeout_seconds=runtime.model_usage_flush_timeout_seconds,
    )
    async with profile.database.transaction() as connection:
        await _initialize_atomic_memory_authority(connection)
        await contexts.atomic_memory.index.initialize(connection)
    contexts.profiles.generator = ProfileGenerator()
    scope = (
        await contexts.scopes.create(ScopeDraft(title="Worker", summary="Worker", idempotency_key="worker"))
    ).scope_id
    await contexts.records.create_source(scope, "content", "Run the configuration tests.")
    if family == "profile":
        await contexts.profiles.put_policy(scope, generation_enabled=True, expected_version=0)
    async with profile.database.transaction() as connection:
        intent = await ArtifactProcessingIntentRepository().request(connection, scope, FAMILY_BINDINGS[family])
        await claim_intent(connection, scope, FAMILY_BINDINGS[family], "worker-1")
    assignment = ArtifactProcessingWorkAssignment(
        binding_name=FAMILY_BINDINGS[family],
        scope_id=scope,
        artifact_family=family,
        claimed_request_generation=intent.requested_generation,
        worker_id="worker-1",
    )
    return contexts, assignment


def security_spec(*, allowed=True):
    return WorkerSecuritySpec(
        principal=PrincipalRef(type="service", id="worker-test"),
        deployment_id="test",
        static_preset=allowed,
    ).model_dump(mode="json")


def test_memory_timeout_retries_shrink_without_acknowledging_or_skipping_input(tmp_path, monkeypatch):
    windows = []
    original = MemoryPipeline.generate

    async def bounded_extract(self, request):
        windows.append(tuple(source.source_ref.source_id for source in request.evidence))
        if len(request.evidence) > 1:
            raise InferenceTimeoutError("generate", 60)
        return await original(self, request)

    monkeypatch.setattr(MemoryPipeline, "generate", bounded_extract)

    async def scenario():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'timeout.db'}"))
        async with _open_sqlite(config, tables=BUILTIN_TABLES) as profile:
            contexts, assignment = await prepare(profile, "memory")
            for index in range(3):
                await contexts.records.create_source(assignment.scope_id, "content", f"Additional fact {index}")
            for _ in range(2):
                with pytest.raises(InferenceTimeoutError):
                    await process_family_invocation(contexts, assignment, config=config)
                async with profile.database.transaction() as connection:
                    cursor = await SourceCursorRepository().load(
                        connection, assignment.scope_id, assignment.binding_name
                    )
                    intent = await ArtifactProcessingIntentRepository().load(
                        connection, assignment.scope_id, assignment.binding_name
                    )
                assert cursor is not None and cursor.cursor.sequence == 0
                assert intent is not None and intent.handled_generation == 0
            for position in range(1, 5):
                assert (await process_family_invocation(contexts, assignment, config=config)).outcome == "succeeded"
                # Replaying an acknowledged invocation cannot process its successor.
                await process_family_invocation(contexts, assignment, config=config)
                async with profile.database.transaction() as connection:
                    cursor = await SourceCursorRepository().load(
                        connection, assignment.scope_id, assignment.binding_name
                    )
                    assert cursor is not None and cursor.cursor.sequence == position
                    intent = await ArtifactProcessingIntentRepository().load(
                        connection, assignment.scope_id, assignment.binding_name
                    )
                    assert intent is not None and intent.handled_generation == assignment.claimed_request_generation
                    if position < 4:
                        assert intent.dirty_generation > intent.clean_generation
                        request = await ArtifactProcessingIntentRepository().request(
                            connection, assignment.scope_id, assignment.binding_name
                        )
                        await claim_intent(
                            connection, assignment.scope_id, assignment.binding_name, assignment.worker_id
                        )
                        assignment = replace(assignment, claimed_request_generation=request.requested_generation)
                    else:
                        assert intent.dirty_generation == intent.clean_generation
            assert tuple(item for window in windows[2:] for item in window) == windows[0]

    asyncio.run(scenario())


@pytest.mark.parametrize("family", ["memory", "experience", "profile"])
def test_owner_failure_rolls_back_domain_cursor_and_ack_then_retry_owns_result(tmp_path, family):
    async def scenario():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'atomic.db'}"))
        async with _open_sqlite(config, tables=(*BUILTIN_TABLES, *ACCESS_TABLES)) as profile:
            contexts, assignment = await prepare(profile, family)
            async with open_worker_security(security_spec(), profile.database) as security:
                assert security is not None
                async with profile.database.transaction() as connection:
                    await connection.exec_driver_sql(
                        "CREATE TRIGGER fail_owner_insert BEFORE INSERT ON pc_access_owners "
                        "BEGIN SELECT RAISE(ABORT, 'ownership failure'); END"
                    )
                with pytest.raises(AccessConflictError):
                    await process_family_invocation(contexts, assignment, config=config, security=security)
                async with profile.database.transaction() as connection:
                    cursor = await SourceCursorRepository().load(
                        connection, assignment.scope_id, assignment.binding_name
                    )
                    intent = await ArtifactProcessingIntentRepository().load(
                        connection, assignment.scope_id, assignment.binding_name
                    )
                    assert cursor is None
                    assert intent is not None and intent.handled_generation == 0
                    for table in (ARTIFACT_HEADS_TABLE, CANDIDATE_HEADS_TABLE, ACCESS_OWNERS_TABLE):
                        assert await connection.scalar(select(func.count()).select_from(table)) == 0
                async with profile.database.transaction() as connection:
                    await connection.exec_driver_sql("DROP TRIGGER fail_owner_insert")
                result = await process_family_invocation(contexts, assignment, config=config, security=security)
                assert result.outcome == ArtifactProcessingWorkerOutcome.SUCCEEDED
                async with profile.database.transaction() as connection:
                    cursor = await SourceCursorRepository().load(
                        connection, assignment.scope_id, assignment.binding_name
                    )
                    intent = await ArtifactProcessingIntentRepository().load(
                        connection, assignment.scope_id, assignment.binding_name
                    )
                    assert cursor is not None and cursor.cursor.sequence == 1
                    assert intent is not None and intent.handled_generation == assignment.claimed_request_generation
                    assert await connection.scalar(select(func.count()).select_from(ACCESS_OWNERS_TABLE)) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("family", ["memory", "experience", "profile"])
def test_denied_scope_preserves_request_and_source_progress(tmp_path, family):
    async def scenario():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'denied.db'}"))
        async with _open_sqlite(config, tables=(*BUILTIN_TABLES, *ACCESS_TABLES)) as profile:
            contexts, assignment = await prepare(profile, family)
            async with open_worker_security(security_spec(allowed=False), profile.database) as security:
                with pytest.raises(AccessDeniedError):
                    await process_family_invocation(contexts, assignment, config=config, security=security)
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, assignment.scope_id, assignment.binding_name)
                intent = await ArtifactProcessingIntentRepository().load(
                    connection, assignment.scope_id, assignment.binding_name
                )
                assert cursor is None
                assert intent is not None and intent.handled_generation == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("family", ["memory", "experience"])
def test_worker_records_existing_model_usage_purposes_and_replay_does_not_infer(tmp_path, monkeypatch, family):
    class Generator:
        async def generate(self, _value):
            return GenerationResult(output=None, usage=InferenceUsage(requests=1, input_tokens=3, output_tokens=2))

    pipeline = MemoryPipeline if family == "memory" else ExperiencePipeline
    method = "generate" if family == "memory" else "incubate"
    original = getattr(pipeline, method)

    async def generated(self, value):
        await UsageReportingStructuredGenerator(Generator()).generate(None)
        return await original(self, value)

    monkeypatch.setattr(pipeline, method, generated)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'usage.db'}"),
            # Purpose and replay assertions need persisted counts; recorder tests cover short-budget drops.
            runtime=RuntimeConfig(model_usage_write_timeout_seconds=5.0, model_usage_flush_timeout_seconds=10.0),
        )
        async with _open_sqlite(config, tables=BUILTIN_TABLES) as profile:
            contexts, assignment = await prepare(profile, family, runtime=config.runtime)
            await process_family_invocation(contexts, assignment, config=config)
            await process_family_invocation(contexts, assignment, config=config)
            async with profile.database.transaction() as connection:
                row = (await connection.execute(select(MODEL_USAGE_DAILY_TABLE))).mappings().one()
                assert row["scope_id"] == assignment.scope_id
                assert row["purpose"] == ("memory_extraction" if family == "memory" else "experience_generation")
                assert row["operation"] == "generation"
                assert row["requests"] == 1

    asyncio.run(scenario())


def test_sdk_memory_worker_with_parent_schema_commits_formal_local_ownership(tmp_path):
    async def scenario():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'sdk-worker.db'}"))
        async with open_builtin_contexts(config, candidate_pipeline=atomic_memory_pipeline(MemoryPipeline())) as parent:
            _, assignment = await prepare(parent, "memory")
        async with open_builtin_contexts(
            config,
            candidate_pipeline=atomic_memory_pipeline(MemoryPipeline()),
            _topic_memory_worker=True,
        ) as contexts:
            outcome = await process_family_invocation(contexts, assignment, config=config)
            assert outcome.outcome == ArtifactProcessingWorkerOutcome.SUCCEEDED
            replay = await process_family_invocation(contexts, assignment, config=config)
            assert replay.outcome == ArtifactProcessingWorkerOutcome.SUCCEEDED
            entries = (await contexts.atomic_memory.for_scope(assignment.scope_id).list()).items
            assert len(entries) == 1
            assert entries[0].artifact.content.text == "Run the configuration tests."
            async with contexts.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, assignment.scope_id, assignment.binding_name)
                intent = await ArtifactProcessingIntentRepository().load(
                    connection, assignment.scope_id, assignment.binding_name
                )
                assert cursor is not None and cursor.cursor.sequence == 1
                assert intent is not None and intent.handled_generation == assignment.claimed_request_generation
                assert (await connection.execute(select(ACCESS_OWNERS_TABLE))).first() is None

    asyncio.run(scenario())


def test_completed_memory_generation_does_not_consume_new_input_and_new_trigger_remains(tmp_path):
    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'replay.db'}"),
            runtime=RuntimeConfig(source_window_limit=1),
        )
        async with _open_sqlite(config, tables=BUILTIN_TABLES) as profile:
            contexts, assignment = await prepare(profile, "memory")
            await contexts.records.create_source(assignment.scope_id, "content", "Second input.")
            await process_family_invocation(contexts, assignment, config=config)
            await process_family_invocation(contexts, assignment, config=config)
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, assignment.scope_id, assignment.binding_name)
                intent = await ArtifactProcessingIntentRepository().load(
                    connection, assignment.scope_id, assignment.binding_name
                )
                assert cursor is not None and cursor.cursor.sequence == 1
                assert intent is not None and intent.dirty_generation > intent.clean_generation
                request = await ArtifactProcessingIntentRepository().request(
                    connection, assignment.scope_id, assignment.binding_name
                )
                await claim_intent(connection, assignment.scope_id, assignment.binding_name, assignment.worker_id)
            await process_family_invocation(
                contexts, replace(assignment, claimed_request_generation=request.requested_generation), config=config
            )
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, assignment.scope_id, assignment.binding_name)
                assert cursor is not None and cursor.cursor.sequence == 2

    asyncio.run(scenario())


def test_profile_candidate_success_and_pending_noop_never_advance_review_cursor(tmp_path):
    async def scenario():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'profile.db'}"))
        async with _open_sqlite(config, tables=BUILTIN_TABLES) as profile:
            contexts, assignment = await prepare(profile, "profile")
            policy = await contexts.profiles.get_policy(assignment.scope_id)
            await contexts.profiles.put_policy(
                assignment.scope_id,
                generation_enabled=True,
                activation_mode="review_required",
                expected_version=policy.version,
            )
            assert (await process_family_invocation(contexts, assignment, config=config)).outcome == "succeeded"
            pending = (await contexts.profiles.get_policy(assignment.scope_id)).pending_candidate_id
            assert pending is not None
            async with profile.database.transaction() as connection:
                request = await ArtifactProcessingIntentRepository().request(
                    connection, assignment.scope_id, assignment.binding_name
                )
                await claim_intent(connection, assignment.scope_id, assignment.binding_name, assignment.worker_id)
            successor = replace(assignment, claimed_request_generation=request.requested_generation)
            assert (await process_family_invocation(contexts, successor, config=config)).outcome == "succeeded"
            assert (await contexts.profiles.get_policy(assignment.scope_id)).pending_candidate_id == pending
            async with profile.database.transaction() as connection:
                assert (
                    await SourceCursorRepository().load(connection, assignment.scope_id, assignment.binding_name)
                    is None
                )
                intent = await ArtifactProcessingIntentRepository().load(
                    connection, assignment.scope_id, assignment.binding_name
                )
                assert intent is not None and intent.handled_generation == successor.claimed_request_generation
                assert intent.dirty_generation > intent.clean_generation

    asyncio.run(scenario())


@pytest.mark.parametrize("family", ["memory", "experience", "profile"])
def test_spawned_family_restores_trusted_identity_and_persists_noop_ack(tmp_path, family):
    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'spawn.db'}"),
            inference=InferenceConfig(generation_model="test"),
        )
        async with open_builtin_contexts(config):
            pass
        async with _open_sqlite(config, tables=(*BUILTIN_TABLES, *ACCESS_TABLES)) as profile:
            async with profile.database.transaction() as connection:
                await bootstrap_processing_schema(connection, canonical_processing_manifest(config))
            _, assignment = await prepare(profile, family)
            async with profile.database.transaction() as connection:
                await SourceCursorRepository().save(
                    connection,
                    assignment.scope_id,
                    assignment.binding_name,
                    SourceCursor(sequence=1),
                    expected_generation=None,
                )
            spec = FamilyWorkerSpec(config=config, worker_security=security_spec())
            launcher = SpawnArtifactProcessingWorkerLauncher(partial(run_family_worker, spec))
            worker = await launcher.start(assignment)
            try:
                result = await asyncio.wait_for(worker.wait(), timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
                assert result.outcome == "succeeded"
                assert result.noop is True
            finally:
                await worker.terminate()
            async with profile.database.transaction() as connection:
                intent = await ArtifactProcessingIntentRepository().load(
                    connection, assignment.scope_id, assignment.binding_name
                )
                assert intent is not None and intent.handled_generation == assignment.claimed_request_generation
                assert intent.clean_generation == intent.dirty_generation

    asyncio.run(scenario())


def test_profile_worker_rejects_a_different_vector_profile_without_opening_embedding_provider(tmp_path):
    class Embedding:
        profile = EmbeddingProfile(
            profile_id="original", model="openai:test-embedding", dimension=2, distance="l2", normalization="unit"
        )

        async def embed(self, _texts):
            pytest.fail("Profile worker does not embed")

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'vector-profile.db'}"),
            # No provider for this identifier. The worker must validate the
            # stored vector profile without constructing an embedding client.
            inference=InferenceConfig(
                generation_model="test",
                embedding_model="unconfigured:test-embedding",
                embedding_profile_id="different",
                embedding_dimension=2,
            ),
        )
        async with open_builtin_contexts(config, embedding_model=Embedding()):
            pass
        async with _open_sqlite(config, tables=BUILTIN_TABLES) as profile:
            _, assignment = await prepare(profile, "profile")
            with pytest.raises(TopicMemoryCapabilityError, match="database requires hybrid"):
                await _run_family_worker(FamilyWorkerSpec(config=config), assignment)
            async with profile.database.transaction() as connection:
                intent = await ArtifactProcessingIntentRepository().load(
                    connection, assignment.scope_id, assignment.binding_name
                )
                assert intent is not None and intent.handled_generation == 0

    asyncio.run(scenario())


def test_spawned_memory_worker_reconstructs_configured_write_gate(monkeypatch, tmp_path):
    from contextlib import asynccontextmanager

    from powercontext.builtin.runtime import composition, family_processing
    from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkerCompletion

    captured: dict[str, object] = {}

    async def fake_generation_pipelines(*_args, **_kwargs):
        return (None, MemoryPipeline(), None, None, None, None, None, _FakeDecisionModel(), None, None, None)

    async def fake_embedding_models(*_args, **_kwargs):
        return object(), None

    def fake_usage_reporting_embedding_model(value):
        return value

    def fake_prompt_registry(*_args, **_kwargs):
        return object()

    @asynccontextmanager
    async def fake_open_builtin_contexts(config, **kwargs):
        captured.update(kwargs)
        async with _open_sqlite(config, tables=BUILTIN_TABLES) as profile:
            yield RelationalContexts(database=profile.database)

    async def fake_process_family_invocation(
        contexts, assignment, *, config, security=None, dream_generator=None, **_kwargs
    ):
        assert contexts is not None
        assert assignment.artifact_family == "memory"
        assert config.runtime.memory_write_gate_enabled is True
        assert security is None
        assert dream_generator is None
        return ArtifactProcessingWorkerCompletion()

    monkeypatch.setattr(composition, "_generation_pipelines", fake_generation_pipelines)
    monkeypatch.setattr(composition, "_embedding_models", fake_embedding_models)
    monkeypatch.setattr(composition, "_usage_reporting_embedding_model", fake_usage_reporting_embedding_model)
    monkeypatch.setattr(composition, "_prompt_registry", fake_prompt_registry)
    monkeypatch.setattr(composition, "open_builtin_contexts", fake_open_builtin_contexts)
    monkeypatch.setattr(family_processing, "process_family_invocation", fake_process_family_invocation)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker-gate.db'}"),
            runtime=RuntimeConfig(memory_write_gate_enabled=True),
        )
        assignment = ArtifactProcessingWorkAssignment(
            binding_name=FAMILY_BINDINGS["memory"],
            scope_id="scope-a",
            artifact_family="memory",
            claimed_request_generation=1,
            worker_id="worker-1",
        )

        result = await family_processing._run_family_worker(FamilyWorkerSpec(config=config), assignment)

        assert result.outcome == ArtifactProcessingWorkerOutcome.SUCCEEDED
        assert captured["decision_model"] is not None
        assert captured["memory_write_gate"] is not None

    asyncio.run(scenario())


def test_memory_worker_completion_preserves_hold_details(tmp_path):
    async def scenario():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'held-worker.db'}"))
        async with _open_sqlite(config, tables=BUILTIN_TABLES) as profile:
            _, assignment = await prepare(profile, "memory")
            result = await _process_family_invocation(
                _HeldMemoryContexts(database=profile.database),
                assignment,
                config=config,
                security=None,
                dream_generator=None,
            )

        assert result.outcome == ArtifactProcessingWorkerOutcome.SUCCEEDED
        assert result.held_count == 1
        assert result.hold_codes == ("evidence_limit_exceeded",)

    asyncio.run(scenario())


def test_invocation_without_the_claim_cannot_commit(tmp_path):
    async def scenario():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'lost-claim.db'}"))
        async with _open_sqlite(config, tables=BUILTIN_TABLES) as profile:
            contexts, assignment = await prepare(profile, "memory")
            # Another invocation took the row over; this one still runs with its old identity.
            replaced = replace(assignment, worker_id="worker-0")
            result = await process_family_invocation(contexts, replaced, config=config)
            assert result.outcome == ArtifactProcessingWorkerOutcome.LEADERSHIP_LOST
            async with profile.database.transaction() as connection:
                assert (
                    await SourceCursorRepository().load(connection, assignment.scope_id, assignment.binding_name)
                    is None
                )
                intent = await ArtifactProcessingIntentRepository().load(
                    connection, assignment.scope_id, assignment.binding_name
                )
                assert intent is not None and intent.handled_generation == 0

    asyncio.run(scenario())


def test_dream_admitted_during_worker_execution_preserves_failure_backoff(tmp_path):
    from powercontext.builtin.dream.models import CreateDreamRunRequest
    from powercontext.builtin.persistence.processing_intents import FailureReport
    from powercontext.builtin.runtime.artifact_processing import ArtifactProcessingBinding, ArtifactProcessingSupervisor
    from powercontext.builtin.runtime.processing_schedule import next_attempt_at
    from tests.builtin.runtime.test_processing_scheduler import _Launcher, _ObservedIntents, _wait

    async def fail(_assignment):
        raise RuntimeError("worker-failed")

    async def scenario():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'dream-failure.db'}"))
        async with _open_sqlite(config, tables=BUILTIN_TABLES) as profile:
            contexts, assignment = await prepare(profile, "memory")
            await process_family_invocation(contexts, assignment, config=config)
            target = (await contexts.atomic_memory.for_scope(assignment.scope_id).list()).items[0].ref
            intents = _ObservedIntents()
            async with profile.database.transaction() as connection:
                await intents.request(connection, assignment.scope_id, assignment.binding_name)
            gate = asyncio.Event()
            launcher = _Launcher(profile.database, gates={assignment.scope_id: gate}, on_work=fail)
            binding = ArtifactProcessingBinding(assignment.binding_name, "memory", launcher, max_workers=1)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(binding,),
                intents=intents,
                lease_mode="single-process",
                scan_interval_seconds=0.01,
                pop_interval_seconds=0.01,
                retry_base_seconds=3600,
                retry_cap_seconds=3600,
            ) as supervisor:
                await _wait(lambda: len(launcher.assignments) == 1)
                work = launcher.assignments[0]
                service = contexts.dream(
                    ProfileGenerator(),
                    budget=config.runtime.dream_budget,
                    max_pending_per_scope=32,
                    operations=("revise_memory",),
                )
                run = await service.create(
                    assignment.scope_id,
                    "runtime",
                    CreateDreamRunRequest(
                        operation="revise_memory", target=target, artifacts=(target,), idempotency_key="during-worker"
                    ),
                )
                assert not run.terminal
                gate.set()
                await _wait(lambda: supervisor.family_status["memory"]["failed"] == 1)
                await intents.more_request_scans()
                async with profile.database.transaction() as connection:
                    row = await intents.schedule(connection, assignment.scope_id, assignment.binding_name)
                assert row is not None and isinstance(row.report, FailureReport)
                assert row.report.failures == 1
                assert row.report.request_generation == work.claimed_request_generation
                assert row.claim_token is row.claim_expires_at is None
                assert row.requested_generation > row.report.request_generation
                assert next_attempt_at(row.report, assignment.scope_id) > row.report.failed_at
                assert len(launcher.assignments) == 1
                assert supervisor.family_status["memory"]["retry_wait"] == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("source_blocked", [False, True])
def test_memory_dream_fairness_after_restart_only_yields_to_runnable_sources(tmp_path, source_blocked):
    from sqlalchemy import update

    from powercontext.builtin.dream.models import CreateDreamRunRequest, DreamPlan
    from powercontext.builtin.persistence.dream import DreamRepository
    from powercontext.builtin.persistence.memory_recovery import current_memory_block
    from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_INTENTS_TABLE
    from powercontext.builtin.runtime.atomic_memory_recovery import atomic_memory_processing_block
    from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingBlockedError

    class NoChangeGenerator:
        config_id = "memory-fairness-test"

        async def generate(self, value):
            return GenerationResult(output=DreamPlan(outcome="no_change", reason="No supported change."))

    async def scenario():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'memory-fairness.db'}"))
        intents = ArtifactProcessingIntentRepository()
        generator = NoChangeGenerator()
        async with _open_sqlite(config, tables=BUILTIN_TABLES) as profile:
            contexts, assignment = await prepare(profile, "memory")
            await process_family_invocation(contexts, assignment, config=config)
            target = (await contexts.atomic_memory.for_scope(assignment.scope_id).list()).items[0].ref
            await contexts.records.create_source(
                assignment.scope_id, "content", "New evidence. " * (1000 if source_blocked else 1)
            )
            if source_blocked:
                contexts.atomic_memory_processor.config = replace(
                    contexts.atomic_memory_processor.config, input_tokens_limit=4000
                )
                with pytest.raises(ArtifactProcessingBlockedError):
                    await contexts.process_memory(assignment.scope_id, 1)
            async with profile.database.transaction() as connection:
                block = await current_memory_block(connection, assignment.scope_id, assignment.binding_name)
                await intents.mark_dirty(connection, assignment.scope_id, assignment.binding_name)
                await claim_intent(connection, assignment.scope_id, assignment.binding_name, assignment.worker_id)
                await connection.execute(
                    update(ARTIFACT_PROCESSING_INTENTS_TABLE)
                    .where(
                        ARTIFACT_PROCESSING_INTENTS_TABLE.c.scope_id == assignment.scope_id,
                        ARTIFACT_PROCESSING_INTENTS_TABLE.c.binding_name == assignment.binding_name,
                    )
                    .values(consecutive_dream_attempts=4)
                )
            service = contexts.dream(
                generator, budget=config.runtime.dream_budget, max_pending_per_scope=32, operations=("revise_memory",)
            )
            run = await service.create(
                assignment.scope_id,
                "runtime",
                CreateDreamRunRequest(
                    operation="revise_memory", target=target, artifacts=(target,), idempotency_key="memory-fairness"
                ),
            )

        # Reopen storage and reconstruct the Worker with a budget that fits the
        # Source. A retained block still requires explicit recovery after restart.
        async with _open_sqlite(config, tables=BUILTIN_TABLES) as profile:
            contexts = RelationalContexts(
                database=profile.database, candidate_pipeline=atomic_memory_pipeline(MemoryPipeline())
            )
            async with profile.database.transaction() as connection:
                assert (
                    await atomic_memory_processing_block(
                        connection, assignment.scope_id, assignment.binding_name, dream_enabled=True
                    )
                    is None
                )
                intent = await intents.load(connection, assignment.scope_id, assignment.binding_name)
            assert intent is not None and intent.dirty_generation > intent.clean_generation
            work = replace(assignment, claimed_request_generation=intent.requested_generation)
            await process_family_invocation(contexts, work, config=config, dream_generator=generator)
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, work.scope_id, work.binding_name)
                completed = (await DreamRepository().get(connection, work.scope_id, run.run_id)).run
                after = await intents.load(connection, work.scope_id, work.binding_name)
                assert await current_memory_block(connection, work.scope_id, work.binding_name) == block
            assert cursor is not None and cursor.cursor.sequence == (1 if source_blocked else 2)
            assert after is not None and after.handled_generation == work.claimed_request_generation
            if source_blocked:
                assert block is not None and completed.outcome == "no_change" and completed.terminal
            else:
                # Runnable Source work retains its fairness turn before Dream.
                assert block is None and not completed.terminal
                async with profile.database.transaction() as connection:
                    await claim_intent(connection, work.scope_id, work.binding_name, work.worker_id)
                await process_family_invocation(
                    contexts,
                    replace(work, claimed_request_generation=after.requested_generation),
                    config=config,
                    dream_generator=generator,
                )
                async with profile.database.transaction() as connection:
                    assert (await DreamRepository().get(connection, work.scope_id, run.run_id)).run.terminal

    asyncio.run(scenario())


def test_dream_yields_to_source_after_four_attempts_across_worker_instances(tmp_path):
    from powercontext.builtin.dream.models import CreateDreamRunRequest, DreamPlan
    from powercontext.builtin.persistence.dream import DreamRepository

    class NoChangeGenerator:
        config_id = "fairness-test"
        calls = 0

        async def generate(self, value):
            self.calls += 1
            return GenerationResult(
                output=DreamPlan(outcome="no_change", reason="No supported change."),
                usage=InferenceUsage(requests=1),
            )

    async def scenario():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'fairness.db'}"))
        intents = ArtifactProcessingIntentRepository()
        generator = NoChangeGenerator()
        async with _open_sqlite(config, tables=BUILTIN_TABLES) as profile:
            contexts, assignment = await prepare(profile, "profile")
            await process_family_invocation(contexts, assignment, config=config)
            async with profile.database.transaction() as connection:
                target = await contexts.profiles.latest(connection, assignment.scope_id)
            assert target is not None
            source = await contexts.records.create_source(assignment.scope_id, "content", "Verify the new setting.")
            service = contexts.dream(
                generator,
                budget=config.runtime.dream_budget,
                max_pending_per_scope=32,
                operations=("revise_profile",),
            )
            runs = []
            for index in range(5):
                runs.append(
                    await service.create(
                        assignment.scope_id,
                        "runtime",
                        CreateDreamRunRequest(
                            operation="revise_profile",
                            target=target.as_ref(),
                            artifacts=(target.as_ref(),),
                            sources=(SourceRef(source_type="content", source_id=source.source_id),),
                            idempotency_key=f"fair-{index}",
                        ),
                    )
                )
            for index in range(6):
                # Every invocation uses a fresh worker/service instance.
                contexts = RelationalContexts(database=profile.database)
                contexts.profiles.generator = ProfileGenerator()
                async with profile.database.transaction() as connection:
                    intent = await intents.load(connection, assignment.scope_id, assignment.binding_name)
                    await claim_intent(connection, assignment.scope_id, assignment.binding_name, assignment.worker_id)
                assert intent is not None and intent.requested_generation > intent.handled_generation
                work = replace(assignment, claimed_request_generation=intent.requested_generation)
                await process_family_invocation(contexts, work, config=config, dream_generator=generator)
                async with profile.database.transaction() as connection:
                    cursor = await SourceCursorRepository().load(connection, work.scope_id, work.binding_name)
                assert cursor is not None and cursor.cursor.sequence == (1 if index < 4 else 2)
                if index == 4:
                    assert generator.calls == 4
            async with profile.database.transaction() as connection:
                for run in runs:
                    assert (await DreamRepository().get(connection, assignment.scope_id, run.run_id)).run.terminal

    asyncio.run(scenario())
