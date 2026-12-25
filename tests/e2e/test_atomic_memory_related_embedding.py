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

"""Related recall preserves identities across query embedding and fallback paths."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx2
import pytest

from powercontext.artifacts.search import ArtifactSearchExecutionContext
from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryCandidate,
    AtomicMemoryEvidence,
    AtomicMemoryExtractionOutput,
    AtomicMemoryGenerationPipeline,
)
from powercontext.builtin.artifacts.atomic_memory.reconciliation import (
    AtomicMemoryArtifactEvidence,
    AtomicMemoryReconciliationContent,
    AtomicMemoryReconciliationInput,
    AtomicMemoryReconciliationOutput,
)
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.authz import (
    AccessAction,
    AccessAuditContext,
    AccessBinding,
    AccessBindingState,
    AccessControlService,
    AccessDecision,
    AccessDeniedError,
    AccessRole,
    AccessUnavailableError,
    BuiltinAuthorizationProvider,
    PrincipalRef,
    ResourceRef,
)
from powercontext.builtin.authz.casbin import CasbinAuthorizationProvider
from powercontext.builtin.authz.repository import RelationalAccessRepository
from powercontext.builtin.inference import (
    EmbeddingResult,
    GenerationResult,
    InferenceBudgetExceededError,
    InferenceTimeoutError,
    InferenceUnavailableError,
    character_token_estimator,
)
from powercontext.builtin.inference.minimax import MiniMaxEmbeddingModel
from powercontext.builtin.persistence.atomic_memory_index import AtomicMemoryIndexError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime import BuiltinConfig, RuntimeConfig, open_builtin_contexts
from tests.e2e.atomic_memory_migration_backend import MigrationBackend
from tests.e2e.dream_support import memory_source_text

PROFILE = EmbeddingProfile(
    profile_id="related-query-test",
    model="embo-01",
    dimension=3,
    distance="l2",
    normalization="unit",
)
ORIGINAL = "Prefer the database deployment plan."
EQUIVALENT = "Choose the existing rollout strategy."


class _Extractor:
    async def generate(self, request):
        return GenerationResult(
            output=AtomicMemoryExtractionOutput(
                candidates=tuple(
                    AtomicMemoryCandidate(
                        kind="fact",
                        text=text,
                        evidence_ids=(evidence.evidence_id,),
                        description="Fixture memory summary",
                    )
                    for evidence in request.evidence
                    if (text := memory_source_text(evidence)) is not None
                )
            )
        )


class _Reconciler:
    def __init__(self, *, revise=False):
        self.revise = revise

    async def generate(self, request):
        compared = tuple(item.item_id for item in request.related)
        if request.related and not self.revise:
            output = AtomicMemoryReconciliationOutput(
                action="noop",
                compared_ids=compared,
                target_ids=(request.related[0].item_id,),
                reason="The recalled identity already expresses this preference.",
            )
        else:
            output = AtomicMemoryReconciliationOutput(
                action="revise" if request.related else "create",
                compared_ids=compared,
                target_ids=(request.related[0].item_id,) if request.related else (),
                content=AtomicMemoryReconciliationContent(
                    kind="fact", text=request.proposal.text, description="Fixture memory summary"
                ),
                evidence_ids=request.proposal.evidence_ids,
                reason="Retain the preference and its supplied Source evidence.",
            )
        return GenerationResult(output=output)


def _pipeline(*, revise=False):
    return AtomicMemoryGenerationPipeline(
        extractor=_Extractor(), reconciler=_Reconciler(revise=revise), estimator=character_token_estimator()
    )


def _config(tmp_path, *, fallback=False):
    return BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'related.db'}"),
        runtime=RuntimeConfig(
            atomic_memory_related_mode="vector",
            atomic_memory_related_max_distance=0.1,
            atomic_memory_related_fts_fallback=fallback,
        ),
    )


def _minimax(client):
    return MiniMaxEmbeddingModel(
        base_url="https://api.minimaxi.com/v1", model="embo-01", profile=PROFILE, http_client=client
    )


class _SymmetricEmbedding:
    profile = PROFILE

    async def embed(self, texts, /):
        return EmbeddingResult(vectors=tuple((1.0, 0.0, 0.0) for _ in texts))


class _NumberedEmbedding:
    """Order fixture memories by the number each text carries."""

    profile = PROFILE

    async def embed(self, texts, /):
        vectors = []
        for text in texts:
            number = int(re.findall(r"\d+", text)[-1])
            angle = number * 0.01
            vectors.append((math.cos(angle), math.sin(angle), 0.0))
        return EmbeddingResult(vectors=tuple(vectors))


class _ConfiguredArtifactProvider:
    def __init__(self, repository):
        self.builtin = BuiltinAuthorizationProvider(repository)
        self.denied = None
        self.denied_ids: set[str] = set()
        self.unavailable = None

    async def check(self, request, /):
        requirement = (request.action, request.resource)
        if requirement == self.unavailable:
            raise AccessUnavailableError("configured_artifact_authority_unavailable")
        decision = await self.builtin.check(request)
        identity = request.resource.identity
        if (
            identity is not None
            and identity.artifact_id in self.denied_ids
            and request.action in {AccessAction.ARTIFACT_READ, AccessAction.ARTIFACT_WRITE}
        ):
            return AccessDecision(False, "configured-artifact-denial", decision.policy_revision)
        if requirement == self.denied:
            return AccessDecision(False, "configured-artifact-denial", decision.policy_revision)
        return decision

    async def check_batch(self, requests, /):
        return tuple([await self.check(request) for request in requests])

    async def resolve_resource_filter(self, request, /):
        return await self.builtin.resolve_resource_filter(request)


class _RecordingCreateReconciler:
    def __init__(self):
        self.inputs: list[AtomicMemoryReconciliationInput] = []

    async def generate(self, request):
        self.inputs.append(request)
        return GenerationResult(
            output=AtomicMemoryReconciliationOutput(
                action="create",
                compared_ids=tuple(item.item_id for item in request.related),
                content=AtomicMemoryReconciliationContent(
                    kind="fact", text=request.proposal.text, description="Fixture memory summary"
                ),
                evidence_ids=request.proposal.evidence_ids,
                reason="Retain the independent Source fact after comparing the permitted owned memories.",
            )
        )


async def _list_memories(memory):
    items = []
    cursor = None
    while True:
        page = await memory.list(limit=100, cursor=cursor)
        items.extend(page.items)
        if page.next_cursor is None:
            return tuple(items)
        cursor = page.next_cursor


async def _configured_flush_context(contexts, principal, binding_id="related-contributor", *, expires_at=None):
    repository = RelationalAccessRepository(contexts.database)
    await repository.create_binding(
        AccessBinding(
            binding_id=binding_id,
            subject=principal,
            resource=ResourceRef.scope("project"),
            role=AccessRole.SCOPE_CONTRIBUTOR,
            granted_by=principal,
            reason="Fixture Scope contribution authority",
            created_at=datetime.now(UTC),
            expires_at=expires_at,
            state=AccessBindingState.ACTIVE,
            version=1,
            policy_revision="pending",
            idempotency_key=binding_id,
        )
    )
    provider = _ConfiguredArtifactProvider(repository)
    access = AccessControlService(provider, relationships=repository, audit=repository)
    return (
        ArtifactSearchExecutionContext(
            principal=principal,
            access=access,
            audit=AccessAuditContext(transport="background", operation="related-source-flush"),
        ),
        provider,
    )


def test_atomic_bulk_result_read_checks_each_resource(tmp_path):
    async def scenario():
        async with open_builtin_contexts(_config(tmp_path)) as contexts:
            await contexts.get("project")
            principal = PrincipalRef(type="user", id="owner")
            execution, custom_provider = await _configured_flush_context(contexts, principal)
            created = await contexts.records.create_atomic_memories(
                "project",
                tuple({"kind": "fact", "text": f"Authorized result {index}"} for index in range(3)),
                execution_context=execution,
            )
            ids = tuple(item.artifact_id for item in created)
            memory = contexts.atomic_memory.for_scope("project")
            records = await memory.get_many(ids, context=execution)
            assert tuple(record.artifact.artifact_id for record in records) == ids
            requested = (ids[2], ids[0], ids[2], ids[1])
            reordered = await memory.get_many(requested, context=execution)
            assert tuple(record.artifact.artifact_id for record in reordered) == requested
            custom_provider.denied = (
                AccessAction.ARTIFACT_READ,
                ResourceRef.artifact("project", family="atomic-memory", artifact_id=ids[1]),
            )
            with pytest.raises(AccessDeniedError):
                await memory.get_many(ids, context=execution)

    asyncio.run(scenario())


@pytest.mark.parametrize("provider_type", [BuiltinAuthorizationProvider, CasbinAuthorizationProvider])
@pytest.mark.parametrize("loss_of_access", ["revoked", "expired"])
def test_flush_rejects_publication_after_policy_change(
    migration_backend: MigrationBackend, provider_type, loss_of_access
):
    async def scenario():
        principal = PrincipalRef(type="user", id="owner")
        repository = None
        now = datetime.now(UTC)

        class RevokingReconciler(_RecordingCreateReconciler):
            async def generate(self, request):
                nonlocal now
                result = await super().generate(request)
                if len(self.inputs) == 1 and loss_of_access == "expired":
                    now += timedelta(seconds=2)
                elif len(self.inputs) == 1:
                    assert repository is not None
                    await repository.revoke_binding(
                        "related-contributor",
                        expected_version=1,
                        idempotency_key="revoke-during-comparison",
                        revoked_at=datetime.now(UTC),
                        revoked_by=principal,
                    )
                return result

        reconciler = RevokingReconciler()
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_Extractor(), reconciler=reconciler, estimator=character_token_estimator()
        )
        async with open_builtin_contexts(
            BuiltinConfig(database=migration_backend.config, runtime=_config(migration_backend.directory).runtime),
            embedding_model=_SymmetricEmbedding(),
            candidate_pipeline=pipeline,
        ) as contexts:
            context = await contexts.get("project")
            execution, _ = await _configured_flush_context(
                contexts, principal, expires_at=now + timedelta(seconds=1) if loss_of_access == "expired" else None
            )
            repository = RelationalAccessRepository(contexts.database)
            execution = replace(
                execution,
                access=AccessControlService(
                    provider_type(repository, clock=lambda: now), relationships=repository, audit=repository
                ),
            )
            await contexts.records.create_atomic_memories(
                "project",
                tuple({"kind": "fact", "text": f"Permitted rollout fact {number}."} for number in range(21)),
                execution_context=execution,
            )
            await context.triggers.flush(limit=100)
            reconciler.inputs.clear()
            before = (await context.triggers.cursor()).sequence
            await contexts.records.create_source("project", "content", EQUIVALENT)
            with pytest.raises(AccessDeniedError):
                await context.triggers.flush(limit=1, atomic_context=execution)
            assert reconciler.inputs
            assert (await context.triggers.cursor()).sequence == before

    asyncio.run(scenario())


def test_reconciliation_uses_current_source_attestation(tmp_path):
    async def scenario():
        changed = False

        class AttestingExtractor(_Extractor):
            async def generate(self, request):
                nonlocal changed
                result = await super().generate(request)
                if not changed:
                    changed = True
                    async with contexts.database.transaction() as connection:
                        stored = await contexts.repositories.sources.get(
                            connection, "project", request.evidence[0].source_ref
                        )
                        await contexts.repositories.sources.add(
                            connection, "project", stored.value.model_copy(update={"handoff_receipt": True})
                        )
                return result

        reconciler = _RecordingCreateReconciler()
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=AttestingExtractor(), reconciler=reconciler, estimator=character_token_estimator()
        )
        async with open_builtin_contexts(
            _config(tmp_path), embedding_model=_SymmetricEmbedding(), candidate_pipeline=pipeline
        ) as contexts:
            context = await contexts.get("project")
            await contexts.records.create_source("project", "content", ORIGINAL)
            await context.triggers.flush(limit=1)
            assert reconciler.inputs
            assert all(
                isinstance(evidence.source_metadata, dict) and evidence.source_metadata.get("handoff_receipt") is True
                for request in reconciler.inputs
                for evidence in request.evidence
                if isinstance(evidence, AtomicMemoryEvidence)
            )
            assert (await context.triggers.cursor()).sequence == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("provider_type", [BuiltinAuthorizationProvider, CasbinAuthorizationProvider])
def test_overlapping_candidates_reuse_recall_decisions_and_recheck_dependencies(tmp_path, provider_type):
    async def scenario():
        class CiteRecalledMemory(_RecordingCreateReconciler):
            async def generate(self, request):
                result = await super().generate(request)
                if request.proposal.text != candidates[-1]:
                    return result
                cited = tuple(
                    item.evidence_id for item in request.evidence if isinstance(item, AtomicMemoryArtifactEvidence)
                )
                output = result.output.model_copy(update={"evidence_ids": (*result.output.evidence_ids, *cited)})
                return result.model_copy(update={"output": output})

        candidates = tuple(f"{EQUIVALENT} Variant {index}." for index in range(3))
        reconciler = CiteRecalledMemory()
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_Extractor(), reconciler=reconciler, estimator=character_token_estimator()
        )
        async with open_builtin_contexts(
            _config(tmp_path), embedding_model=_SymmetricEmbedding(), candidate_pipeline=pipeline
        ) as contexts:
            context = await contexts.get("project")
            execution, _ = await _configured_flush_context(contexts, PrincipalRef(type="user", id="owner"))
            foreign, _ = await _configured_flush_context(
                contexts, PrincipalRef(type="user", id="foreign-owner"), "related-foreign-contributor"
            )
            (allowed,) = await contexts.records.create_atomic_memories(
                "project", ({"kind": "fact", "text": ORIGINAL},), execution_context=execution
            )
            (denied,) = await contexts.records.create_atomic_memories(
                "project", ({"kind": "fact", "text": "FOREIGN_OWNER_MATCH_SENTINEL"},), execution_context=foreign
            )
            await context.triggers.flush(limit=100)
            reconciler.inputs.clear()
            cursor = (await context.triggers.cursor()).sequence
            for candidate in candidates:
                await contexts.records.create_source("project", "content", candidate)

            repository = RelationalAccessRepository(contexts.database)
            execution = replace(
                execution,
                access=AccessControlService(provider_type(repository), relationships=repository, audit=repository),
                audit=AccessAuditContext(transport="background", operation="overlapping-candidate-flush"),
            )
            result = await context.triggers.flush(limit=len(candidates), atomic_context=execution)

            assert result.current_cursor == cursor + len(candidates)
            recalled_for = []
            for request in reconciler.inputs:
                origins = {read.ref.artifact_id for item in request.related for read in item.original_refs}
                if origins:
                    assert origins == {allowed.artifact_id}
                    recalled_for.append(request.proposal.text)
                assert "FOREIGN_OWNER_MATCH_SENTINEL" not in request.model_dump_json()
            assert tuple(recalled_for) == candidates
            for artifact, expected in (
                # Recall, three model basis checks, a commit dependency check and two lineage reads.
                (allowed, {(AccessAction.ARTIFACT_READ, True): 7, (AccessAction.ARTIFACT_WRITE, True): 5}),
                (denied, {(AccessAction.ARTIFACT_READ, True): 1, (AccessAction.ARTIFACT_WRITE, False): 1}),
            ):
                resource = ResourceRef.artifact("project", family="atomic-memory", artifact_id=artifact.artifact_id)
                events = await repository.list_audit(resource=resource)
                assert (
                    Counter(
                        (event.action, event.allowed)
                        for event in events
                        if event.operation == execution.audit.operation
                    )
                    == expected
                )

    asyncio.run(scenario())


@pytest.mark.parametrize("denied_action", [AccessAction.ARTIFACT_READ, AccessAction.ARTIFACT_WRITE])
def test_flush_rejects_revoked_memory_authority_without_publishing(tmp_path, denied_action):
    async def scenario():
        class RevokePending(_RecordingCreateReconciler):
            async def generate(self, request):
                result = await super().generate(request)
                if len(self.inputs) == 1:
                    compared = {read.ref.artifact_id for item in request.related for read in item.original_refs}
                    pending = next(item for item in owned if item.artifact_id not in compared)
                    provider.denied = (
                        denied_action,
                        ResourceRef.artifact("project", family="atomic-memory", artifact_id=pending.artifact_id),
                    )
                return result

        reconciler = RevokePending()
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_Extractor(), reconciler=reconciler, estimator=character_token_estimator()
        )
        async with open_builtin_contexts(
            _config(tmp_path), embedding_model=_SymmetricEmbedding(), candidate_pipeline=pipeline
        ) as contexts:
            context = await contexts.get("project")
            execution, provider = await _configured_flush_context(contexts, PrincipalRef(type="user", id="owner"))
            owned = await contexts.records.create_atomic_memories(
                "project",
                tuple({"kind": "fact", "text": f"Permitted rollout fact {number}."} for number in range(21)),
                execution_context=execution,
            )
            await context.triggers.flush(limit=100)
            before = (await context.triggers.cursor()).sequence
            await contexts.records.create_source("project", "content", EQUIVALENT)
            with pytest.raises(AccessDeniedError):
                await context.triggers.flush(limit=100, atomic_context=execution)
            assert reconciler.inputs
            assert (await context.triggers.cursor()).sequence == before
            assert len((await contexts.atomic_memory.for_scope("project").list(limit=100)).items) == len(owned)

    asyncio.run(scenario())


@pytest.mark.parametrize("denied_action", [AccessAction.ARTIFACT_READ, AccessAction.ARTIFACT_WRITE])
def test_source_flush_compares_all_permitted_owned_matches_with_a_custom_provider(tmp_path, denied_action):
    reconciler = _RecordingCreateReconciler()
    pipeline = AtomicMemoryGenerationPipeline(
        extractor=_Extractor(), reconciler=reconciler, estimator=character_token_estimator()
    )
    configured = _config(tmp_path)
    configured = configured.model_copy(
        update={"runtime": configured.runtime.model_copy(update={"atomic_memory_comparison_batch_size": 5})}
    )
    owner = PrincipalRef(type="user", id="related-owner")
    other = PrincipalRef(type="user", id="other-owner")

    async def scenario():
        async with open_builtin_contexts(
            configured, embedding_model=_SymmetricEmbedding(), candidate_pipeline=pipeline
        ) as contexts:
            context = await contexts.get("project")
            memory = contexts.atomic_memory.for_scope("project")
            execution, provider = await _configured_flush_context(contexts, owner)
            foreign, _ = await _configured_flush_context(contexts, other, "related-other-contributor")
            # Exceed both a comparison batch and ordinary search's default topK.
            owned = await contexts.records.create_atomic_memories(
                "project",
                tuple(
                    {
                        "kind": "fact",
                        "text": f"Permitted owned rollout fact {number}.",
                        "description": "Fixture memory summary",
                    }
                    for number in range(23)
                ),
                execution_context=execution,
            )
            (denied,) = await contexts.records.create_atomic_memories(
                "project",
                ({"kind": "fact", "text": "DENIED_OWNED_MATCH_SENTINEL", "description": "Fixture memory summary"},),
                execution_context=execution,
            )
            await contexts.records.create_atomic_memories(
                "project",
                ({"kind": "fact", "text": "FOREIGN_OWNER_MATCH_SENTINEL", "description": "Fixture memory summary"},),
                execution_context=foreign,
            )
            await context.triggers.flush(limit=100)
            before = (await memory.list(limit=100)).items
            cursor = (await context.triggers.cursor()).sequence
            provider.denied = (
                denied_action,
                ResourceRef.artifact("project", family="atomic-memory", artifact_id=denied.artifact_id),
            )
            await contexts.records.create_source("project", "content", EQUIVALENT)

            result = await context.triggers.flush(limit=1, atomic_context=execution)

            assert (result.previous_cursor, result.current_cursor) == (cursor, cursor + 1)
            compared = {
                original.ref.artifact_id
                for request in reconciler.inputs
                for item in request.related
                for original in item.original_refs
            }
            assert compared == {item.artifact_id for item in owned}
            projected = "\n".join(request.model_dump_json() for request in reconciler.inputs)
            assert "DENIED_OWNED_MATCH_SENTINEL" not in projected
            assert "FOREIGN_OWNER_MATCH_SENTINEL" not in projected
            after = {item.ref.artifact_id: item for item in (await memory.list(limit=100)).items}
            for original in before:
                assert after.pop(original.ref.artifact_id) == original
            (created,) = after.values()
            assert created.artifact.content.text == EQUIVALENT
            ownership = await execution.access.artifact_owner(
                ResourceRef.artifact("project", family="atomic-memory", artifact_id=created.ref.artifact_id)
            )
            assert ownership is not None and ownership.owner == owner

    asyncio.run(scenario())


@pytest.mark.parametrize("unavailable_action", [AccessAction.ARTIFACT_READ, AccessAction.ARTIFACT_WRITE])
def test_source_flush_propagates_custom_artifact_authority_unavailable_without_advancing_cursor(
    tmp_path, unavailable_action
):
    reconciler = _RecordingCreateReconciler()
    pipeline = AtomicMemoryGenerationPipeline(
        extractor=_Extractor(), reconciler=reconciler, estimator=character_token_estimator()
    )
    owner = PrincipalRef(type="user", id="related-owner")

    async def scenario():
        async with open_builtin_contexts(
            _config(tmp_path), embedding_model=_SymmetricEmbedding(), candidate_pipeline=pipeline
        ) as contexts:
            context = await contexts.get("project")
            memory = contexts.atomic_memory.for_scope("project")
            execution, provider = await _configured_flush_context(contexts, owner)
            (original,) = await contexts.records.create_atomic_memories(
                "project",
                ({"kind": "fact", "text": ORIGINAL, "description": "Fixture memory summary"},),
                execution_context=execution,
            )
            await context.triggers.flush(limit=100)
            before = (await memory.list()).items
            cursor = (await context.triggers.cursor()).sequence
            provider.unavailable = (
                unavailable_action,
                ResourceRef.artifact("project", family="atomic-memory", artifact_id=original.artifact_id),
            )
            await contexts.records.create_source("project", "content", EQUIVALENT)

            with pytest.raises(AccessUnavailableError) as failure:
                await context.triggers.flush(limit=1, atomic_context=execution)

            assert failure.value.code == "configured_artifact_authority_unavailable"
            assert (await context.triggers.cursor()).sequence == cursor
            assert (await memory.list()).items == before
            assert not reconciler.inputs

            provider.unavailable = None
            assert (await context.triggers.flush(limit=1, atomic_context=execution)).current_cursor == cursor + 1
            assert {
                read.ref.artifact_id
                for request in reconciler.inputs
                for item in request.related
                for read in item.original_refs
            } == {original.artifact_id}

    asyncio.run(scenario())


def test_source_flush_uses_minimax_query_vectors_to_recall_the_prior_identity(tmp_path):
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        vectors = [
            [1.0, 0.0, 0.0] if body["type"] == "query" or ORIGINAL in text else [0.0, 1.0, 0.0]
            for text in body["texts"]
        ]
        return httpx2.Response(
            200, json={"vectors": vectors, "total_tokens": len(vectors), "base_resp": {"status_code": 0}}
        )

    async def scenario():
        async with (
            httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client,
            open_builtin_contexts(
                _config(tmp_path), embedding_model=_minimax(client), candidate_pipeline=_pipeline()
            ) as contexts,
        ):
            context = await contexts.get("project")
            memory = contexts.atomic_memory.for_scope("project")
            await contexts.records.create_source("project", "content", ORIGINAL)
            assert (await context.triggers.flush(limit=1)).current_cursor == 1
            original = (await memory.list()).items[0]

            await contexts.records.create_source("project", "content", EQUIVALENT)
            assert (await context.triggers.flush(limit=1)).current_cursor == 2
            assert (await memory.list()).items == (original,)
            assert [body["type"] for body in requests if body["texts"] == [EQUIVALENT]] == ["query"]
            assert any(body["type"] == "db" and ORIGINAL in body["texts"][0] for body in requests)

    asyncio.run(scenario())


def test_source_flush_recall_supports_symmetric_models_without_embed_query(tmp_path):
    async def scenario():
        async with open_builtin_contexts(
            _config(tmp_path), embedding_model=_SymmetricEmbedding(), candidate_pipeline=_pipeline()
        ) as contexts:
            context = await contexts.get("project")
            memory = contexts.atomic_memory.for_scope("project")
            await contexts.records.create_source("project", "content", ORIGINAL)
            await context.triggers.flush(limit=1)
            original = (await memory.list()).items[0]
            await contexts.records.create_source("project", "content", EQUIVALENT)
            assert (await context.triggers.flush(limit=1)).current_cursor == 2
            assert (await memory.list()).items == (original,)

    asyncio.run(scenario())


class _EmbeddingEndpoint:
    def __init__(self):
        self.query_failure = None
        self.document_failure = None
        self.document_requests = []
        self.query_requests = []

    def respond(self, request):
        body = json.loads(request.content)
        if body["type"] == "query":
            self.query_requests.append(body)
            failure = self.query_failure
        else:
            self.document_requests.append(body)
            failure = self.document_failure
            if failure == "later-batch" and len(self.document_requests) == 2:
                failure = "unavailable"
        if failure == "timeout":
            raise httpx2.ReadTimeout("Embedding deadline expired", request=request)  # noqa: TRY003
        if failure == "unavailable":
            return httpx2.Response(503, json={"error": "temporarily unavailable"})
        vector = [1.0, 0.0] if failure == "wrong-dimension" else [1.0, 0.0, 0.0]
        vectors = [vector for _ in body["texts"]]
        return httpx2.Response(
            200, json={"vectors": vectors, "total_tokens": len(vectors), "base_resp": {"status_code": 0}}
        )


def _managed_related_runtime(tmp_path, monkeypatch, client, generations, *, mode="vector", **settings):
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    from powercontext.builtin.runtime import InferenceConfig, open_builtin_runtime

    def respond(messages, info):
        generations.append("extract")
        fact = {"kind": "fact", "text": ORIGINAL, "description": "Preference", "evidence_ids": ["source:1"]}
        return ModelResponse(parts=[TextPart(json.dumps({"candidates": [fact]}))])

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr("powercontext.builtin.runtime.composition._open_pydantic_ai_model", open_model)
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'related.db'}"),
        runtime=RuntimeConfig(
            atomic_memory_related_mode=mode, artifact_processing_families=(), dream_enabled=False, **settings
        ),
        inference=InferenceConfig(generation_model="test"),
    )
    return open_builtin_runtime(config, embedding_model=_minimax(client), dispatch_processing=False)


async def _capture_preference(runtime):
    from powercontext.builtin.runtime import CaptureSource
    from powercontext.builtin.scope import ScopeDraft

    scope = await runtime.scopes.create(ScopeDraft(title="Coffee", summary="Preferences", idempotency_key="coffee"))
    await runtime.sources.for_scope(scope.scope_id).capture(
        CaptureSource(source_id="preference", content=ORIGINAL, metadata={})
    )
    return scope.scope_id


def test_query_retry_after_defers_generation_without_spending_the_last_attempt(tmp_path, monkeypatch):
    from powercontext.builtin.runtime.processing_recovery import ProcessingPaused
    from tests.builtin.runtime.recovery_helpers import RecoveryClock

    clock = RecoveryClock(monkeypatch)
    generations = []
    endpoint = _EmbeddingEndpoint()
    failures = iter([httpx2.Response(503), httpx2.Response(429, headers={"Retry-After": "8"})])

    def respond(request):
        return next(failures, None) or endpoint.respond(request)

    async def scenario():
        async with (
            httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client,
            _managed_related_runtime(tmp_path, monkeypatch, client, generations) as runtime,
        ):
            memory = runtime.atomic_memory.for_scope(await _capture_preference(runtime))
            for _ in range(2):
                with pytest.raises(InferenceUnavailableError):
                    await memory.flush()
            with pytest.raises(ProcessingPaused):
                await memory.flush()
            assert len(generations) == 2
            assert (await memory.cursor()).sequence == 0
            clock.advance(8)
            assert (await memory.flush()).current_cursor == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("query_failure", "document_failure", "error_type"),
    [("unavailable", None, InferenceUnavailableError), (None, "wrong-dimension", AtomicMemoryIndexError)],
)
def test_switch_to_fts_preserves_the_last_attempt_until_document_embedding_recovers(
    tmp_path, monkeypatch, query_failure, document_failure, error_type
):
    from powercontext.builtin.runtime.processing_recovery import ProcessingPaused
    from tests.builtin.runtime.recovery_helpers import RecoveryClock

    clock = RecoveryClock(monkeypatch)
    generations = []
    endpoint = _EmbeddingEndpoint()
    endpoint.query_failure = query_failure
    endpoint.document_failure = document_failure
    settings = {"artifact_processing_recovery_failure_threshold": 2, "artifact_processing_recovery_min_scopes": 1}

    async def scenario():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint.respond)) as client:
            async with _managed_related_runtime(tmp_path, monkeypatch, client, generations, **settings) as runtime:
                scope = await _capture_preference(runtime)
                memory = runtime.atomic_memory.for_scope(scope)
                for _ in range(2):
                    with pytest.raises(error_type):
                        await memory.flush()
                assert len(generations) == 2
            async with _managed_related_runtime(
                tmp_path, monkeypatch, client, generations, mode="fts", **settings
            ) as runtime:
                memory = runtime.atomic_memory.for_scope(scope)
                with pytest.raises(ProcessingPaused):
                    await memory.flush()
                assert len(generations) == 2
                assert (await memory.cursor()).sequence == 0
                endpoint.document_failure = None
                clock.advance(31)
                assert (await memory.flush()).current_cursor == 1
                assert len(endpoint.query_requests) == 2
                assert len(endpoint.document_requests) == (3 if document_failure else 1)

    asyncio.run(scenario())


def test_switch_to_fts_skips_a_deferred_query_but_still_embeds_the_document(tmp_path, monkeypatch):
    from powercontext.builtin.inference.processing_calls import embedding_contract
    from powercontext.builtin.runtime.processing_recovery import Group, Invocation, ProcessingPaused

    generations = []
    endpoint = _EmbeddingEndpoint()
    paused: frozenset[Group] = frozenset({("embedding", embedding_contract(PROFILE, "query"))})

    async def scenario():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint.respond)) as client:
            async with _managed_related_runtime(tmp_path, monkeypatch, client, generations) as runtime:
                scope = await _capture_preference(runtime)
                with Invocation(paused).bind(), pytest.raises(ProcessingPaused):
                    await runtime.atomic_memory.for_scope(scope).flush()
                assert len(generations) == 1
            async with _managed_related_runtime(tmp_path, monkeypatch, client, generations, mode="fts") as runtime:
                memory = runtime.atomic_memory.for_scope(scope)
                document: Group = ("embedding", embedding_contract(PROFILE, "document"))
                with Invocation(paused | {document}).bind(), pytest.raises(ProcessingPaused):
                    await memory.flush()
                assert len(generations) == 1
                with Invocation(paused).bind():
                    assert (await memory.flush()).current_cursor == 1
            assert not endpoint.query_requests and len(endpoint.document_requests) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("max_requests", [1, 2])
def test_source_window_charges_query_and_publication_embeddings_together(tmp_path, max_requests):
    endpoint = _EmbeddingEndpoint()
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'embeddings.db'}"),
        runtime=RuntimeConfig(
            atomic_memory_related_mode="vector", artifact_processing_max_window_requests=max_requests
        ),
    )

    async def scenario():
        async with (
            httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint.respond)) as client,
            open_builtin_contexts(config, embedding_model=_minimax(client), candidate_pipeline=_pipeline()) as contexts,
        ):
            context = await contexts.get("project")
            memory = contexts.atomic_memory.for_scope("project")
            await contexts.records.create_source("project", "content", ORIGINAL)
            if max_requests == 1:
                with pytest.raises(InferenceBudgetExceededError) as failure:
                    await context.triggers.flush(limit=1)
                assert failure.value.decision.stage == "window_provider_budget_exceeded"
                assert (await context.triggers.cursor()).sequence == 0
                assert not (await memory.list()).items
                assert not endpoint.document_requests
            else:
                assert (await context.triggers.flush(limit=1)).current_cursor == 1
                assert len((await memory.list()).items) == 1
                assert [body["texts"] for body in endpoint.document_requests] == [[f"fact\n{ORIGINAL}"]]
            assert [body["texts"] for body in endpoint.query_requests] == [[ORIGINAL]]

    asyncio.run(scenario())


@pytest.mark.parametrize("provider", ["minimax", "pydantic-ai"])
def test_embedding_trial_keeps_sent_batches_when_the_next_reservation_fails(tmp_path, monkeypatch, provider):
    from pydantic_ai import Embedder
    from pydantic_ai.embeddings import TestEmbeddingModel

    from powercontext.builtin.inference.pydantic_ai import PydanticAIEmbeddingModel
    from powercontext.builtin.runtime.processing_recovery import ProcessingRecovery
    from tests.builtin.runtime.recovery_helpers import RecoveryClock, model_call

    clock = RecoveryClock(monkeypatch)
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'trial.db'}"),
        runtime=RuntimeConfig(atomic_memory_related_mode="vector", artifact_processing_max_window_requests=1),
    )

    async def scenario():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(_EmbeddingEndpoint().respond)) as client:
            model = (
                MiniMaxEmbeddingModel(
                    base_url="https://api.minimaxi.com/v1",
                    model="embo-01",
                    profile=PROFILE,
                    http_client=client,
                    batch_size=1,
                )
                if provider == "minimax"
                else PydanticAIEmbeddingModel(
                    embedder=Embedder(TestEmbeddingModel(dimensions=3)), profile=PROFILE, batch_size=1
                )
            )
            async with open_builtin_contexts(config, embedding_model=model, candidate_pipeline=_pipeline()) as contexts:
                context = await contexts.get("project")
                for text in (ORIGINAL, EQUIVALENT):
                    await contexts.records.create_source("project", "content", text)
                recovery = ProcessingRecovery(contexts.database, config.inference, config.runtime)
                async with recovery.invocation("other"):
                    await model_call("configuration", kind="embedding")
                clock.advance(30)
                with pytest.raises(InferenceBudgetExceededError) as failure:
                    async with recovery.invocation("project"):
                        await context.triggers.flush(limit=2)
                assert failure.value.usage is not None
                assert failure.value.usage.requests == failure.value.requests_sent == 1
                assert (await context.triggers.cursor()).sequence == 0
                # An incomplete trial that reached the provider restarts the cooldown.
                assert await recovery.waiting("other", ("embedding", ""))

    asyncio.run(scenario())


@pytest.mark.parametrize("query_failure", [None, "unavailable"])
def test_window_batches_with_deduplication_and_retries_after_a_later_document_failure(tmp_path, query_failure):
    endpoint = _EmbeddingEndpoint()
    endpoint.query_failure = query_failure
    endpoint.document_failure = "later-batch"
    unique = (ORIGINAL, EQUIVALENT, "Rotate the checkout credentials monthly.")
    inputs = (*unique, ORIGINAL)

    async def scenario():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint.respond)) as client:
            model = MiniMaxEmbeddingModel(
                base_url="https://api.minimaxi.com/v1",
                model="embo-01",
                profile=PROFILE,
                http_client=client,
                batch_size=2,
            )
            pipeline = replace(_pipeline(), reconciler=_RecordingCreateReconciler())
            async with open_builtin_contexts(
                _config(tmp_path, fallback=True), embedding_model=model, candidate_pipeline=pipeline
            ) as contexts:
                context = await contexts.get("project")
                memory = contexts.atomic_memory.for_scope("project")
                for index, body in enumerate(inputs):
                    await contexts.records.capture_source("project", "content", f"source-{index}", body, {})
                with pytest.raises(InferenceUnavailableError):
                    await context.triggers.flush(limit=len(inputs))
                assert (await context.triggers.cursor()).sequence == 0
                assert not (await memory.list()).items
                assert [body["texts"] for body in endpoint.query_requests] == (
                    [list(unique[:2]), list(unique[2:])] if query_failure is None else [list(unique[:2])]
                )
                assert [body["texts"] for body in endpoint.document_requests] == [
                    [f"fact\n{text}" for text in unique[:2]],
                    [f"fact\n{unique[2]}"],
                ]

                endpoint.document_failure = None
                assert (await context.triggers.flush(limit=len(inputs))).current_cursor == len(inputs)
                records = (await memory.list()).items
                assert sorted(record.artifact.content.text for record in records) == sorted(inputs)
                for record in records:
                    assert await memory.get(record.ref.artifact_id, revision=record.ref.revision) == record
                endpoint.query_failure = None
                assert ORIGINAL in {hit.text for hit in (await memory.search(ORIGINAL, mode="hybrid")).hits}

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["unavailable", "timeout"])
@pytest.mark.parametrize("fallback", [False, True], ids=["fallback-disabled", "fallback-enabled"])
def test_related_query_failure_uses_fts_only_when_opted_in(tmp_path, failure, fallback):
    endpoint = _EmbeddingEndpoint()
    expected_error = InferenceTimeoutError if failure == "timeout" else InferenceUnavailableError

    async def scenario():
        async with (
            httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint.respond)) as client,
            open_builtin_contexts(
                _config(tmp_path, fallback=fallback), embedding_model=_minimax(client), candidate_pipeline=_pipeline()
            ) as contexts,
        ):
            context = await contexts.get("project")
            memory = contexts.atomic_memory.for_scope("project")
            await contexts.records.create_source("project", "content", ORIGINAL)
            assert (await context.triggers.flush(limit=1)).current_cursor == 1
            original = (await memory.list()).items[0]
            documents = tuple(endpoint.document_requests)

            endpoint.query_failure = failure
            await contexts.records.create_source("project", "content", ORIGINAL)
            if fallback:
                result = await context.triggers.flush(limit=1)
                assert result.previous_cursor == 1 and result.current_cursor == 2
            else:
                with pytest.raises(expected_error):
                    await context.triggers.flush(limit=1)
                assert (await context.triggers.cursor()).sequence == 1
            assert (await memory.list()).items == (original,)
            # Duplicate noops and failed recall must not send a new document embedding.
            assert tuple(endpoint.document_requests) == documents

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["unavailable", "timeout"])
@pytest.mark.parametrize("operation", ["create", "revise"])
def test_related_fts_fallback_does_not_hide_document_embedding_failure(tmp_path, failure, operation):
    endpoint = _EmbeddingEndpoint()
    expected_error = InferenceTimeoutError if failure == "timeout" else InferenceUnavailableError

    async def scenario():
        async with (
            httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint.respond)) as client,
            open_builtin_contexts(
                _config(tmp_path, fallback=True),
                embedding_model=_minimax(client),
                candidate_pipeline=_pipeline(revise=operation == "revise"),
            ) as contexts,
        ):
            context = await contexts.get("project")
            memory = contexts.atomic_memory.for_scope("project")
            if operation == "revise":
                await contexts.records.create_source("project", "content", ORIGINAL)
                await context.triggers.flush(limit=1)
            before = (await memory.list()).items
            cursor = (await context.triggers.cursor()).sequence
            documents = tuple(endpoint.document_requests)

            endpoint.query_failure = failure
            endpoint.document_failure = failure
            text = f"{ORIGINAL} Keep the rollout gradual." if operation == "revise" else ORIGINAL
            await contexts.records.create_source("project", "content", text)
            with pytest.raises(expected_error):
                await context.triggers.flush(limit=1)
            assert (await context.triggers.cursor()).sequence == cursor
            assert (await memory.list()).items == before
            assert tuple(endpoint.document_requests) != documents
            assert text in endpoint.document_requests[-1]["texts"][0]

            endpoint.query_failure = None
            endpoint.document_failure = None
            assert (await context.triggers.flush(limit=1)).current_cursor == cursor + 1
            (recovered,) = (await memory.list()).items
            assert recovered.artifact.content.text == text
            if operation == "revise":
                assert recovered.artifact.artifact_id == before[0].artifact.artifact_id
                assert recovered.artifact.revision == before[0].artifact.revision + 1

    asyncio.run(scenario())


def test_source_flush_applies_the_related_page_size_from_runtime_configuration(tmp_path):
    async def related_pages(database, page_size):
        reconciler = _RecordingCreateReconciler()
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_Extractor(), reconciler=reconciler, estimator=character_token_estimator()
        )
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
            runtime=RuntimeConfig(
                atomic_memory_related_mode="vector",
                atomic_memory_related_max_distance=1.0,
                atomic_memory_related_page_size=page_size,
            ),
        )
        async with open_builtin_contexts(
            config, embedding_model=_NumberedEmbedding(), candidate_pipeline=pipeline
        ) as contexts:
            context = await contexts.get("project")
            execution, _ = await _configured_flush_context(contexts, PrincipalRef(type="user", id="owner"))
            await contexts.records.create_atomic_memories(
                "project",
                tuple(
                    {
                        "kind": "fact",
                        "text": f"rollout strategy {number}",
                        "description": "Fixture memory summary",
                    }
                    for number in range(1, 5)
                ),
                execution_context=execution,
            )
            await context.triggers.flush(limit=100)
            reconciler.inputs.clear()
            await contexts.records.create_source("project", "content", "rollout strategy 0")
            await context.triggers.flush(limit=1, atomic_context=execution)
            assert reconciler.inputs
            return tuple(tuple(item.text for item in request.related) for request in reconciler.inputs)

    async def scenario():
        for page_size in (1, 2, 100):
            pages = await related_pages(tmp_path / f"page-{page_size}.db", page_size)
            compared = [text for page in pages for text in page]
            assert sorted(compared) == [f"rollout strategy {number}" for number in range(1, 5)]
            assert all(len(page) <= page_size for page in pages)

    asyncio.run(scenario())


def test_source_flush_compares_every_permitted_memory_across_pages(tmp_path):
    reconciler = _RecordingCreateReconciler()
    pipeline = AtomicMemoryGenerationPipeline(
        extractor=_Extractor(), reconciler=reconciler, estimator=character_token_estimator()
    )
    configured = _config(tmp_path)
    configured = configured.model_copy(
        update={
            "runtime": configured.runtime.model_copy(
                update={"atomic_memory_related_page_size": 10, "atomic_memory_related_max_distance": 1.0}
            )
        }
    )

    async def scenario():
        async with open_builtin_contexts(
            configured, embedding_model=_NumberedEmbedding(), candidate_pipeline=pipeline
        ) as contexts:
            context = await contexts.get("project")
            execution, _ = await _configured_flush_context(contexts, PrincipalRef(type="user", id="owner"))
            owned = await contexts.records.create_atomic_memories(
                "project",
                tuple(
                    {
                        "kind": "fact",
                        "text": f"rollout strategy {number}",
                        "description": "Fixture memory summary",
                    }
                    for number in range(1, 102)
                ),
                execution_context=execution,
            )
            await context.triggers.flush(limit=200)
            await contexts.records.create_source("project", "content", "rollout strategy 0")
            await context.triggers.flush(limit=1, atomic_context=execution)

            compared = {
                original.ref.artifact_id
                for request in reconciler.inputs
                for item in request.related
                for original in item.original_refs
            }
            assert compared == {item.artifact_id for item in owned}
            assert all(len(request.related) <= 10 for request in reconciler.inputs)

    asyncio.run(scenario())


def test_source_flush_revises_the_last_page_memory(tmp_path):
    class ReviseLastPage(_RecordingCreateReconciler):
        async def generate(self, request):
            self.inputs.append(request)
            target = next((item for item in request.related if item.text == "rollout strategy 101"), None)
            return GenerationResult(
                output=AtomicMemoryReconciliationOutput(
                    action="revise" if target is not None else "create",
                    compared_ids=tuple(item.item_id for item in request.related),
                    target_ids=(target.item_id,) if target is not None else (),
                    content=AtomicMemoryReconciliationContent(
                        kind="fact", text=request.proposal.text, description="Fixture memory summary"
                    ),
                    evidence_ids=request.proposal.evidence_ids,
                    reason="Fixture revision across a related page.",
                )
            )

    reconciler = ReviseLastPage()
    pipeline = AtomicMemoryGenerationPipeline(
        extractor=_Extractor(), reconciler=reconciler, estimator=character_token_estimator()
    )
    configured = _config(tmp_path)
    configured = configured.model_copy(
        update={
            "runtime": configured.runtime.model_copy(
                update={"atomic_memory_related_page_size": 10, "atomic_memory_related_max_distance": 1.0}
            )
        }
    )

    async def scenario():
        async with open_builtin_contexts(
            configured, embedding_model=_NumberedEmbedding(), candidate_pipeline=pipeline
        ) as contexts:
            context = await contexts.get("project")
            memory = contexts.atomic_memory.for_scope("project")
            execution, _ = await _configured_flush_context(contexts, PrincipalRef(type="user", id="owner"))
            owned = await contexts.records.create_atomic_memories(
                "project",
                tuple(
                    {
                        "kind": "fact",
                        "text": f"rollout strategy {number}",
                        "description": "Fixture memory summary",
                    }
                    for number in range(1, 102)
                ),
                execution_context=execution,
            )
            await context.triggers.flush(limit=200)
            await contexts.records.create_source("project", "content", "rollout strategy 102")
            await context.triggers.flush(limit=1, atomic_context=execution)

            compared = {
                original.ref.artifact_id
                for request in reconciler.inputs
                for item in request.related
                for original in item.original_refs
            }
            assert owned[-1].artifact_id in compared
            items = await _list_memories(memory)
            assert len(items) == 101
            (revised,) = (item for item in items if item.artifact.content.text == "rollout strategy 102")
            assert revised.ref.artifact_id == owned[-1].artifact_id
            assert all(item.artifact.content.text != "rollout strategy 101" for item in items)

    asyncio.run(scenario())


def test_authorization_denials_on_early_pages_do_not_hide_later_writable_memories(tmp_path):
    reconciler = _RecordingCreateReconciler()
    pipeline = AtomicMemoryGenerationPipeline(
        extractor=_Extractor(), reconciler=reconciler, estimator=character_token_estimator()
    )
    configured = _config(tmp_path)
    configured = configured.model_copy(
        update={
            "runtime": configured.runtime.model_copy(
                update={"atomic_memory_related_page_size": 10, "atomic_memory_related_max_distance": 1.0}
            )
        }
    )

    async def scenario():
        async with open_builtin_contexts(
            configured, embedding_model=_NumberedEmbedding(), candidate_pipeline=pipeline
        ) as contexts:
            context = await contexts.get("project")
            memory = contexts.atomic_memory.for_scope("project")
            execution, provider = await _configured_flush_context(contexts, PrincipalRef(type="user", id="owner"))
            owned = await contexts.records.create_atomic_memories(
                "project",
                tuple(
                    {
                        "kind": "fact",
                        "text": f"rollout strategy {number}",
                        "description": "Fixture memory summary",
                    }
                    for number in range(1, 102)
                ),
                execution_context=execution,
            )
            await context.triggers.flush(limit=200)
            provider.denied_ids = {item.artifact_id for item in owned[:-1]}
            await contexts.records.create_source("project", "content", "rollout strategy 102")
            await context.triggers.flush(limit=1, atomic_context=execution)

            compared = {
                original.ref.artifact_id
                for request in reconciler.inputs
                for item in request.related
                for original in item.original_refs
            }
            assert compared == {owned[-1].artifact_id}
            assert len(await _list_memories(memory)) == 102

    asyncio.run(scenario())


def test_released_page_memory_revision_prevents_stale_commit(tmp_path):
    configured = _config(tmp_path)
    configured = configured.model_copy(
        update={
            "runtime": configured.runtime.model_copy(
                update={"atomic_memory_related_page_size": 10, "atomic_memory_related_max_distance": 1.0}
            )
        }
    )

    async def scenario():
        class RewritingComparedPage(_RecordingCreateReconciler):
            async def generate(self, request):
                result = await super().generate(request)
                if len(self.inputs) == 1:
                    await contexts.records.replace_artifact(
                        "project",
                        "atomic-memory",
                        owned[0].artifact_id,
                        '"revision:1"',
                        ArtifactWrite(content={"kind": "fact", "text": "rollout strategy 1 shifted externally"}),
                    )
                return result

        reconciler = RewritingComparedPage()
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_Extractor(), reconciler=reconciler, estimator=character_token_estimator()
        )
        async with open_builtin_contexts(
            configured, embedding_model=_NumberedEmbedding(), candidate_pipeline=pipeline
        ) as contexts:
            context = await contexts.get("project")
            memory = contexts.atomic_memory.for_scope("project")
            execution, _ = await _configured_flush_context(contexts, PrincipalRef(type="user", id="owner"))
            owned = await contexts.records.create_atomic_memories(
                "project",
                tuple(
                    {
                        "kind": "fact",
                        "text": f"rollout strategy {number}",
                        "description": "Fixture memory summary",
                    }
                    for number in range(1, 22)
                ),
                execution_context=execution,
            )
            await context.triggers.flush(limit=200)
            await contexts.records.create_source("project", "content", "rollout strategy 0")
            await context.triggers.flush(limit=1, atomic_context=execution)

            assert len(reconciler.inputs) > 3
            assert any(
                item.text == "rollout strategy 1 shifted externally"
                for request in reconciler.inputs[3:]
                for item in request.related
            )
            items = await _list_memories(memory)
            assert len(items) == 22
            revised = next(item for item in items if item.ref.artifact_id == owned[0].artifact_id)
            assert revised.ref.revision == 2
            assert revised.artifact.content.text == "rollout strategy 1 shifted externally"
            assert sum(item.artifact.content.text == "rollout strategy 0" for item in items) == 1

    asyncio.run(scenario())


def test_related_recall_does_not_recompare_a_published_origin_it_revised(tmp_path):
    first = "Prefer the database deployment plan for primary hosts."
    second = "Prefer the database deployment plan for standby hosts."

    class Recorder:
        def __init__(self) -> None:
            self.requests: list[AtomicMemoryReconciliationInput] = []

        async def generate(self, request: AtomicMemoryReconciliationInput, /):
            self.requests.append(request)
            compared = tuple(item.item_id for item in request.related)
            if not request.related:
                output = AtomicMemoryReconciliationOutput(
                    action="create",
                    compared_ids=(),
                    content=AtomicMemoryReconciliationContent(
                        kind=request.proposal.kind,
                        text=request.proposal.text,
                        description="Fixture memory summary",
                    ),
                    evidence_ids=request.proposal.evidence_ids,
                    reason="No published memory was recalled.",
                )
            elif request.proposal.text == second:
                output = AtomicMemoryReconciliationOutput(
                    action="noop",
                    compared_ids=compared,
                    target_ids=(request.related[0].item_id,),
                    reason="The recalled identity already expresses this preference.",
                )
            else:
                output = AtomicMemoryReconciliationOutput(
                    action="revise",
                    compared_ids=compared,
                    target_ids=(request.related[0].item_id,),
                    content=AtomicMemoryReconciliationContent(
                        kind=request.proposal.kind, text=first, description="Fixture memory summary"
                    ),
                    evidence_ids=request.proposal.evidence_ids,
                    reason="Retain the revised preference.",
                )
            return GenerationResult(output=output)

    recorder = Recorder()
    pipeline = AtomicMemoryGenerationPipeline(
        extractor=_Extractor(), reconciler=recorder, estimator=character_token_estimator()
    )

    async def scenario():
        async with open_builtin_contexts(
            _config(tmp_path), embedding_model=_SymmetricEmbedding(), candidate_pipeline=pipeline
        ) as contexts:
            await contexts.records.create_source("project", "content", ORIGINAL)
            await contexts.process_memory("project", 1)
            await contexts.records.create_source("project", "content", first)
            await contexts.records.create_source("project", "content", second)
            await contexts.process_memory("project", 2)
            return (await contexts.atomic_memory.for_scope("project").list(limit=10)).items

    items = asyncio.run(scenario())

    assert [(request.proposal.text, len(request.related)) for request in recorder.requests] == [
        (ORIGINAL, 0),
        (first, 1),
        (second, 1),
    ]
    assert [item.artifact.content.text for item in items] == [first]


@pytest.mark.parametrize("input_type", ["query", "document"])
def test_related_fts_fallback_defers_a_paused_embedding_before_reconciliation(tmp_path, input_type):
    from powercontext.builtin.artifacts.prompt import PromptRegistry
    from powercontext.builtin.artifacts.prompt.builtin import builtin_prompt_definitions
    from powercontext.builtin.inference.processing_calls import embedding_contract
    from powercontext.builtin.runtime.processing_recovery import Group, Invocation, ProcessingPaused

    endpoint = _EmbeddingEndpoint()
    recorder = _RecordingCreateReconciler()
    prompts = PromptRegistry(
        builtin_prompt_definitions(), supported=frozenset({"atomic_memory.extract", "atomic_memory.reconcile"})
    )

    def respond(request):
        # Only the first document batch compares candidates. Publication needs working embeddings.
        if endpoint.document_requests:
            endpoint.document_failure = None
        return endpoint.respond(request)

    async def scenario():
        async with (
            httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client,
            open_builtin_contexts(
                _config(tmp_path, fallback=True),
                embedding_model=_minimax(client),
                candidate_pipeline=replace(_pipeline(), reconciler=recorder),
                prompt_registry=prompts,
            ) as contexts,
        ):
            context = await contexts.get("project")
            memory = contexts.atomic_memory.for_scope("project")
            for name in ("first", "second"):
                await contexts.records.capture_source("project", "content", name, ORIGINAL, {})
            group: Group = ("embedding", embedding_contract(PROFILE, input_type))
            with Invocation(frozenset({group})).bind(), pytest.raises(ProcessingPaused) as paused:
                await context.triggers.flush(limit=2)
            assert paused.value.group == group
            assert not recorder.inputs
            assert bool(endpoint.query_requests) == (input_type == "document")
            assert not endpoint.document_requests
            assert (await context.triggers.cursor()).sequence == 0
            assert not (await memory.list()).items

            # A deferred document batch must not re-send the query on another flush.
            sent = len(endpoint.query_requests)
            with Invocation(frozenset({group})).bind(), pytest.raises(ProcessingPaused) as paused:
                await context.triggers.flush(limit=2)
            assert paused.value.requested == group
            assert len(endpoint.query_requests) == sent and not endpoint.document_requests

            # An actual provider outage still permits lexical matching on retry.
            if input_type == "query":
                endpoint.query_failure = "unavailable"
            else:
                endpoint.document_failure = "unavailable"
            assert (await context.triggers.flush(limit=2)).current_cursor == 2
            (comparison,) = recorder.inputs
            assert len(comparison.related) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [ValueError("query implementation defect"), asyncio.CancelledError()])
def test_related_fts_fallback_propagates_programming_failure_and_cancellation(tmp_path, failure):
    class FailedQueryEmbedding(_SymmetricEmbedding):
        async def embed_query(self, texts, /):
            raise failure

    async def scenario():
        async with open_builtin_contexts(
            _config(tmp_path, fallback=True), embedding_model=FailedQueryEmbedding(), candidate_pipeline=_pipeline()
        ) as contexts:
            context = await contexts.get("project")
            await contexts.records.create_source("project", "content", ORIGINAL)
            with pytest.raises(type(failure)):
                await context.triggers.flush(limit=1)
            assert (await context.triggers.cursor()).sequence == 0
            assert not (await contexts.atomic_memory.for_scope("project").list()).items

    asyncio.run(scenario())
