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
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, ClassVar, cast

import pytest
from pydantic import BaseModel, SecretStr, ValidationError

from powercontext.artifacts import Artifact, ArtifactRef
from powercontext.artifacts.search import (
    ArtifactSearchContractError,
    ArtifactSearchExecutionContext,
    ArtifactSearchMatch,
    ArtifactSearchQuery,
    ArtifactSearchUnavailable,
    ArtifactSearchUnsupported,
)
from powercontext.builtin.artifacts.experience import ExperienceContent, ExperienceSearchRequest
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.artifacts.memory.models import MemoryQueryEmbedding
from powercontext.builtin.artifacts.search import InvalidSearchScore
from powercontext.builtin.artifacts.skill import Skill, SkillContent, SkillSearchHit
from powercontext.builtin.inference import EmbeddingResult, InferenceUnavailableError, InferenceUsage
from powercontext.builtin.persistence.artifact_governance import ArtifactGovernance, ArtifactLifecycleState
from powercontext.builtin.persistence.experience_index import NoExperienceIndex
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.sqlite.experience_index import SQLiteExperienceFTSIndex
from powercontext.builtin.runtime import (
    ApproveCandidateRequest,
    BuiltinConfig,
    BuiltinRuntime,
    CaptureSource,
    ContextAssembly,
    ContextAssemblySection,
    GetExperienceRequest,
    GetSkillRequest,
    InferenceConfig,
    PrepareContextRequest,
    PreparedContext,
    ProposeExperienceRequest,
    ProposeSkillRequest,
    RuntimeCapabilities,
    RuntimeConfig,
    open_builtin_contexts,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.artifact_search import ArtifactSearchService
from powercontext.builtin.scope import ScopeDescriptor, ScopeDraft, ScopeNotFoundError


async def _scope(runtime: BuiltinRuntime) -> str:
    assert runtime.scopes is not None
    return (
        await runtime.scopes.create(ScopeDraft(title="Search", summary="Artifact tests", idempotency_key="search"))
    ).scope_id


def _content(family: str, marker: str) -> ExperienceContent | SkillContent:
    if family == "experience":
        return ExperienceContent(
            situation=marker, action="Inspect generated client", outcome="Correct contract", lesson="Validate"
        )
    return SkillContent(
        name="generated-client",
        description=marker,
        instructions="Inspect generated contract",
        validation=("Validate contract",),
    )


async def _approve(runtime: BuiltinRuntime, scope: str, family: str, marker: str, target: ArtifactRef | None = None):
    source = await runtime.sources.for_scope(scope).capture(
        CaptureSource(source_id=marker, content=marker, metadata={})
    )
    proposal = _content(family, marker)
    lineage = () if target is None else (target,)
    if isinstance(proposal, ExperienceContent):
        candidate = await runtime.experience.for_scope(scope).propose(
            ProposeExperienceRequest(proposal=proposal, sources=(source.source_ref,), artifacts=lineage, target=target)
        )
    else:
        candidate = await runtime.skill.for_scope(scope).propose(
            ProposeSkillRequest(proposal=proposal, sources=(source.source_ref,), artifacts=lineage, target=target)
        )
    approved = await runtime.review.for_scope(scope).approve(
        ApproveCandidateRequest(candidate_id=candidate.candidate_id, expected_version=candidate.version)
    )
    assert approved.result_artifact is not None
    return approved.result_artifact, source.source_ref


class _ExperienceEmbedding:
    profile = EmbeddingProfile(profile_id="experience-test", model="fixture", dimension=3)

    def __init__(self) -> None:
        self.documents: list[str] = []
        self.queries: list[str] = []
        self.unavailable = False

    async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        self.documents.extend(texts)
        return EmbeddingResult(
            vectors=tuple(
                (2.0, 0.0, 0.0) if "compatible" in item or "undo deployment" in item else (0.0, 1.0, 0.0)
                for item in texts
            ),
            usage=InferenceUsage(requests=1, input_tokens=7 * len(texts)),
        )

    async def embed_query(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        self.queries.extend(texts)
        if self.unavailable:
            raise InferenceUnavailableError("embed")
        return EmbeddingResult(
            vectors=((3.0, 0.0, 0.0),) * len(texts), usage=InferenceUsage(requests=1, input_tokens=3 * len(texts))
        )


def _experience_config(tmp_path, backend) -> BuiltinConfig:
    from powercontext.builtin.persistence.seekdb import SeekDBConfig

    if backend == "seekdb":
        pytest.importorskip("pylibseekdb")
        return BuiltinConfig(database=SeekDBConfig(path=tmp_path / "native"))
    return BuiltinConfig(database=SQLiteConfig())


@pytest.mark.parametrize("backend", ["sqlite", "seekdb"])
def test_experience_hybrid_ranks_both_channels(tmp_path, backend) -> None:
    config = _experience_config(tmp_path, backend)

    async def scenario() -> None:
        embedding = _ExperienceEmbedding()
        async with open_builtin_runtime(config, embedding_model=embedding) as runtime:
            scope = await _scope(runtime)
            both, _ = await _approve(runtime, scope, "experience", "rollback compatible")
            lexical, _ = await _approve(runtime, scope, "experience", "rollback procedure")
            semantic, _ = await _approve(runtime, scope, "experience", "undo deployment")
            usage = (await runtime.statistics.for_scope(scope).overview()).usage
            indexing = next(item for item in usage.by_purpose if item.purpose == "experience_indexing")
            assert indexing.embedding.requests == 3
            assert indexing.embedding.input_tokens == 42
            application = runtime.artifacts.for_scope(scope)
            request = {"query": "rollback", "mode": "hybrid", "include_scores": True}

            result = await application.search("experience", request)
            assert result.matches[0].artifact_ref == both
            assert {match.artifact_ref.artifact_id for match in result.matches} == {
                both.artifact_id,
                semantic.artifact_id,
                lexical.artifact_id,
            }
            assert [match.artifact_ref for match in result.matches] == [item.as_ref() for item in result.artifacts]
            scores = {match.artifact_ref.artifact_id: set(match.channel_scores or {}) for match in result.matches}
            assert scores == {
                both.artifact_id: {"text", "trigger_vector"},
                semantic.artifact_id: {"trigger_vector"},
                lexical.artifact_id: {"text"},
            }
            assert len(embedding.documents) == 6

            vector = await application.search("experience", {**request, "mode": "vector"})
            assert {match.artifact_ref.artifact_id for match in vector.matches} == {
                both.artifact_id,
                semantic.artifact_id,
            }
            assert all(set(match.channel_scores or {}) == {"trigger_vector"} for match in vector.matches)
            assert vector.matches[0].retrieval_score == pytest.approx(0.5)
            weighted = await application.search(
                "experience",
                {**request, "fusion": {"method": "rrf", "params": {"rank_constant": 1, "weights": {"text": 0}}}},
            )
            assert {match.artifact_ref.artifact_id for match in weighted.matches} == {
                both.artifact_id,
                semantic.artifact_id,
            }
            assert [match.retrieval_score for match in weighted.matches] == pytest.approx([0.5, 1 / 3])
            assert (await application.search("experience", {**request, "min_score": 0.7})).matches == result.matches[:1]
            assert len(embedding.documents) == 6

    asyncio.run(scenario())


def test_sqlite_experience_equal_distances_keep_the_same_top_results() -> None:
    from powercontext.builtin.records import ArtifactWrite

    async def scenario() -> None:
        config = BuiltinConfig(database=SQLiteConfig())
        async with open_builtin_runtime(config, embedding_model=_ExperienceEmbedding()) as runtime:
            scope = await _scope(runtime)
            records = runtime.records.for_scope(scope)
            search = runtime.artifacts.for_scope(scope)
            ids = []
            # Ties can cross the cutoff, fit entirely inside it or span the 100-candidate cap.
            for total, limit, expected in ((64, 8, 8), (64, 16, 16), (101, 200, 100)):
                for i in range(len(ids), total):
                    write = ArtifactWrite(content=_content("experience", f"compatible {i}").model_dump())
                    ids.append((await records.create_artifact("experience", write)).artifact_id)
                result = await search.search("experience", {"query": "rollback", "mode": "vector", "limit": limit})
                assert [match.artifact_ref.artifact_id for match in result.matches] == sorted(ids)[:expected]

            # The cap applies to each ranking, so a text-only hit can still extend the fused result.
            write = ArtifactWrite(content=_content("experience", "rollback").model_dump())
            await records.create_artifact("experience", write)
            hybrid = await search.search("experience", {"query": "rollback", "mode": "hybrid", "limit": 200})
            assert len(hybrid.matches) == 101
            text = await search.search("experience", {"query": "compatible", "mode": "text", "limit": 200})
            assert len(text.matches) == 101

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["sqlite", "seekdb"])
def test_experience_vector_search_tracks_merge_and_undo(tmp_path, backend) -> None:
    async def scenario() -> None:
        config = BuiltinConfig(
            database=_experience_config(tmp_path, backend).database,
            runtime=RuntimeConfig(atomic_memory_preview_signing_secret=SecretStr("x" * 32)),
        )
        async with open_builtin_runtime(config, embedding_model=_ExperienceEmbedding()) as runtime:
            scope = await _scope(runtime)
            assert runtime.artifact_merge is not None
            merge = runtime.artifact_merge.for_scope(scope, "experience")
            search = runtime.artifacts.for_scope(scope)
            request = {"query": "rollback", "mode": "vector"}
            inputs = []
            for marker in ("rollback compatible", "undo deployment"):
                ref, _ = await _approve(runtime, scope, "experience", marker)
                inputs.append((await merge.get(ref.artifact_id)).as_read())
            merged = (await merge.merge(inputs, _content("experience", "compatible fix"))).primary.ref
            result = await search.search("experience", request)
            assert [match.artifact_ref for match in result.matches] == [merged]

            preview = await merge.preview_restoration(merged.artifact_id, operation="undo_merge")
            undo = await merge.restore(merged.artifact_id, operation="undo_merge", preview_token=preview.preview_token)
            result = await search.search("experience", request)
            hits = [match.artifact_ref for match in result.matches]
            assert len(hits) == 2 and all(ref in hits for ref in undo.restored)

    asyncio.run(scenario())


def test_experience_hybrid_authorizes_once_with_and_without_embedding_reuse() -> None:
    from powercontext.builtin.authz import AccessDeniedError

    embedding = _ExperienceEmbedding()

    class Access:
        reads = 0
        audits = 0

        async def require_scope_read(self, *args, **kwargs):
            self.reads += 1
            if "revoked" in embedding.queries:
                raise AccessDeniedError

        @asynccontextmanager
        async def defer_decision_audit(self):
            self.audits += 1
            yield

    async def scenario() -> None:
        config = BuiltinConfig(database=SQLiteConfig())
        async with open_builtin_runtime(config, embedding_model=embedding) as runtime:
            scope = await _scope(runtime)
            await _approve(runtime, scope, "experience", "undo deployment")
            access = Access()
            context = ArtifactSearchExecutionContext(access=cast(Any, access))
            await runtime.artifacts.for_scope(scope).search(
                "experience", {"query": "rollback", "mode": "hybrid"}, execution_context=context
            )
            assert (access.reads, access.audits) == (1, 1)
            searcher = runtime._experience_hybrid_searcher
            assert searcher is not None
            outcome = await searcher.recall_hybrid(
                scope,
                "rollback",
                10,
                admission=None,
                query_embedding=MemoryQueryEmbedding((1.0, 0.0, 0.0), embedding.profile),
                allow_embedding=False,
                embedding_timeout_seconds=0,
                execution_context=context,
            )
            assert outcome.hits and outcome.embedding_calls == 0
            # With the default 2:1:1 weights, ranking first in the trigger channel alone scores 1/4.
            assert outcome.hits[0].retrieval_score == pytest.approx(0.25)
            assert (access.reads, access.audits) == (2, 2)
            # Permission is revoked during inference, including when Prepare falls back to text.
            for unavailable in (False, True):
                embedding.queries.clear()
                embedding.unavailable = unavailable
                with pytest.raises(AccessDeniedError):
                    await searcher.recall_hybrid(
                        scope,
                        "revoked",
                        10,
                        admission=None,
                        query_embedding=None,
                        allow_embedding=True,
                        embedding_timeout_seconds=1,
                        execution_context=context,
                    )
            assert (access.reads, access.audits) == (4, 4)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("backend", "marker", "query"),
    [
        ("sqlite", "rollback procedure", "rollback"),
        ("sqlite", "rollback compatible", "rollback deployment migration"),
        ("seekdb", "rollback compatible", "rollback deployment migration"),
    ],
)
def test_experience_hybrid_admission_counts_distinct_artifacts(tmp_path, backend, marker, query) -> None:
    async def scenario() -> None:
        config = _experience_config(tmp_path, backend)
        async with open_builtin_runtime(config, embedding_model=_ExperienceEmbedding()) as runtime:
            scope = await _scope(runtime)
            await _approve(runtime, scope, "experience", marker)
            searcher = runtime._experience_hybrid_searcher
            assert searcher is not None
            result = await searcher.search(scope, ExperienceSearchRequest(query=query, mode="hybrid"))
            assert result.admission is not None
            assert (result.admission.retrieved, result.admission.admitted, result.admission.rejected) == (1, 1, 0)

    asyncio.run(scenario())


