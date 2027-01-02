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

"""Prepare Experience embeddings before publishing their transactional projections."""

import hashlib
from collections.abc import Callable
from contextlib import nullcontext

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.experience import (
    EXPERIENCE_VECTOR_CHANNELS,
    Experience,
    ExperienceContent,
    experience_embedding_texts,
    experience_search_text,
)
from powercontext.builtin.artifacts.memory.canonical import canonical_embedding
from powercontext.builtin.inference import EmbeddingModel, InvalidInferenceOutputError
from powercontext.builtin.inference.budget import EmbeddingBudget
from powercontext.builtin.inference.documents import embed_long_documents
from powercontext.builtin.inference.usage import UsageReporter, bind_usage_reporter
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.experience_index import ExperienceIndex
from powercontext.builtin.persistence.experience_vectors import ExperienceVectorEntry, ExperienceVectorIndex
from powercontext.builtin.statistics import ModelUsagePurpose


class ExperienceProjection(BaseModel):
    model_config = ConfigDict(frozen=True)

    content: ExperienceContent
    vectors: tuple[ExperienceVectorEntry, ...] = ()

    @property
    def input_text(self) -> str:
        return experience_search_text(self.content)


class ExperienceProjectionPublisher:
    def __init__(
        self,
        index: ExperienceIndex,
        vectors: ExperienceVectorIndex | None = None,
        model: EmbeddingModel | None = None,
        *,
        batch_size: int = 10,
        budget: EmbeddingBudget | None = None,
        usage_reporter: Callable[[str], UsageReporter] | None = None,
    ) -> None:
        self.index = index
        self.vectors = vectors
        self.model = model
        self.batch_size = batch_size
        self.budget = budget or EmbeddingBudget()
        self._usage_reporter = usage_reporter

    async def prepare(self, content: ExperienceContent, *, usage_scope_id: str | None = None) -> ExperienceProjection:
        return (await self.prepare_many((content,), usage_scope_id=usage_scope_id))[0]

    async def prepare_many(
        self, contents: tuple[ExperienceContent, ...], *, usage_scope_id: str | None = None
    ) -> tuple[ExperienceProjection, ...]:
        profile = None if self.vectors is None else self.vectors.profile
        if profile is None:
            return tuple(ExperienceProjection(content=content) for content in contents)
        model = self.model
        if model is None or model.profile != profile:
            raise InvalidInferenceOutputError("embed", "Experience embedding profile does not match index")
        channel_inputs: list[tuple[str, str, str]] = []
        for content in contents:
            texts = experience_embedding_texts(content)
            for channel in EXPERIENCE_VECTOR_CHANNELS:
                text_value = texts[channel]
                channel_inputs.append((channel, text_value, hashlib.sha256(text_value.encode()).hexdigest()))

        dimension, normalization = profile.dimension, profile.normalization

        async def request(batch: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
            result = await model.embed(batch)
            if len(result.vectors) != len(batch):
                raise InvalidInferenceOutputError("embed", "provider returned the wrong vector count")
            try:
                return tuple(
                    canonical_embedding(vector, dimension=dimension, normalization=normalization)
                    for vector in result.vectors
                )
            except (ValueError, TypeError):
                raise InvalidInferenceOutputError("embed", "provider returned an invalid Experience vector") from None

        with (
            bind_usage_reporter(
                self._usage_reporter(usage_scope_id), embedding_purpose=ModelUsagePurpose.EXPERIENCE_INDEXING
            )
            if self._usage_reporter is not None and usage_scope_id is not None
            else nullcontext()
        ):
            raw_vectors = await embed_long_documents(
                tuple(item[1] for item in channel_inputs),
                budget=self.budget,
                batch_size=self.batch_size,
                request=request,
            )
        width = len(EXPERIENCE_VECTOR_CHANNELS)
        return tuple(
            ExperienceProjection(
                content=content,
                vectors=tuple(
                    ExperienceVectorEntry(channel=channel, vector=vector, input_hash=input_hash)
                    for (channel, _, input_hash), vector in zip(
                        channel_inputs[index * width : (index + 1) * width],
                        raw_vectors[index * width : (index + 1) * width],
                        strict=True,
                    )
                ),
            )
            for index, content in enumerate(contents)
        )

    async def publish(
        self, connection: AsyncConnection, scope: str, experience: Experience, projection: ExperienceProjection
    ) -> None:
        await self.index.replace(connection, scope, experience)
        if self.vectors is not None:
            if not projection.vectors:
                await self.vectors.remove(connection, scope, experience.artifact_id)
            else:
                ref = experience.as_ref()
                await self.vectors.replace_many(connection, scope, [(ref, entry) for entry in projection.vectors])

    async def remove(self, connection: AsyncConnection, scope: str, artifact_id: str) -> None:
        await self.index.remove(connection, scope, artifact_id)
        if self.vectors is not None:
            await self.vectors.remove(connection, scope, artifact_id)

    async def restore_vectors(self, database: AsyncDatabase, *, scope_id: str) -> None:
        """Complete vector pairs for one restored Scope before the archive is marked ready."""
        vectors = self.vectors
        if vectors is None or vectors.profile is None:
            return
        experience_batch = max(1, self.batch_size // len(EXPERIENCE_VECTOR_CHANNELS))
        after = ""
        while True:
            async with database.transaction() as connection:
                batch = await vectors.missing(connection, experience_batch, scope_id=scope_id, after=after)
                if not batch:
                    await vectors.validate_current(connection, scope_id=scope_id)
                    return
            projections = await self.prepare_many(tuple(content for _, content in batch), usage_scope_id=scope_id)
            async with database.transaction() as connection:
                entries = [
                    (ref, entry)
                    for (ref, _), projection in zip(batch, projections, strict=True)
                    for entry in projection.vectors
                ]
                await vectors.replace_many(connection, scope_id, entries)
            after = batch[-1][0].artifact_id
