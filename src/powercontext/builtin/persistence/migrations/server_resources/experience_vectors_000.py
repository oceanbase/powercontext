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

"""Validate persisted Experience vectors and the SQLite active-head helper."""

from sqlalchemy import text

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.persistence.experience_vectors import (
    ORPHAN_EXPERIENCE_VECTORS_SQL,
    VALID_EXPERIENCE_CHANNELS_SQL,
    experience_profile_fingerprint,
)
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.vector_backfill_admission import pending_vector_families


def preflight(connection, *, configuration):
    # The projection tables are introduced by this revision.
    pass


def validate(connection, *, configuration):
    if configuration.get("embedding_profile") is None:
        return
    profile = EmbeddingProfile.model_validate(configuration["embedding_profile"])
    parameters = {
        "profile": experience_profile_fingerprint(profile),
        "length": profile.dimension * 4,
    }
    invalid = f"channel NOT IN {VALID_EXPERIENCE_CHANNELS_SQL} OR profile_fingerprint<>:profile"
    if connection.dialect.name == "sqlite":
        invalid += " OR length(embedding)<>:length"
    if connection.execute(
        text("SELECT 1 FROM pc_experience_embeddings WHERE " + invalid + " LIMIT 1"),  # noqa: S608 -- Fixed predicates.
        parameters,
    ).first():
        raise MigrationError("embedding_profile_mismatch", "Experience vectors differ from the configured profile.")
    if "experience" not in pending_vector_families(connection, profile):
        if connection.scalar(text(ORPHAN_EXPERIENCE_VECTORS_SQL + " LIMIT 1")) is not None:
            raise MigrationError("projection_verification_failed", "An Experience vector has no active revision.")
        missing = connection.execute(
            text(
                "SELECT 1 FROM pc_artifact_heads h WHERE h.family='experience' AND h.lifecycle_state='active' "
                "AND h.merged_into_id IS NULL AND (SELECT COUNT(*) FROM pc_experience_embeddings p "
                "WHERE p.scope_id=h.scope_id AND p.artifact_id=h.artifact_id AND p.revision=h.revision) <> 2 LIMIT 1"
            )
        ).first()
        if missing:
            raise MigrationError("projection_verification_failed", "An active Experience lacks a complete vector pair.")
    if connection.dialect.name != "sqlite":
        return  # Native VECTOR dimension and HNSW definitions are checked by the managed layout.
    expected = (
        "SELECT p.vector_id, p.scope_id, p.embedding FROM pc_experience_embeddings p "  # noqa: S608 -- Fixed channels.
        "JOIN pc_artifact_heads h ON h.scope_id=p.scope_id AND h.family='experience' "
        "AND h.artifact_id=p.artifact_id AND h.revision=p.revision "
        f"WHERE h.lifecycle_state='active' AND p.channel IN {VALID_EXPERIENCE_CHANNELS_SQL} "
        "AND p.profile_fingerprint=:profile"
    )
    actual = "SELECT rowid, scope_id, embedding FROM pc_experience_vec"
    for left, right in ((expected, actual), (actual, expected)):
        if connection.execute(
            text(f"SELECT 1 FROM ({left} EXCEPT {right}) LIMIT 1"),  # noqa: S608 -- Both queries are fixed above.
            parameters,
        ).first():
            raise MigrationError(
                "projection_verification_failed", "Experience vector helper differs from active heads."
            )


apply = validate
verify = validate