def test_experience_archive_restore_is_vector_ready(tmp_path) -> None:
    class SingleTextEmbedding(_ExperienceEmbedding):
        async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            assert len(texts) <= 1
            return await super().embed(texts)

    async def scenario() -> None:
        config = BuiltinConfig(database=SQLiteConfig(), inference=InferenceConfig(embedding_batch_size=1))
        archive = tmp_path / "experience.pcb"
        async with open_builtin_runtime(config) as source:
            scope = await _scope(source)
            original, _ = await _approve(source, scope, "experience", "undo deployment")
            second, _ = await _approve(source, scope, "experience", "rollback compatible")

            async def authorize(scopes: tuple[str, ...]) -> None:
                assert scopes == (scope,)

            assert source.archive is not None
            await source.archive.export([scope], archive, authorize=authorize)
        async with open_builtin_runtime(config, embedding_model=SingleTextEmbedding()) as target:
            assert target.archive is not None
            restored = await target.archive.restore(archive)
            assert restored.projections_ready
            result = await target.artifacts.for_scope(scope).search(
                "experience", {"query": "rollback", "mode": "vector"}
            )
            assert {(match.artifact_ref.artifact_id, match.artifact_ref.revision) for match in result.matches} == {
                (original.artifact_id, original.revision),
                (second.artifact_id, second.revision),
            }
            usage = (await target.statistics.for_scope(scope).overview()).usage
            indexing = next(item for item in usage.by_purpose if item.purpose == "experience_indexing")
            assert indexing.embedding.requests == 4
            assert indexing.embedding.input_tokens == 28

    asyncio.run(scenario())


