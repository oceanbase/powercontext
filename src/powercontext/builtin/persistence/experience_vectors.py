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

"""Shared exact-head identity and readiness for persistent Experience vectors."""

import hashlib
from abc import ABC, abstractmethod
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import FromClause

from powercontext.artifacts import ArtifactRef
from powercontext.artifacts.search import ArtifactSearchUnavailable
from powercontext.builtin.artifacts.experience import (
    EXPERIENCE_VECTOR_CHANNELS,
    EXPERIENCE_VECTOR_RECIPE,
    ExperienceContent,
)
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.persistence.codec import load_model, stored_bytes

REQUIRED_EXPERIENCE_CHANNELS_SQL = " UNION ALL ".join(
    f"SELECT '{channel}' AS channel" for channel in EXPERIENCE_VECTOR_CHANNELS
)
VALID_EXPERIENCE_CHANNELS_SQL = "(" + ", ".join(f"'{channel}'" for channel in EXPERIENCE_VECTOR_CHANNELS) + ")"

INSERT_EXPERIENCE_VECTOR_SQL = (
    "INSERT INTO pc_experience_embeddings "
    "(scope_id,artifact_id,channel,revision,profile_fingerprint,embedding_input_hash,embedding) "
    "SELECT scope_id,artifact_id,:channel,revision,:profile,:input_hash,:embedding FROM pc_artifact_heads "
    "WHERE scope_id=:scope AND family='experience' AND artifact_id=:artifact "
    "AND revision=:revision AND lifecycle_state='active' AND merged_into_id IS NULL "
)

# Native ANN reads this projection directly. Validate membership outside candidate selection.
ORPHAN_EXPERIENCE_VECTORS_SQL = (
    "SELECT 1 FROM pc_experience_embeddings p WHERE NOT EXISTS ("
    "SELECT 1 FROM pc_artifact_heads h WHERE h.scope_id=p.scope_id AND h.family='experience' "
    "AND h.artifact_id=p.artifact_id AND h.revision=p.revision AND h.lifecycle_state='active' AND h.merged_into_id IS NULL)"
)


def experience_profile_fingerprint(profile: EmbeddingProfile) -> str:
    return hashlib.sha256(f"{EXPERIENCE_VECTOR_RECIPE}\n{profile.model_dump_json()}".encode()).hexdigest()


class ExperienceVectorEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    channel: str
    vector: tuple[float, ...]
    input_hash: str


class ExperienceVectorIndex(ABC):
    table: FromClause
    valid_embedding_sql = "p.embedding IS NOT NULL"

    def __init__(self, profile: EmbeddingProfile | None) -> None:
        self.profile = profile
        self.fingerprint = None if profile is None else experience_profile_fingerprint(profile)

    @abstractmethod
    async def initialize(self, connection: AsyncConnection) -> None: ...

    @abstractmethod
    async def replace_many(
        self,
        connection: AsyncConnection,
        scope: str,
        entries: Sequence[tuple[ArtifactRef, ExperienceVectorEntry]],
    ) -> None: ...

    @abstractmethod
    async def search(
        self, connection: AsyncConnection, scope: str, query: tuple[float, ...], limit: int, *, channel: str
    ) -> list[tuple[ArtifactRef, float]]:
        """Rank the nearest Experiences in one vector channel."""

    async def remove(self, connection: AsyncConnection, scope: str, artifact_id: str) -> None:
        await connection.execute(
            text("DELETE FROM pc_experience_embeddings WHERE scope_id=:scope AND artifact_id=:artifact"),
            {"scope": scope, "artifact": artifact_id},
        )

    async def missing(
        self, connection: AsyncConnection, limit: int, *, scope_id: str, after: str
    ) -> tuple[tuple[ArtifactRef, ExperienceContent], ...]:
        rows = await connection.execute(
            text(
                "SELECT h.artifact_id,h.revision,a.content FROM pc_artifact_heads h "  # noqa: S608 -- Fixed backend predicate.
                "JOIN pc_artifacts a ON a.scope_id=h.scope_id AND a.family=h.family "
                "AND a.artifact_id=h.artifact_id AND a.revision=h.revision "
                "WHERE h.family='experience' AND h.lifecycle_state='active' AND h.merged_into_id IS NULL "
                "AND h.scope_id=:scope AND h.artifact_id>:after "
                f"AND EXISTS (SELECT 1 FROM ({REQUIRED_EXPERIENCE_CHANNELS_SQL}) c "
                "WHERE NOT EXISTS (SELECT 1 FROM pc_experience_embeddings p "
                "WHERE p.scope_id=h.scope_id AND p.artifact_id=h.artifact_id AND p.channel=c.channel "
                "AND p.revision=h.revision AND p.profile_fingerprint=:profile "
                f"AND {self.valid_embedding_sql})) "
                "ORDER BY h.artifact_id LIMIT :limit"
            ),
            {
                "profile": self.fingerprint,
                "length": 0 if self.profile is None else self.profile.dimension * 4,
                "limit": limit,
                "scope": scope_id,
                "after": after,
            },
        )
        return tuple(
            (
                ArtifactRef(family="experience", artifact_id=artifact, revision=revision),
                load_model(
                    ExperienceContent, stored_bytes(content, column="content"), kind="artifact", name="experience"
                ),
            )
            for artifact, revision, content in rows
        )

    async def validate_current(self, connection: AsyncConnection, *, scope_id: str | None = None) -> None:
        """Check the whole standalone store at startup or one Scope after archive restore."""
        heads = "AND h.scope_id=:scope" if scope_id is not None else ""
        vectors = "AND p.scope_id=:scope" if scope_id is not None else ""
        mismatch = await connection.scalar(
            text(
                "SELECT 1 FROM pc_artifact_heads h "  # noqa: S608 -- Fixed predicates.
                f"CROSS JOIN ({REQUIRED_EXPERIENCE_CHANNELS_SQL}) c "
                "LEFT JOIN pc_experience_embeddings p "
                "ON p.scope_id=h.scope_id AND p.artifact_id=h.artifact_id AND p.channel=c.channel "
                f"AND p.revision=h.revision AND p.profile_fingerprint=:profile AND {self.valid_embedding_sql} "
                "WHERE h.family='experience' AND h.lifecycle_state='active' AND h.merged_into_id IS NULL "
                "AND p.artifact_id IS NULL "
                f"{heads} UNION ALL {ORPHAN_EXPERIENCE_VECTORS_SQL} {vectors} LIMIT 1"
            ),
            {
                "scope": scope_id,
                "profile": self.fingerprint,
                "length": 0 if self.profile is None else self.profile.dimension * 4,
            },
        )
        if mismatch is not None:
            raise ArtifactSearchUnavailable(
                "experience",
                "Experience vectors are incomplete or incompatible with the active revisions and embedding profile. "
                "Run 'powercontext archive export' with the source version's CLI and original configuration, "
                "or use an existing portable archive. With the upgraded CLI, run 'powercontext archive restore' "
                "on a new database with embeddings enabled to generate the Experience vectors.",
            )
