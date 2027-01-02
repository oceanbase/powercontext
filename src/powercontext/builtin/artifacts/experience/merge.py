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

"""Experience content and current-index adapter for the shared merge service."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import ArtifactLineage, ArtifactRef
from powercontext.builtin.artifacts.experience.models import Experience, ExperienceContent, ExperienceDraft
from powercontext.builtin.artifacts.experience.search import experience_search_text
from powercontext.builtin.artifacts.merge_models import ArtifactMergeRecord, ArtifactMergeRelationError
from powercontext.builtin.persistence.experience_index import ExperienceIndex
from powercontext.builtin.persistence.experience_projection import ExperienceProjection, ExperienceProjectionPublisher


class ExperienceMergeAdapter:
    """Accept direct Sources and exact in-Scope Artifacts as explicit merge evidence.

    Legacy Memory citations and publication lineage remain supported by their
    existing writers and exact reads; this adapter rejects them on new writes.
    Stored historical content is restored through precise Artifact references.
    """

    family = Experience.family

    def __init__(self, index: ExperienceIndex, publisher: ExperienceProjectionPublisher | None = None) -> None:
        self.index = index
        self.publisher = publisher or ExperienceProjectionPublisher(index)

    def draft(
        self,
        content: Any,
        lineage: ArtifactLineage,
        *,
        merge_inputs: tuple[ArtifactRef, ...] = (),
        historical: bool = False,
    ) -> ExperienceDraft:
        if lineage.publication_source is not None:
            raise ArtifactMergeRelationError("Experience accepts direct Sources and exact in-Scope Artifacts")  # noqa: TRY003
        return ExperienceDraft(
            content=ExperienceContent.model_validate(content), sources=lineage.sources, artifacts=lineage.artifacts
        )

    async def prepare(self, content: Any) -> ExperienceProjection:
        return await self.publisher.prepare(ExperienceContent.model_validate(content))

    def validate_prepared(self, prepared: Any) -> None:
        if not isinstance(prepared, ExperienceProjection):
            raise ArtifactMergeRelationError("Experience publication requires prepared searchable text")  # noqa: TRY003

    async def publish(
        self,
        connection: AsyncConnection,
        scope_id: str,
        record: ArtifactMergeRecord,
        prepared: Any,
        execution_context: Any,
    ) -> None:
        experience = cast(Experience, record.artifact)
        if type(experience) is not Experience or prepared.input_text != experience_search_text(experience.content):
            raise ArtifactMergeRelationError("Experience projection does not match its exact content")  # noqa: TRY003
        await self.publisher.publish(connection, scope_id, experience, prepared)

    async def publish_many(
        self,
        connection: AsyncConnection,
        scope_id: str,
        records: Sequence[tuple[ArtifactMergeRecord, Any]],
        execution_context: Any,
    ) -> None:
        for record, prepared in records:
            await self.publish(connection, scope_id, record, prepared, execution_context)

    async def remove(self, connection: AsyncConnection, scope_id: str, artifact_id: str) -> None:
        await self.publisher.remove(connection, scope_id, artifact_id)