def test_unmanaged_sqlite_disabling_embeddings_keeps_other_families_writable(tmp_path) -> None:
    async def scenario() -> None:
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'experience.db'}"))
        async with open_builtin_runtime(config, embedding_model=_ExperienceEmbedding()) as runtime:
            scope = await _scope(runtime)
            original, _ = await _approve(runtime, scope, "experience", "undo deployment")

        async with open_builtin_runtime(config) as runtime:
            skill, _ = await _approve(runtime, scope, "skill", "initial instructions")
        # Only the first text-only open loads vec0 to remove the old projections.
        async with open_builtin_runtime(config) as runtime:
            updated, _ = await _approve(runtime, scope, "skill", "revised instructions", target=skill)
            assert updated.revision == 2

        embedding = _ExperienceEmbedding()
        async with open_builtin_runtime(config, embedding_model=embedding) as runtime:
            result = await runtime.artifacts.for_scope(scope).search(
                "experience", {"query": "rollback", "mode": "vector"}
            )
            assert [match.artifact_ref for match in result.matches] == [original]
            assert not embedding.documents

    asyncio.run(scenario())


@pytest.mark.parametrize("history", ["text-only", "legacy", "missing-channel"])
def test_unmanaged_experience_requires_complete_vectors_at_startup(tmp_path, history) -> None:
    async def scenario() -> None:
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'experience.db'}"))
        archive = tmp_path / "experience.pcb"
        original_model = None if history == "text-only" else _ExperienceEmbedding()
        async with open_builtin_runtime(config, embedding_model=original_model) as runtime:
            scope = await _scope(runtime)
            original, _ = await _approve(runtime, scope, "experience", "rollback compatible")
            if original_model is not None:
                async with runtime.primary_database.transaction() as connection:
                    if history == "legacy":
                        # Older versions indexed Memory but stored no Experience vectors.
                        await connection.exec_driver_sql("DELETE FROM pc_experience_embeddings")
                    else:
                        await connection.exec_driver_sql(
                            "DELETE FROM pc_experience_embeddings WHERE channel='resolution'"
                        )

            async def authorize(scopes: tuple[str, ...]) -> None:
                assert scopes == (scope,)

            assert runtime.archive is not None
            await runtime.archive.export([scope], archive, authorize=authorize)

        embedding = _ExperienceEmbedding()
        with pytest.raises(ArtifactSearchUnavailable, match=r"archive export.*source version's CLI") as failed:
            async with open_builtin_runtime(config, embedding_model=embedding):
                pytest.fail("incomplete vectors must block standalone startup")
        assert failed.value.family == "experience"
        assert not embedding.documents and not embedding.queries

        if history == "text-only":
            async with open_builtin_runtime(config) as runtime:
                result = await runtime.artifacts.for_scope(scope).search("experience", {"query": "rollback"})
                assert [match.artifact_ref for match in result.matches] == [original]

        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), embedding_model=embedding) as target:
            assert target.archive is not None
            await target.archive.restore(archive)
            result = await target.artifacts.for_scope(scope).search(
                "experience", {"query": "rollback", "mode": "vector"}
            )
            assert [match.artifact_ref for match in result.matches] == [original]

    asyncio.run(scenario())


