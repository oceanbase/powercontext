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

"""Text, vector and hybrid recall over approved Experience heads."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from time import perf_counter
from typing import Literal, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext._logging import log_safely
from powercontext.artifacts import ArtifactRef
from powercontext.artifacts.fusion import FusionCandidate, FusionChannel, FusionSelection, fuse
from powercontext.artifacts.search import (
    ArtifactSearchContractError,
    ArtifactSearchExecutionContext,
    ArtifactSearchMatch,
    ArtifactSearchUnsupported,
    ChannelScore,
)
from powercontext.builtin.artifacts.experience import (
    Experience,
    ExperienceSearchHit,
    ExperienceSearchOutcome,
    ExperienceSearchRequest,
)
from powercontext.builtin.artifacts.experience.search import (
    EXPERIENCE_VECTOR_RANKINGS,
    MAX_EXPERIENCE_CHANNEL_CANDIDATES,
)
from powercontext.builtin.artifacts.memory.canonical import canonical_embedding
from powercontext.builtin.artifacts.memory.models import EmbeddingProfile, MemoryQueryEmbedding
from powercontext.builtin.artifacts.search import (
    DEFAULT_ADMISSION_FLOOR,
    DEFAULT_RECALL_CHANNEL_WEIGHTS,
    AdmissionCounts,
    AdmissionFloor,
    RecallChannelWeights,
    fts_query_requirements,
    fts_required_matches,
    unit_l2_cosine_similarity,
)
from powercontext.builtin.authz import AccessDeniedError
from powercontext.builtin.inference import (
    EmbeddingModel,
    EmbeddingResult,
    InferenceError,
    InferenceTimeoutError,
    InferenceUnavailableError,
    InvalidInferenceOutputError,
)
from powercontext.builtin.inference.protocols import embed_query
from powercontext.builtin.persistence.artifacts import ArtifactRepository
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import RepositoryNotFoundError
from powercontext.builtin.persistence.experience_index import ExperienceIndex, experience_search_hits
from powercontext.builtin.persistence.experience_vectors import ExperienceVectorIndex
from powercontext.builtin.persistence.tables import ARTIFACT_HEADS_TABLE
from powercontext.builtin.processing_diagnostics import (
    is_context_overflow,
    safe_classify_processing_error,
    safe_log_fields,
)
from powercontext.builtin.runtime.vector_readiness import VectorNotReadyError, VectorReadiness
from powercontext.builtin.sources import validate_scope_id

logger = logging.getLogger(__name__)

_Identity = tuple[str, int]


@dataclass
class _EmbeddingAttempt:
    timeout_seconds: float | None = None
    calls: int = 0
    waited: float = 0.0
    query: MemoryQueryEmbedding | None = None

    async def run(self, request: Callable[[], Awaitable[EmbeddingResult]]) -> EmbeddingResult:
        remaining = None if self.timeout_seconds is None else self.timeout_seconds - self.waited
        if remaining is not None and remaining <= 0:
            raise TimeoutError
        self.calls += 1
        started = perf_counter()
        try:
            async with asyncio.timeout(remaining):
                return await request()
        finally:
            self.waited += perf_counter() - started


class ExperienceArtifactSearcher:
    """Own Experience request controls and exact final-result reads."""

    family = Experience.family
    request_type = ExperienceSearchRequest

    def __init__(
        self,
        database: AsyncDatabase,
        artifacts: ArtifactRepository,
        index: ExperienceIndex,
        *,
        embedding_model: EmbeddingModel | None = None,
        vector_index: ExperienceVectorIndex | None = None,
        vector_readiness: VectorReadiness | None = None,
        recall_channel_weights: RecallChannelWeights = DEFAULT_RECALL_CHANNEL_WEIGHTS,
    ) -> None:
        self._database = database
        self._artifacts = artifacts
        self._index = index
        self.embedding_model = embedding_model
        self._profile = None if embedding_model is None else embedding_model.profile.model_copy()
        self._vector_index = vector_index
        self._vector_readiness = vector_readiness
        self.recall_channel_weights = recall_channel_weights

    def _default_weights(self, mode: str) -> dict[str, float]:
        if mode != "hybrid":
            return {}
        share = self.recall_channel_weights.vector / len(EXPERIENCE_VECTOR_RANKINGS)
        return {"text": self.recall_channel_weights.fts, **dict.fromkeys(EXPERIENCE_VECTOR_RANKINGS, share)}

    @property
    def hybrid_available(self) -> bool:
        return (
            self.family in self._index.families
            and self._vector_index is not None
            and self._vector_index.profile == self._profile
            and self.embedding_model is not None
            and self._profile == self.embedding_model.profile
            and self.embedding_model.profile.normalization == "unit"
        )

    async def search(
        self,
        scope_id: str,
        request: ExperienceSearchRequest,
        /,
        *,
        execution_context: ArtifactSearchExecutionContext | None = None,
    ) -> ExperienceSearchOutcome:
        if self.family not in self._index.families:
            raise ArtifactSearchUnsupported(self.family, field="mode")
        scope = validate_scope_id(scope_id)
        vector = None
        if request.mode in {"vector", "hybrid"}:
            try:
                vector = await self._query_vector(request.query, _EmbeddingAttempt(), execution_context)
            except VectorNotReadyError:
                async with self._read(scope, execution_context):
                    raise
            except TimeoutError as error:
                if isinstance(error, InferenceTimeoutError):
                    raise
                raise InferenceUnavailableError("embed", "Experience embedding request timed out") from None
            if vector is None:
                raise ArtifactSearchContractError(self.family, "explicit vector search requires embedding")
        if vector is not None or request.fusion is not None:
            return await self._rank(
                scope,
                request.query,
                vector,
                request.limit,
                request.admission.as_floor(),
                execution_context,
                request=request,
            )
        return await self._text(
            scope,
            request.query,
            request.limit,
            request.admission.as_floor(),
            execution_context,
            min_score=request.min_score,
            hydrate=True,
        )

    async def recall_hybrid(
        self,
        scope_id: str,
        query: str,
        limit: int,
        *,
        admission: AdmissionFloor | None,
        query_embedding: MemoryQueryEmbedding | None,
        allow_embedding: bool,
        embedding_timeout_seconds: float,
        execution_context: ArtifactSearchExecutionContext | None,
        recovery_admission: AdmissionFloor | None = None,
    ) -> ExperienceSearchOutcome:
        """Try bounded hybrid recall and read text when vectors or embedding are unavailable."""
        attempt = _EmbeddingAttempt(embedding_timeout_seconds, query=query_embedding)
        fallback = None
        try:
            vector = await self._query_vector(query, attempt, execution_context, allow_embedding=allow_embedding)
        except VectorNotReadyError:
            vector = None
        except (InferenceError, TimeoutError) as error:
            if not isinstance(error, (InferenceUnavailableError, TimeoutError)) and not is_context_overflow(error):
                raise
            fallback = "inference_timeout" if isinstance(error, TimeoutError) else "inference_unavailable"
            log_safely(
                logger,
                logging.WARNING,
                "Experience search fell back to FTS",
                extra={
                    "event": "experience.search.embedding_fallback",
                    "outcome": "fallback",
                    "mode": "fts",
                    "error_code": fallback,
                    "unit": "experience",
                    **safe_log_fields(safe_classify_processing_error(error)),
                },
            )
            vector = None
        if vector is None:
            outcome = await self._text(scope_id, query, limit, admission, execution_context)
        else:
            outcome = await self._rank(
                scope_id,
                query,
                vector,
                limit,
                admission or DEFAULT_ADMISSION_FLOOR,
                execution_context,
                recovery_admission=recovery_admission,
            )
        return replace(
            outcome,
            query_embedding=attempt.query,
            embedding_calls=attempt.calls,
            embedding_wait_seconds=attempt.waited,
            embedding_fallback=fallback,
        )

    @asynccontextmanager
    async def _read(self, scope: str, context: ArtifactSearchExecutionContext | None) -> AsyncIterator[AsyncConnection]:
        access = None if context is None else context.access
        if context is not None and access is None and not context.trusted_local:
            raise AccessDeniedError
        audit = nullcontext() if access is None else access.defer_decision_audit()
        # A readiness change during authorization must not enable vectors in an older read snapshot.
        with self._vector_readiness.capture() if self._vector_readiness is not None else nullcontext():
            async with audit, self._database.transaction(consistent_snapshot=True) as connection:
                if context is not None and access is not None:
                    # Pin business data before an external policy provider can consult a separate database.
                    await connection.execute(
                        select(ARTIFACT_HEADS_TABLE.c.artifact_id)
                        .where(ARTIFACT_HEADS_TABLE.c.scope_id == scope)
                        .limit(1)
                    )
                    await access.require_scope_read(
                        context.principal, scope, connection=connection, context=context.audit
                    )
                yield connection

    async def _text(
        self,
        scope: str,
        query: str,
        limit: int,
        admission: AdmissionFloor | None,
        execution_context: ArtifactSearchExecutionContext | None,
        *,
        min_score: float | None = None,
        hydrate: bool = False,
    ) -> ExperienceSearchOutcome:
        async with self._read(scope, execution_context) as connection:
            return await self._text_in_connection(
                connection, scope, query, limit, admission, min_score=min_score, hydrate=hydrate
            )

    async def _text_in_connection(
        self,
        connection: AsyncConnection,
        scope: str,
        query: str,
        limit: int,
        admission: AdmissionFloor | None,
        *,
        min_score: float | None = None,
        hydrate: bool = False,
    ) -> ExperienceSearchOutcome:
        rows = await self._index.search(connection, scope, "experience", query, limit, admission=admission)
        try:
            outcome = experience_search_hits(
                rows,
                query,
                limit,
                scope,
                admission=admission,
                min_score=min_score,
                require_scores=hydrate,
            )
            if not hydrate:
                return outcome
            by_ref = {
                (str(row["artifact_id"]), int(row["revision"])): row for row in rows if not row.get("is_rejected")
            }
            artifacts = await self._artifacts.decode_many(
                connection,
                scope,
                tuple(by_ref[(hit.artifact_ref.artifact_id, hit.artifact_ref.revision)] for hit in outcome.hits),
            )
        except RepositoryNotFoundError as error:
            raise ArtifactSearchContractError(self.family, "selected exact Artifact revision is missing") from error
        matches = tuple(
            ArtifactSearchMatch(hit.artifact_ref, cast(float, hit.retrieval_score), hit.channel_scores)
            for hit in outcome.hits
        )
        return replace(outcome, matches=matches, artifacts=cast(tuple[Experience, ...], artifacts))

    async def _query_vector(
        self,
        query: str,
        attempt: _EmbeddingAttempt,
        context: ArtifactSearchExecutionContext | None,
        *,
        allow_embedding: bool = True,
    ) -> tuple[float, ...] | None:
        if context is not None and context.access is None and not context.trusted_local:
            raise AccessDeniedError
        model, profile = self.embedding_model, self._profile
        if not self.hybrid_available or model is None or profile is None:
            raise ArtifactSearchUnsupported(self.family, field="mode")
        if self._vector_readiness is not None and self._vector_readiness.snapshot.experience.pending:
            raise VectorNotReadyError("experience")
        reuse = attempt.query if attempt.query is not None and attempt.query.embedding_profile == profile else None
        if reuse is None:
            if not allow_embedding:
                return None
            result = await attempt.run(partial(embed_query, model, (query,)))
            reuse = MemoryQueryEmbedding(_checked_embeddings(result, 1, profile)[0], profile)
            attempt.query = reuse
        return reuse.query_vector

    async def _rank(
        self,
        scope: str,
        query: str,
        vector: tuple[float, ...] | None,
        limit: int,
        admission: AdmissionFloor,
        context: ArtifactSearchExecutionContext | None,
        *,
        request: ExperienceSearchRequest | None = None,
        recovery_admission: AdmissionFloor | None = None,
    ) -> ExperienceSearchOutcome:
        mode = "hybrid" if request is None else request.mode
        if request is not None and request.fusion is not None:
            fusion = request.fusion
            weights = request.fusion_parameters().weights
        else:
            fusion = FusionSelection(method="rrf")
            weights = self._default_weights(mode)
        try:
            async with self._read(scope, context) as connection:
                return await self._rank_hybrid(
                    connection,
                    scope,
                    query,
                    vector,
                    limit,
                    admission,
                    None if request is None else request.min_score,
                    mode=mode,
                    fusion=fusion,
                    weights=weights,
                    recovery_admission=recovery_admission,
                )
        except RepositoryNotFoundError as error:
            raise ArtifactSearchContractError(self.family, "selected exact Artifact revision is missing") from error

    async def _rank_hybrid(
        self,
        connection: AsyncConnection,
        scope: str,
        query: str,
        query_vector: tuple[float, ...] | None,
        limit: int,
        admission: AdmissionFloor,
        min_score: float | None,
        *,
        mode: str,
        fusion: FusionSelection,
        weights: dict[str, float],
        recovery_admission: AdmissionFloor | None,
    ) -> ExperienceSearchOutcome:
        candidate_limit = max(32, limit * 4)
        if mode != "text":
            candidate_limit = min(MAX_EXPERIENCE_CHANNEL_CANDIDATES, candidate_limit)
        rows = (
            await self._index.search(connection, scope, "experience", query, candidate_limit, admission=admission)
            if mode != "vector"
            else ()
        )
        lexical = experience_search_hits(rows, query, candidate_limit, scope, admission=admission, require_scores=True)
        observed = {
            (str(row["artifact_id"]), int(row["revision"])) for row in rows if row.get("artifact_id") is not None
        }
        channels: dict[_Identity, dict[str, ChannelScore]] = {
            _identity(hit.artifact_ref): dict(hit.channel_scores or {}) for hit in lexical.hits
        }
        rankings: list[FusionChannel[_Identity]] = []
        if mode != "vector":
            text_ranking = tuple(
                FusionCandidate(_identity(hit.artifact_ref), rank) for rank, hit in enumerate(lexical.hits, 1)
            )
            rankings.append(FusionChannel("text", weights.get("text", 1.0), text_ranking))
        # Gaining a second channel can lift an already admitted revision above the fused cutoff.
        recoverable = False
        if (
            recovery_admission is not None
            and weights.get("text", 1.0) > 0
            and lexical.admission is not None
            and lexical.admission.may_recover
        ):
            terms, required = fts_query_requirements(query, floor=admission)
            recoverable = fts_required_matches(len(terms), floor=recovery_admission) < required
        semantic: dict[_Identity, float] = {}
        if self._vector_index is not None and query_vector is not None:
            for name, channel in EXPERIENCE_VECTOR_RANKINGS.items():
                weight = weights.get(name, 1.0)
                ranking = []
                distances = await self._vector_index.search(
                    connection, scope, query_vector, candidate_limit, channel=channel
                )
                for ref, distance in distances:
                    key = _identity(ref)
                    observed.add(key)
                    similarity = unit_l2_cosine_similarity(distance)
                    if similarity < admission.min_semantic_similarity:
                        if (
                            recovery_admission is not None
                            and weight > 0
                            and similarity >= recovery_admission.min_semantic_similarity
                        ):
                            recoverable = True
                        continue
                    ranking.append(FusionCandidate(key, len(ranking) + 1))
                    channels.setdefault(key, {})[name] = ChannelScore(distance, "l2_distance", False)
                    if weight > 0:
                        semantic[key] = max(semantic.get(key, -1.0), similarity)
                rankings.append(FusionChannel(name, weight, tuple(ranking)))
        fused = fuse(rankings, fusion, tie_break=lambda key: key)
        selected = tuple(hit for hit in fused if min_score is None or hit.score >= min_score)[:limit]
        matches = tuple(
            ArtifactSearchMatch(
                ArtifactRef(family=self.family, artifact_id=hit.key[0], revision=hit.key[1]),
                hit.score,
                channels[hit.key],
            )
            for hit in selected
        )
        artifacts = cast(
            tuple[Experience, ...],
            await self._artifacts.get_many(connection, scope, tuple(match.artifact_ref for match in matches)),
        )
        hits = tuple(
            ExperienceSearchHit(
                artifact_ref=match.artifact_ref,
                content=artifact.content,
                retrieval_score=match.retrieval_score,
                channel_scores=channels[_identity(match.artifact_ref)],
                relevance=semantic.get(_identity(match.artifact_ref)),
            )
            for match, artifact in zip(matches, artifacts, strict=True)
        )
        anonymous_rejections = sum(bool(row.get("is_rejected")) and row.get("artifact_id") is None for row in rows)
        rejected = len(observed - channels.keys()) + anonymous_rejections
        return ExperienceSearchOutcome(
            hits=hits,
            matches=matches,
            artifacts=artifacts,
            mode="fts" if mode == "text" else cast(Literal["vector", "hybrid"], mode),
            admission=AdmissionCounts(
                family=self.family,
                scope_id=scope,
                retrieved=len(channels) + rejected,
                admitted=len(channels),
                rejected=rejected,
                recoverable=None if recovery_admission is None else recoverable,
            ),
        )


def _identity(ref: ArtifactRef) -> _Identity:
    return ref.artifact_id, ref.revision


def _checked_embeddings(
    result: EmbeddingResult, count: int, profile: EmbeddingProfile
) -> tuple[tuple[float, ...], ...]:
    if len(result.vectors) != count:
        raise InvalidInferenceOutputError("embed", "provider returned the wrong vector count")
    try:
        return tuple(
            canonical_embedding(vector, dimension=profile.dimension, normalization=profile.normalization)
            for vector in result.vectors
        )
    except (ValueError, TypeError):
        raise InvalidInferenceOutputError("embed", "provider returned an invalid Experience vector") from None


__all__ = ["ExperienceArtifactSearcher"]