def test_experience_hybrid_uses_deployment_recall_channel_weights() -> None:
    async def run(fts_weight: float, vector_weight: float) -> tuple[str, str, str]:
        config = BuiltinConfig(
            database=SQLiteConfig(),
            runtime=RuntimeConfig(recall_fts_weight=fts_weight, recall_vector_weight=vector_weight),
        )
        async with open_builtin_runtime(config, embedding_model=_ExperienceEmbedding()) as runtime:
            scope = await _scope(runtime)
            lexical, _ = await _approve(runtime, scope, "experience", "rollback procedure")
            semantic, _ = await _approve(runtime, scope, "experience", "undo deployment")
            application = runtime.artifacts.for_scope(scope)
            hybrid = await application.search("experience", {"query": "rollback", "mode": "hybrid"})
            override = await application.search(
                "experience",
                {
                    "query": "rollback",
                    "mode": "hybrid",
                    "fusion": {"method": "rrf", "params": {"weights": {"text": 3}}},
                },
            )
            prepared = await runtime.context.for_scope(scope).prepare(
                PrepareContextRequest(
                    query="rollback",
                    assembly=ContextAssembly(sections=(ContextAssemblySection(family="experience", limit=1),)),
                )
            )
            assert isinstance(prepared, PreparedContext) and prepared.content is not None
            labels = {lexical.artifact_id: "lexical", semantic.artifact_id: "semantic"}
            top_prepare = "lexical" if "rollback procedure" in prepared.content else "semantic"
            return (
                labels[hybrid.matches[0].artifact_ref.artifact_id],
                top_prepare,
                labels[override.matches[0].artifact_ref.artifact_id],
            )

    assert asyncio.run(run(3.0, 1.0)) == ("lexical", "lexical", "lexical")
    assert asyncio.run(run(1.0, 3.0)) == ("semantic", "semantic", "lexical")


def test_experience_dual_vectors_match_trigger_and_resolution_independently() -> None:
    from powercontext.builtin.artifacts.experience import (
        ExperienceContent,
        FailureRecord,
        FailureSignature,
        FailureVerification,
        experience_embedding_texts,
    )
    from powercontext.builtin.records import ArtifactWrite

    class OrthogonalEmbedding:
        profile = EmbeddingProfile(profile_id="experience-dual", model="fixture", dimension=3)

        def __init__(self) -> None:
            self.documents: list[str] = []
            self.queries: list[str] = []

        async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            self.documents.extend(texts)
            vectors = []
            for item in texts:
                if "socket reset" in item:
                    vectors.append((1.0, 0.0, 0.0))
                elif "exponential backoff" in item:
                    vectors.append((0.0, 0.0, 1.0))
                else:
                    vectors.append((0.0, 1.0, 0.0))
            return EmbeddingResult(vectors=tuple(vectors))

        async def embed_query(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            self.queries.extend(texts)
            if texts in {("exponential backoff",), ("network outage",)}:
                return EmbeddingResult(vectors=((0.6, 0.0, 0.8),))
            return EmbeddingResult(
                vectors=tuple((1.0, 0.0, 0.0) if "socket" in item else (0.0, 0.0, 1.0) for item in texts)
            )

    content_with_failure = ExperienceContent(
        situation="connection dropped",
        action="switch pool",
        outcome="recovered",
        lesson="check pool health",
        failure=FailureRecord(
            signature=FailureSignature(recall_cue="socket reset", symptom="ECONNRESET"),
            repair_surface="working_state",
            verification=FailureVerification(condition="pool healthy", check_subject="healthcheck"),
        ),
    )
    texts = experience_embedding_texts(content_with_failure)
    assert texts == {
        "trigger": "socket reset\nECONNRESET\nconnection dropped",
        "resolution": "check pool health\nswitch pool\nrecovered",
    }

    async def scenario() -> None:
        embedding = OrthogonalEmbedding()
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), embedding_model=embedding) as runtime:
            scope = await _scope(runtime)
            trigger_hit = await runtime.records.for_scope(scope).create_artifact(
                "experience", ArtifactWrite(content=content_with_failure.model_dump(mode="json"))
            )
            resolution_hit = await runtime.records.for_scope(scope).create_artifact(
                "experience",
                ArtifactWrite(
                    content={
                        "situation": "rate limited",
                        "action": "retry with jitter",
                        "outcome": "succeeded",
                        "lesson": "use exponential backoff",
                    }
                ),
            )
            application = runtime.artifacts.for_scope(scope)
            by_trigger = await application.search(
                "experience", {"query": "socket error", "mode": "vector", "include_scores": True}
            )
            assert [match.artifact_ref for match in by_trigger.matches] == [
                ArtifactRef(family="experience", artifact_id=trigger_hit.artifact_id, revision=trigger_hit.revision)
            ]
            assert by_trigger.matches[0].channel_scores is not None
            assert set(by_trigger.matches[0].channel_scores) == {"trigger_vector"}
            assert by_trigger.matches[0].channel_scores["trigger_vector"].raw == 0.0

            by_resolution = await application.search(
                "experience", {"query": "backoff strategy", "mode": "vector", "include_scores": True}
            )
            assert [match.artifact_ref for match in by_resolution.matches] == [
                ArtifactRef(
                    family="experience", artifact_id=resolution_hit.artifact_id, revision=resolution_hit.revision
                )
            ]
            assert by_resolution.matches[0].channel_scores is not None
            assert set(by_resolution.matches[0].channel_scores) == {"resolution_vector"}
            assert by_resolution.matches[0].channel_scores["resolution_vector"].raw == 0.0

            # The same query matches both records. Excluding one ranking leaves the other at full weight.
            for disabled, expected in (("resolution_vector", trigger_hit), ("trigger_vector", resolution_hit)):
                result = await application.search(
                    "experience",
                    {
                        "query": "exponential backoff",
                        "mode": "vector",
                        "fusion": {"method": "rrf", "params": {"weights": {disabled: 0}}},
                    },
                )
                assert [match.artifact_ref.artifact_id for match in result.matches] == [expected.artifact_id]
                assert result.matches[0].retrieval_score == 1.0

            searcher = runtime._experience_hybrid_searcher
            assert searcher is not None
            request = ExperienceSearchRequest(query="exponential backoff", mode="hybrid")
            ranked = await searcher.search(scope, request)
            # The first hit leads text and resolution. The second leads trigger alone.
            assert [hit.retrieval_score for hit in ranked.hits] == pytest.approx([0.75, 0.25])
            assert [hit.relevance for hit in ranked.hits] == pytest.approx([0.8, 0.6])
            no_vector_weight = ExperienceSearchRequest.model_validate({
                "query": request.query,
                "mode": "hybrid",
                "fusion": {"method": "rrf", "params": {"weights": {"trigger_vector": 0, "resolution_vector": 0}}},
            })
            lexical = await searcher.search(scope, no_vector_weight)
            assert len(lexical.hits) == 1 and lexical.hits[0].relevance is None
            assert "resolution_vector" in (lexical.hits[0].channel_scores or {})

            # Two matches at 0.6 outrank the single 0.8 match when neither record matches the text.
            both = await runtime.records.for_scope(scope).create_artifact(
                "experience",
                ArtifactWrite(
                    content={
                        "situation": "socket reset during failover",
                        "action": "reconnect",
                        "outcome": "traffic restored",
                        "lesson": "reconnect after a socket reset",
                    }
                ),
            )
            query = "network outage"
            result = await application.search("experience", {"query": query, "mode": "hybrid", "limit": 1})
            assert result.matches[0].artifact_ref.artifact_id == both.artifact_id
            embedding.queries.clear()
            prepared = await runtime.context.for_scope(scope).prepare(
                PrepareContextRequest(
                    query=query,
                    assembly=ContextAssembly(sections=(ContextAssemblySection(family="experience", limit=1),)),
                )
            )
            assert isinstance(prepared, PreparedContext) and prepared.content is not None
            assert "socket reset during failover" in prepared.content
            assert embedding.queries == [query]

    asyncio.run(scenario())


def test_experience_reuses_query_across_scopes_while_atomic_vectors_are_pending() -> None:
    from powercontext.builtin.persistence.vector_backfill import BackfillState

    async def scenario() -> None:
        embedding = _ExperienceEmbedding()
        async with open_builtin_runtime(BuiltinConfig(), embedding_model=embedding) as runtime:
            shared = await _scope(runtime)
            await _approve(runtime, shared, "experience", "undo deployment")
            assert runtime.scopes is not None and runtime.vector_readiness is not None
            main = await runtime.scopes.create(
                ScopeDraft(title="Main", summary="References", idempotency_key="main", context_references=(shared,))
            )
            runtime.vector_readiness.publish(
                BackfillState(family="atomic-memory", profile_fingerprint="fixture", status="running")
            )
            result = await runtime.context.for_scope(main.scope_id).prepare(PrepareContextRequest(query=" rollback "))
            assert isinstance(result, PreparedContext)
            assert result.content is not None and "undo deployment" in result.content
            assert embedding.queries == ["rollback"]

    asyncio.run(scenario())


@pytest.mark.parametrize(("alignment", "max_rounds", "expected_round"), [(0.0, 2, 0), (0.12, 1, 0), (0.12, 2, 2)])
def test_prepare_only_expands_for_reachable_experience_hits(alignment, max_rounds, expected_round) -> None:
    class QueryEmbedding(_ExperienceEmbedding):
        async def embed_query(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            return EmbeddingResult(vectors=((1.0, alignment, 0.0),))

    async def scenario() -> None:
        config = BuiltinConfig(runtime=RuntimeConfig(recall_gate_enabled=True, recall_gate_max_rounds=max_rounds))
        async with open_builtin_runtime(config, embedding_model=QueryEmbedding()) as runtime:
            scope = await _scope(runtime)
            await _approve(runtime, scope, "experience", "ordinary bicycle")
            result = await runtime.context.for_scope(scope).prepare(
                PrepareContextRequest(query="rollback", include_receipt=True)
            )
            assert isinstance(result, PreparedContext) and result.receipt is not None
            assert max(group.round for group in result.receipt.retrieval.searches) == expected_round
            assert ("ordinary bicycle" in (result.content or "")) == (expected_round == 2)

    asyncio.run(scenario())


@pytest.mark.parametrize("extra_channel", ["resolution_vector", "text"])
def test_prepare_recovers_experience_that_can_gain_another_channel(extra_channel) -> None:
    from powercontext.builtin.records import ArtifactWrite

    class Embedding(_ExperienceEmbedding):
        async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            vectors = {
                "ordinary": (1.0, 0.0, 0.0),
                "hidden": (1.0, 2.0, 0.0),
                "special": (1.0, 5.0, 0.0),
            }
            return EmbeddingResult(vectors=tuple(vectors.get(t.split()[0], (0.0, 1.0, 0.0)) for t in texts))

    async def scenario() -> None:
        embedding = Embedding()
        config = BuiltinConfig(runtime=RuntimeConfig(recall_gate_enabled=True))
        async with open_builtin_runtime(config, embedding_model=embedding) as runtime:
            scope = await _scope(runtime)
            writer = runtime.records.for_scope(scope)
            # Eight trigger-only hits fill the initial window. The ninth can win on two channels.
            for i in range(9):
                situation = f"ordinary {i}" if i < 8 else "hidden"
                if i == 8 and extra_channel == "text":
                    situation += " rollback"
                lesson = "special" if i == 8 and extra_channel == "resolution_vector" else "inspect"
                await writer.create_artifact(
                    "experience",
                    ArtifactWrite(
                        content={"situation": situation, "lesson": lesson, "action": "check", "outcome": "done"}
                    ),
                )
            request = PrepareContextRequest(
                query="rollback deployment migration",
                assembly=ContextAssembly(sections=(ContextAssemblySection(family="experience", limit=2),)),
                include_receipt=True,
            )
            result = await runtime.context.for_scope(scope).prepare(request)
            assert isinstance(result, PreparedContext) and result.receipt is not None
            assert [group.round for group in result.receipt.retrieval.searches] == [0, 1]
            assert "hidden" in (result.content or "")
            assert embedding.queries == [request.query]

    asyncio.run(scenario())


def test_prepare_shares_query_embedding_failure_only_within_one_request() -> None:
    async def scenario() -> None:
        embedding = _ExperienceEmbedding()
        async with open_builtin_runtime(BuiltinConfig(), embedding_model=embedding) as runtime:
            scope = await _scope(runtime)
            request = PrepareContextRequest(query="rollback", include_receipt=True)
            embedding.unavailable = True
            result = await runtime.context.for_scope(scope).prepare(request)
            assert isinstance(result, PreparedContext) and result.receipt is not None
            assert embedding.queries == [request.query]
            assert {s.family: (s.mode, s.fallback_reason) for s in result.receipt.retrieval.searches} == {
                "atomic-memory": ("fts", "inference_unavailable"),
                "experience": ("fts", "reused_fts_fallback"),
                "topic-memory": ("fts", "reused_fts_fallback"),
            }
            embedding.unavailable = False
            result = await runtime.context.for_scope(scope).prepare(request)
            assert isinstance(result, PreparedContext) and result.receipt is not None
            assert embedding.queries == [request.query, request.query]
            assert all(s.mode == "hybrid" for s in result.receipt.retrieval.searches)

    asyncio.run(scenario())


def test_experience_expansion_reports_reused_fts_fallback() -> None:
    async def scenario() -> None:
        embedding = _ExperienceEmbedding()
        config = BuiltinConfig(runtime=RuntimeConfig(recall_gate_enabled=True))
        async with open_builtin_runtime(config, embedding_model=embedding) as runtime:
            scope = await _scope(runtime)
            await _approve(runtime, scope, "experience", "rollback")
            embedding.unavailable = True
            request = PrepareContextRequest(
                query="rollback deployment migration",
                assembly=ContextAssembly(sections=(ContextAssemblySection(family="experience", limit=2),)),
                include_receipt=True,
            )
            result = await runtime.context.for_scope(scope).prepare(request)
            assert isinstance(result, PreparedContext) and result.receipt is not None
            searches = result.receipt.retrieval.searches
            assert [(group.round, group.mode, group.fallback_reason) for group in searches] == [
                (0, "fts", "inference_unavailable"),
                (1, "fts", "reused_fts_fallback"),
            ]
            assert embedding.queries == [request.query]

    asyncio.run(scenario())


def test_experience_hybrid_prepare_falls_back_on_unavailability() -> None:
    async def scenario() -> None:
        request = {"query": "rollback", "mode": "hybrid"}
        embedding = _ExperienceEmbedding()
        config = BuiltinConfig(database=SQLiteConfig())
        async with open_builtin_runtime(config, embedding_model=embedding) as runtime:
            scope = await _scope(runtime)
            await _approve(runtime, scope, "experience", "undo deployment")
            await _approve(runtime, scope, "experience", "rollback procedure")
            prepare = PrepareContextRequest(
                query="rollback",
                assembly=ContextAssembly(sections=(ContextAssemblySection(family="experience", limit=2),)),
                include_receipt=True,
            )
            result = await runtime.context.for_scope(scope).prepare(prepare)
            assert isinstance(result, PreparedContext)
            assert result.content is not None and "undo deployment" in result.content
            assert result.receipt is not None
            assert any(
                group.family == "experience" and group.mode == "hybrid" for group in result.receipt.retrieval.searches
            )

            embedding.unavailable = True
            with pytest.raises(InferenceUnavailableError):
                await runtime.artifacts.for_scope(scope).search("experience", request)
            fallback = await runtime.context.for_scope(scope).prepare(prepare)
            assert isinstance(fallback, PreparedContext)
            assert fallback.content is not None and "rollback procedure" in fallback.content
            assert "undo deployment" not in fallback.content
            assert fallback.receipt is not None
            assert any(
                group.family == "experience"
                and group.mode == "fts"
                and group.fallback_reason == "inference_unavailable"
                for group in fallback.receipt.retrieval.searches
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("family", ["experience", "skill"])
def test_public_lexical_search_returns_current_exact_artifacts_and_true_scores(family: str) -> None:
    async def scenario() -> None:
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig())) as runtime:
            scope = await _scope(runtime)
            first, _ = await _approve(runtime, scope, family, "oldmarker")
            current, source = await _approve(runtime, scope, family, "currentmarker", first)
            application = runtime.artifacts.for_scope(scope)
            outcome = await application.search(family, {"query": "currentmarker", "limit": 200, "include_scores": True})
            assert outcome.artifacts is not None
            assert tuple(match.artifact_ref for match in outcome.matches) == (current,)
            assert tuple(artifact.as_ref() for artifact in outcome.artifacts) == (current,)
            artifact = outcome.artifacts[0]
            exact = (
                await runtime.experience.for_scope(scope).get(GetExperienceRequest(artifact=current))
                if family == "experience"
                else await runtime.skill.for_scope(scope).get(GetSkillRequest(artifact=current))
            )
            assert artifact == exact
            assert artifact.lineage.sources == (source,)
            assert artifact.lineage.artifacts == (first,)
            channel = outcome.matches[0].channel_scores
            assert channel is not None
            assert channel["text"].metric == "sqlite_bm25"
            assert channel["text"].raw < 0
            assert 0 < outcome.matches[0].retrieval_score < 1
            plain = await application.search(family, {"query": "currentmarker", "limit": 200})
            assert tuple(match.artifact_ref for match in plain.matches) == (current,)
            assert plain.artifacts == outcome.artifacts
            assert (await application.search(family, {"query": "oldmarker"})).matches == ()
            excluded = await application.search(family, {"query": "currentmarker", "min_score": 1})
            assert excluded.matches == ()
            assert excluded.artifacts == ()
            with pytest.raises(ValidationError):
                await application.search(family, {"query": "currentmarker", "filters": {"unknown": True}})
            with pytest.raises(ValidationError):
                await application.search(family, {"query": "currentmarker", "limit": 201})
            with pytest.raises(ScopeNotFoundError):
                await runtime.artifacts.for_scope("missing-scope").search(family, {"query": "currentmarker"})

    asyncio.run(scenario())


@pytest.mark.parametrize("family", ["experience", "skill"])
@pytest.mark.parametrize("custom_index", [False, True])
def test_public_lexical_search_reports_disabled_index_while_legacy_stays_empty(family: str, custom_index: bool) -> None:
    class DisabledIndex(SQLiteExperienceFTSIndex):
        families = frozenset()

    async def scenario() -> None:
        from powercontext.builtin.runtime.experience_search import ExperienceArtifactSearcher
        from powercontext.builtin.runtime.skill_search import SkillArtifactSearcher

        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as contexts:
            index = DisabledIndex() if custom_index else NoExperienceIndex()
            service = ArtifactSearchService(known_families={family})
            if family == "experience":
                service.register(ExperienceArtifactSearcher(contexts.database, contexts.repositories.artifacts, index))
            else:
                service.register(SkillArtifactSearcher(contexts.database, contexts.repositories.artifacts, index))
            with pytest.raises(ArtifactSearchUnsupported):
                await service.search("project", family, {"query": "client"})
            async with contexts.database.transaction() as connection:
                assert await index.search(connection, "project", "experience", "", 500) == ()
                assert await index.search(connection, "project", "skill", "", 500) == ()

    asyncio.run(scenario())


class _UnusedProvider:
    async def get(self, scope_id: str, /) -> Any:
        raise AssertionError(scope_id)


class _Scopes:
    async def get(self, scope_id: str, /) -> ScopeDescriptor:
        return ScopeDescriptor(scope_id=scope_id, title="Test", summary="Test scope", version=1)


def test_runtime_facade_preserves_custom_family_outcome_and_optional_injection() -> None:
    class CustomContent(BaseModel):
        title: str

    class CustomArtifact(Artifact[CustomContent]):
        family: ClassVar[str] = "custom"

    artifact = CustomArtifact(artifact_id="custom", revision=1, content=CustomContent(title="value"))
    supplied_context = ArtifactSearchExecutionContext(principal=object())
    seen_contexts: list[ArtifactSearchExecutionContext | None] = []

    @dataclass
    class Outcome:
        matches: tuple[ArtifactSearchMatch, ...] = (ArtifactSearchMatch(artifact.as_ref(), 0.5),)
        artifacts: tuple[CustomArtifact, ...] = (artifact,)
        extra: str = "preserved"

    class Searcher:
        family = "custom"
        request_type = ArtifactSearchQuery

        async def search(
            self,
            scope_id: str,
            request: ArtifactSearchQuery,
            /,
            *,
            execution_context: ArtifactSearchExecutionContext | None = None,
        ) -> Outcome:
            assert scope_id == "project" and request.query == "value"
            seen_contexts.append(execution_context)
            return Outcome()

    async def scenario() -> None:
        service = ArtifactSearchService(known_families={"custom"})
        service.register(Searcher())
        async with BuiltinRuntime(
            provider=_UnusedProvider(),
            capabilities=RuntimeCapabilities(memory_extraction=False, memory_search_modes=()),
            scope_application=cast(Any, _Scopes()),
            artifact_search=service,
        ) as runtime:
            result = await runtime.artifacts.for_scope("project").search("custom", {"query": "value"})
            assert isinstance(result, Outcome)
            assert result.extra == "preserved"
            await runtime.artifacts.for_scope("project").search(
                "custom", {"query": "value"}, execution_context=supplied_context
            )
            assert seen_contexts[0] is None
            assert seen_contexts[1] is supplied_context
        async with BuiltinRuntime(
            provider=_UnusedProvider(),
            capabilities=RuntimeCapabilities(memory_extraction=False, memory_search_modes=()),
            scope_application=cast(Any, _Scopes()),
        ) as runtime:
            assert await runtime.skill.for_scope("project").search("", 500) == ()
            with pytest.raises(ArtifactSearchUnsupported):
                await runtime.artifacts.for_scope("project").search("custom", {"query": "value"})

    asyncio.run(scenario())


@pytest.mark.parametrize("include_scores", [False, True])
def test_public_experience_requires_raw_metadata_even_when_scores_are_hidden(include_scores: bool) -> None:
    from powercontext.builtin.runtime.experience_search import ExperienceArtifactSearcher

    class Index(SQLiteExperienceFTSIndex):
        async def search(self, *_args: Any, **_kwargs: Any) -> tuple[dict[str, Any], ...]:
            return (
                {
                    "family": "experience",
                    "artifact_id": "missing-raw",
                    "revision": 1,
                    "content": _content("experience", "needle").model_dump_json().encode(),
                },
            )

    async def scenario() -> None:
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as contexts:
            service = ArtifactSearchService(known_families={"experience"})
            service.register(ExperienceArtifactSearcher(contexts.database, contexts.repositories.artifacts, Index()))
            with pytest.raises(InvalidSearchScore):
                await service.search("project", "experience", {"query": "needle", "include_scores": include_scores})

    asyncio.run(scenario())


def test_skill_library_preserves_combined_window_whole_query_and_active_order() -> None:
    skills = tuple(
        Skill(
            artifact_id=key,
            revision=1,
            content=SkillContent(name=key, description=text, instructions="check", validation=("Validate",)),
        )
        for key, text in (
            ("a-active", "needle phrase"),
            ("b-deprecated", "needle phrase"),
            ("c-deprecated", "needle and phrase"),
            ("y-active", "needle phrase"),
            ("z-deprecated", "needle phrase"),
        )
    )
    governance = {
        skill.artifact_id: ArtifactGovernance(
            artifact=skill.as_ref(),
            governance_generation=0,
            lifecycle_state=ArtifactLifecycleState.ACTIVE
            if skill.artifact_id.endswith("active")
            else ArtifactLifecycleState.DEPRECATED,
        )
        for skill in skills
    }

    async def recall(_scope: str, query: str, limit: int):
        assert query == "needle phrase"
        return tuple(
            SkillSearchHit(artifact_ref=skill.as_ref(), content=skill.content) for skill in (skills[3], skills[0])
        )

    async def lister(_scope: str, include_deprecated: bool, limit: int):
        return tuple(
            (skill, governance[skill.artifact_id])
            for skill in skills
            if include_deprecated or governance[skill.artifact_id].lifecycle_state is ArtifactLifecycleState.ACTIVE
        )[:limit]

    async def reader(_scope: str, key: str):
        return governance[key]

    class Review:
        async def get_skill(self, ref: ArtifactRef):
            return next(skill for skill in skills if skill.as_ref() == ref)

    async def scenario() -> None:
        async with BuiltinRuntime(
            provider=_UnusedProvider(),
            capabilities=RuntimeCapabilities(memory_extraction=False, memory_search_modes=()),
            scope_application=cast(Any, _Scopes()),
            skill_recall=recall,
            skill_lister=lister,
            skill_governance_reader=reader,
            review_service=cast(Any, lambda _scope: Review()),
        ) as runtime:
            scoped = runtime.skill.for_scope("project")
            values = await scoped.search_library("  needle phrase  ", 3, include_deprecated=True)
            assert tuple(skill.artifact_id for skill, _ in values) == ("y-active", "a-active", "b-deprecated")
            assert tuple(
                skill.artifact_id for skill, _ in await scoped.search_library("", 2, include_deprecated=True)
            ) == ("a-active", "b-deprecated")
            assert tuple(
                skill.artifact_id
                for skill, _ in await scoped.search_library("needle phrase", 3, include_deprecated=False)
            ) == ("y-active", "a-active")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("family", "fusion"), [("experience", None), ("experience", {"method": "rrf"}), ("skill", None)]
)
def test_public_search_missing_selected_revision_is_an_internal_contract_failure(family: str, fusion) -> None:
    from powercontext.builtin.runtime.experience_search import ExperienceArtifactSearcher
    from powercontext.builtin.runtime.skill_search import SkillArtifactSearcher

    class Index(SQLiteExperienceFTSIndex):
        async def search(self, *_args: Any, **_kwargs: Any) -> tuple[dict[str, Any], ...]:
            return (
                {
                    "family": family,
                    "artifact_id": "missing-selected-revision",
                    "revision": 1,
                    "content": None,
                    "raw_score": -1.0,
                    "score_metric": "sqlite_bm25",
                },
            )

    async def scenario() -> None:
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as contexts:
            service = ArtifactSearchService(known_families={family})
            searcher = ExperienceArtifactSearcher if family == "experience" else SkillArtifactSearcher
            service.register(searcher(contexts.database, contexts.repositories.artifacts, Index()))
            with pytest.raises(ArtifactSearchContractError):
                await service.search("project", family, {"query": "needle", **({"fusion": fusion} if fusion else {})})

    asyncio.run(scenario())
