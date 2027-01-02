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

"""Shared dialect-neutral relational tables."""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import BINARY, DATETIME, MEDIUMBLOB, MEDIUMTEXT, VARCHAR

from powercontext.limits import (
    MAX_ARTIFACT_FAMILY_LENGTH,
    MAX_ARTIFACT_HANDLE_KEY_LENGTH,
    MAX_ARTIFACT_ID_LENGTH,
    MAX_ARTIFACT_REVISION_ACTOR_LENGTH,
    MAX_BINDING_NAME_LENGTH,
    MAX_EXTERNAL_SKILL_DESCRIPTION_LENGTH,
    MAX_EXTERNAL_SKILL_HOST_ID_LENGTH,
    MAX_EXTERNAL_SKILL_LOCATOR_LENGTH,
    MAX_EXTERNAL_SKILL_NAME_LENGTH,
    MAX_SCOPE_BINDING_EXTERNAL_ID_LENGTH,
    MAX_SCOPE_BINDING_INTEGRATION_LENGTH,
    MAX_SCOPE_BINDING_KIND_LENGTH,
    MAX_SCOPE_EXTERNAL_REFERENCE_KIND_LENGTH,
    MAX_SCOPE_EXTERNAL_REFERENCE_VALUE_LENGTH,
    MAX_SCOPE_ID_LENGTH,
    MAX_SCOPE_IDEMPOTENCY_KEY_LENGTH,
    MAX_SCOPE_SUMMARY_LENGTH,
    MAX_SCOPE_TITLE_LENGTH,
    MAX_SOURCE_ID_LENGTH,
    MAX_SOURCE_TYPE_LENGTH,
)

SHARED_METADATA = MetaData()

MYSQL_IDENTITY_COLLATION = "utf8mb4_bin"


def identity_string(length: int):
    """Opaque identity text compared byte-exactly on every backend.

    SQLite compares ``String`` values with BINARY semantics. MySQL/OceanBase
    otherwise inherit the server default ``utf8mb4_general_ci``, which would
    collapse case-variant and accent-variant ``scope_id`` / ``source_id`` keys.

    ``create_all(checkfirst=True)`` does not rewrite existing column collations,
    and OceanBase rejects ``ALTER COLUMN ... COLLATE`` when foreign keys exist.
    The OceanBase profile rejects incompatible existing schemas so operators
    can recreate them before the Server accepts work.
    """

    return String(length).with_variant(
        VARCHAR(length, charset="utf8mb4", collation=MYSQL_IDENTITY_COLLATION),
        "mysql",
    )


def _canonical_payload_type():
    return LargeBinary().with_variant(MEDIUMBLOB(), "mysql")


def _entry_text_type():
    return Text().with_variant(MEDIUMTEXT(), "mysql")


SCOPES_TABLE = Table(
    "pc_scopes",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("title", String(MAX_SCOPE_TITLE_LENGTH), nullable=False),
    Column("summary", String(MAX_SCOPE_SUMMARY_LENGTH), nullable=False),
    Column("scope_id_search", _entry_text_type(), nullable=False),
    Column("title_search", _entry_text_type(), nullable=False),
    Column("summary_search", _entry_text_type(), nullable=False),
    Column("parent_scope_id", identity_string(MAX_SCOPE_ID_LENGTH)),
    Column("version", Integer, nullable=False),
    ForeignKeyConstraint(
        ("parent_scope_id",),
        ("pc_scopes.scope_id",),
        ondelete="RESTRICT",
    ),
    CheckConstraint("version > 0", name="ck_pc_scopes_version_positive"),
)

SCOPE_CONTEXT_REFERENCES_TABLE = Table(
    "pc_scope_context_references",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("referenced_scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    ForeignKeyConstraint(("scope_id",), ("pc_scopes.scope_id",), ondelete="CASCADE"),
    ForeignKeyConstraint(("referenced_scope_id",), ("pc_scopes.scope_id",), ondelete="RESTRICT"),
    CheckConstraint("scope_id <> referenced_scope_id", name="ck_pc_scope_context_references_not_self"),
)

SCOPE_EXTERNAL_REFERENCES_TABLE = Table(
    "pc_scope_external_references",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("ordinal", Integer, primary_key=True),
    Column("kind", identity_string(MAX_SCOPE_EXTERNAL_REFERENCE_KIND_LENGTH), nullable=False),
    Column("value", String(MAX_SCOPE_EXTERNAL_REFERENCE_VALUE_LENGTH), nullable=False),
    Column("value_search", _entry_text_type(), nullable=False),
    Column("value_digest", identity_string(64), nullable=False),
    ForeignKeyConstraint(("scope_id",), ("pc_scopes.scope_id",), ondelete="CASCADE"),
    UniqueConstraint("scope_id", "kind", "value_digest", name="uq_pc_scope_external_references_value"),
    CheckConstraint("ordinal >= 0", name="ck_pc_scope_external_references_ordinal_nonnegative"),
)

SCOPE_CREATION_REQUESTS_TABLE = Table(
    "pc_scope_creation_requests",
    SHARED_METADATA,
    Column("idempotency_key", identity_string(MAX_SCOPE_IDEMPOTENCY_KEY_LENGTH), primary_key=True),
    Column("request_digest", identity_string(64), nullable=False),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), nullable=False),
    ForeignKeyConstraint(("scope_id",), ("pc_scopes.scope_id",), ondelete="RESTRICT"),
)

SCOPE_SETTINGS_TABLE = Table(
    "pc_scope_settings",
    SHARED_METADATA,
    Column("name", identity_string(64), primary_key=True),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), nullable=False),
    ForeignKeyConstraint(("scope_id",), ("pc_scopes.scope_id",), ondelete="RESTRICT"),
)

SCOPE_BINDINGS_TABLE = Table(
    "pc_scope_bindings",
    SHARED_METADATA,
    Column("integration", identity_string(MAX_SCOPE_BINDING_INTEGRATION_LENGTH), primary_key=True),
    Column("kind", identity_string(MAX_SCOPE_BINDING_KIND_LENGTH), primary_key=True),
    Column("external_id", identity_string(MAX_SCOPE_BINDING_EXTERNAL_ID_LENGTH), primary_key=True),
    Column("external_id_search", _entry_text_type(), nullable=False),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), nullable=False),
    ForeignKeyConstraint(("scope_id",), ("pc_scopes.scope_id",), ondelete="RESTRICT"),
)

SCOPE_TABLES = (
    SCOPES_TABLE,
    SCOPE_CONTEXT_REFERENCES_TABLE,
    SCOPE_EXTERNAL_REFERENCES_TABLE,
    SCOPE_CREATION_REQUESTS_TABLE,
    SCOPE_SETTINGS_TABLE,
    SCOPE_BINDINGS_TABLE,
)


SOURCES_TABLE = Table(
    "pc_sources",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("source_type", identity_string(MAX_SOURCE_TYPE_LENGTH), primary_key=True),
    Column("source_id", identity_string(MAX_SOURCE_ID_LENGTH), primary_key=True),
    Column("payload", _canonical_payload_type(), nullable=False),
    Column("journal_position", BigInteger, nullable=False),
    UniqueConstraint("scope_id", "journal_position", name="uq_pc_sources_scope_journal_position"),
)

SOURCE_JOURNAL_HEADS_TABLE = Table(
    "pc_source_journal_heads",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("position", BigInteger, nullable=False),
    CheckConstraint("position >= 0", name="ck_pc_source_journal_heads_position_nonnegative"),
)

ARTIFACTS_TABLE = Table(
    "pc_artifacts",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), primary_key=True),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("content", _canonical_payload_type(), nullable=False),
    Column("created_at", DateTime(timezone=True).with_variant(DATETIME(fsp=6), "mysql"), nullable=True),
    Column("created_by", String(MAX_ARTIFACT_REVISION_ACTOR_LENGTH), nullable=True),
    Column("restored_from_revision", Integer, nullable=True),
    Column("rollback_reason", String(1024), nullable=True),
    # Canonical JSON bytes that never take part in search or the content digest, such as the writing plugin.
    Column("metadata", _canonical_payload_type(), nullable=True),
)
# Revision reads omit metadata: domain steps read revisions at earlier registered revisions that lack it.
ARTIFACT_REVISION_COLUMNS = tuple(column for column in ARTIFACTS_TABLE.c if column.name != "metadata")

ARTIFACT_HANDLES_TABLE = Table(
    "pc_artifact_handles",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), primary_key=True),
    Column("handle_key", identity_string(MAX_ARTIFACT_HANDLE_KEY_LENGTH), primary_key=True),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), nullable=False),
    Column("revision", Integer, nullable=False),
    ForeignKeyConstraint(
        ("scope_id", "family", "artifact_id", "revision"),
        (
            "pc_artifacts.scope_id",
            "pc_artifacts.family",
            "pc_artifacts.artifact_id",
            "pc_artifacts.revision",
        ),
        ondelete="RESTRICT",
    ),
    CheckConstraint("revision > 0", name="ck_pc_artifact_handles_revision_positive"),
)

ARTIFACT_HEADS_TABLE = Table(
    "pc_artifact_heads",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), primary_key=True),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("revision", Integer, nullable=False),
    Column("searchable_text", _entry_text_type()),
    Column("lifecycle_state", identity_string(16), nullable=False, server_default="active"),
    Column("replacement_artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("merged_into_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("governance_generation", BigInteger, nullable=False, server_default="0"),
    ForeignKeyConstraint(
        ("scope_id", "family", "artifact_id", "revision"),
        (
            "pc_artifacts.scope_id",
            "pc_artifacts.family",
            "pc_artifacts.artifact_id",
            "pc_artifacts.revision",
        ),
        ondelete="RESTRICT",
    ),
    CheckConstraint("revision > 0", name="ck_pc_artifact_heads_revision_positive"),
    CheckConstraint(
        "lifecycle_state IN ('active', 'deprecated', 'retired')",
        name="ck_pc_artifact_heads_lifecycle_state",
    ),
    CheckConstraint(
        "governance_generation >= 0",
        name="ck_pc_artifact_heads_governance_generation_nonnegative",
    ),
    CheckConstraint(
        "replacement_artifact_id IS NULL OR lifecycle_state = 'deprecated'",
        name="ck_pc_artifact_heads_replacement_deprecated",
    ),
    CheckConstraint(
        "merged_into_id IS NULL OR (lifecycle_state = 'deprecated' AND merged_into_id <> artifact_id "
        "AND replacement_artifact_id IS NULL)",
        name="ck_pc_artifact_heads_merge_target",
    ),
)

ARTIFACT_LINEAGE_SOURCES_TABLE = Table(
    "pc_artifact_lineage_sources",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), primary_key=True),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("ordinal", Integer, primary_key=True),
    Column("source_type", identity_string(MAX_SOURCE_TYPE_LENGTH), nullable=False),
    Column("source_id", identity_string(MAX_SOURCE_ID_LENGTH), nullable=False),
    ForeignKeyConstraint(
        ("scope_id", "family", "artifact_id", "revision"),
        (
            "pc_artifacts.scope_id",
            "pc_artifacts.family",
            "pc_artifacts.artifact_id",
            "pc_artifacts.revision",
        ),
        ondelete="CASCADE",
    ),
    ForeignKeyConstraint(
        ("scope_id", "source_type", "source_id"),
        ("pc_sources.scope_id", "pc_sources.source_type", "pc_sources.source_id"),
        ondelete="RESTRICT",
    ),
)

ARTIFACT_SOURCE_LOCATORS_TABLE = Table(
    "pc_artifact_source_locators",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), primary_key=True),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("ordinal", Integer, primary_key=True),
    Column("locator", _canonical_payload_type(), nullable=False),
    ForeignKeyConstraint(
        ("scope_id", "family", "artifact_id", "revision", "ordinal"),
        (
            "pc_artifact_lineage_sources.scope_id",
            "pc_artifact_lineage_sources.family",
            "pc_artifact_lineage_sources.artifact_id",
            "pc_artifact_lineage_sources.revision",
            "pc_artifact_lineage_sources.ordinal",
        ),
        ondelete="CASCADE",
    ),
)


ARTIFACT_LINEAGE_ARTIFACTS_TABLE = Table(
    "pc_artifact_lineage_artifacts",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), primary_key=True),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("ordinal", Integer, primary_key=True),
    Column("upstream_family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), nullable=False),
    Column("upstream_artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), nullable=False),
    Column("upstream_revision", Integer, nullable=False),
    Column("is_merge_input", Boolean, nullable=False, server_default="0"),
    ForeignKeyConstraint(
        ("scope_id", "family", "artifact_id", "revision"),
        (
            "pc_artifacts.scope_id",
            "pc_artifacts.family",
            "pc_artifacts.artifact_id",
            "pc_artifacts.revision",
        ),
        ondelete="CASCADE",
    ),
    ForeignKeyConstraint(
        ("scope_id", "upstream_family", "upstream_artifact_id", "upstream_revision"),
        (
            "pc_artifacts.scope_id",
            "pc_artifacts.family",
            "pc_artifacts.artifact_id",
            "pc_artifacts.revision",
        ),
        ondelete="RESTRICT",
    ),
)

ARTIFACT_PUBLICATIONS_TABLE = Table(
    "pc_artifact_publications",
    SHARED_METADATA,
    Column("target_scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("target_family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), primary_key=True),
    Column("target_artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("target_revision", Integer, primary_key=True),
    Column("source_scope_id", identity_string(MAX_SCOPE_ID_LENGTH), nullable=False),
    Column("source_family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), nullable=False),
    Column("source_artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), nullable=False),
    Column("source_revision", Integer, nullable=False),
    Column("content_digest", identity_string(64), nullable=False),
    Column("idempotency_key", identity_string(MAX_SCOPE_IDEMPOTENCY_KEY_LENGTH), nullable=False),
    ForeignKeyConstraint(
        ("target_scope_id", "target_family", "target_artifact_id", "target_revision"),
        (
            "pc_artifacts.scope_id",
            "pc_artifacts.family",
            "pc_artifacts.artifact_id",
            "pc_artifacts.revision",
        ),
        ondelete="RESTRICT",
    ),
    ForeignKeyConstraint(
        ("source_scope_id", "source_family", "source_artifact_id", "source_revision"),
        (
            "pc_artifacts.scope_id",
            "pc_artifacts.family",
            "pc_artifacts.artifact_id",
            "pc_artifacts.revision",
        ),
        ondelete="RESTRICT",
    ),
    UniqueConstraint("target_scope_id", "idempotency_key", name="uq_pc_artifact_publications_request"),
)


CANDIDATE_VERSIONS_TABLE = Table(
    "pc_candidate_versions",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("candidate_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), nullable=False),
    ForeignKeyConstraint(("scope_id",), ("pc_scopes.scope_id",), ondelete="CASCADE"),
    Column("proposal", _canonical_payload_type(), nullable=False),
    Column("source_refs", _canonical_payload_type(), nullable=False),
    Column("artifact_refs", _canonical_payload_type(), nullable=False),
    Column("target_family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH)),
    Column("target_artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("target_revision", Integer),
    Column("reason", _entry_text_type()),
    ForeignKeyConstraint(
        ("scope_id", "target_family", "target_artifact_id", "target_revision"),
        (
            "pc_artifacts.scope_id",
            "pc_artifacts.family",
            "pc_artifacts.artifact_id",
            "pc_artifacts.revision",
        ),
        ondelete="RESTRICT",
    ),
    CheckConstraint("version > 0", name="ck_pc_candidate_versions_version_positive"),
    CheckConstraint(
        "(target_family IS NULL AND target_artifact_id IS NULL AND target_revision IS NULL) OR "
        "(target_family IS NOT NULL AND target_artifact_id IS NOT NULL AND target_revision > 0)",
        name="ck_pc_candidate_versions_target_complete",
    ),
)

CANDIDATE_HEADS_TABLE = Table(
    "pc_candidate_heads",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("candidate_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), nullable=False),
    ForeignKeyConstraint(("scope_id",), ("pc_scopes.scope_id",), ondelete="CASCADE"),
    Column("version", Integer, nullable=False),
    Column("status", identity_string(16), nullable=False),
    Column("candidate_kind", identity_string(16), nullable=False, server_default="artifact"),
    Column("result_payload", _canonical_payload_type(), nullable=True),
    Column("result_family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH)),
    Column("result_artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("result_revision", Integer),
    Column("decision_reason", _entry_text_type()),
    ForeignKeyConstraint(
        ("scope_id", "candidate_id", "version"),
        (
            "pc_candidate_versions.scope_id",
            "pc_candidate_versions.candidate_id",
            "pc_candidate_versions.version",
        ),
        ondelete="CASCADE",
    ),
    ForeignKeyConstraint(
        ("scope_id", "result_family", "result_artifact_id", "result_revision"),
        (
            "pc_artifacts.scope_id",
            "pc_artifacts.family",
            "pc_artifacts.artifact_id",
            "pc_artifacts.revision",
        ),
        ondelete="RESTRICT",
    ),
    CheckConstraint("candidate_kind IN ('artifact', 'tag')", name="ck_pc_candidate_kind"),
    CheckConstraint(
        "status IN ('pending', 'approved', 'rejected')",
        name="ck_pc_candidate_heads_status",
    ),
    CheckConstraint(
        "(status = 'approved' AND candidate_kind = 'artifact' AND result_payload IS NULL AND result_family IS NOT NULL AND result_artifact_id IS NOT NULL "
        "AND result_revision IS NOT NULL AND result_revision > 0 AND decision_reason IS NULL) OR "
        "(status = 'approved' AND candidate_kind = 'tag' AND result_payload IS NOT NULL "
        "AND result_family IS NULL AND result_artifact_id IS NULL AND result_revision IS NULL "
        "AND decision_reason IS NULL) OR "
        "(status = 'rejected' AND result_payload IS NULL AND result_family IS NULL AND result_artifact_id IS NULL "
        "AND result_revision IS NULL AND decision_reason IS NOT NULL) OR "
        "(status = 'pending' AND result_payload IS NULL AND result_family IS NULL AND result_artifact_id IS NULL "
        "AND result_revision IS NULL AND decision_reason IS NULL)",
        name="ck_pc_candidate_heads_terminal_result",
    ),
)

PORTABLE_RESTORE_RECEIPTS_TABLE = Table(
    "pc_portable_restore_receipts",
    SHARED_METADATA,
    Column("bundle_id", identity_string(36), primary_key=True),
    Column("format_version", Integer, nullable=False),
    Column("total_digest", identity_string(71), nullable=False),
    Column("record_count", BigInteger, nullable=False),
    Column("status", identity_string(32), nullable=False),
    Column("inserted", BigInteger, nullable=False),
    Column("already_present", BigInteger, nullable=False),
    Column("projections_ready", Boolean, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        "status IN ('authoritative_restored', 'ready')",
        name="ck_pc_portable_restore_receipts_status",
    ),
    CheckConstraint("record_count >= 0", name="ck_pc_portable_restore_receipts_record_count"),
    CheckConstraint("inserted >= 0", name="ck_pc_portable_restore_receipts_inserted"),
    CheckConstraint("already_present >= 0", name="ck_pc_portable_restore_receipts_existing"),
)

PROFILE_POLICIES_TABLE = Table(
    "pc_profile_policies",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("generation_enabled", Boolean, nullable=False),
    Column("activation_mode", identity_string(32), nullable=False),
    Column("pending_candidate_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("version", BigInteger, nullable=False),
    Column("updated_at", DateTime(timezone=True).with_variant(DATETIME(fsp=6), "mysql"), nullable=False),
    ForeignKeyConstraint(("scope_id",), ("pc_scopes.scope_id",), ondelete="CASCADE"),
    ForeignKeyConstraint(
        ("scope_id", "pending_candidate_id"),
        ("pc_candidate_heads.scope_id", "pc_candidate_heads.candidate_id"),
        ondelete="RESTRICT",
    ),
    CheckConstraint(
        "activation_mode IN ('automatic', 'review_required')",
        name="ck_pc_profile_policies_activation_mode",
    ),
    CheckConstraint("version > 0", name="ck_pc_profile_policies_version_positive"),
)

MEMORY_SOURCE_WINDOWS_TABLE = Table(
    "pc_memory_source_windows",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("source_through", BigInteger, nullable=False),
    Column("window_limit", BigInteger, nullable=False),
    CheckConstraint("source_through > 0 AND window_limit > 0", name="ck_pc_memory_source_window_positive"),
)

SOURCE_CURSORS_TABLE = Table(
    "pc_source_cursors",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("binding_name", identity_string(MAX_BINDING_NAME_LENGTH), primary_key=True),
    Column("cursor", _canonical_payload_type(), nullable=False),
    Column("generation", BigInteger, nullable=False),
    CheckConstraint("generation >= 0", name="ck_pc_source_cursors_generation_nonnegative"),
)

ARTIFACT_PROCESSING_PENDING_TABLE = Table(
    "pc_artifact_processing_pending",
    SHARED_METADATA,
    Column("binding_name", identity_string(MAX_BINDING_NAME_LENGTH), primary_key=True),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("source_through", BigInteger, nullable=False),
    Column("flush_generation", BigInteger, nullable=False, server_default="0"),
    Column("handled_flush_generation", BigInteger, nullable=False, server_default="0"),
    CheckConstraint("source_through >= 1", name="ck_pc_artifact_processing_pending_source_positive"),
    CheckConstraint("flush_generation >= 0", name="ck_pc_artifact_processing_pending_flush_nonnegative"),
    CheckConstraint(
        "handled_flush_generation >= 0",
        name="ck_pc_artifact_processing_pending_handled_nonnegative",
    ),
    CheckConstraint(
        "handled_flush_generation <= flush_generation",
        name="ck_pc_artifact_processing_pending_handled_not_ahead",
    ),
)

ARTIFACT_PROCESSING_AUTO_WAVE_TARGETS_TABLE = Table(
    "pc_artifact_processing_auto_wave_targets",
    SHARED_METADATA,
    Column("wave_id", identity_string(36), primary_key=True),
    Column("binding_name", identity_string(MAX_BINDING_NAME_LENGTH), primary_key=True),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("source_through", BigInteger, nullable=False),
    Column("completed", Boolean, nullable=False, server_default="0"),
    CheckConstraint(
        "source_through >= 1",
        name="ck_pc_artifact_processing_auto_wave_target_source_positive",
    ),
)

ARTIFACT_PROCESSING_LEASES_TABLE = Table(
    "pc_artifact_processing_leases",
    SHARED_METADATA,
    Column("supervisor_group", identity_string(64), primary_key=True),
    Column("holder_id", identity_string(36), nullable=False),
    Column("supervisor_generation", BigInteger, nullable=False),
    Column("lease_expires_at", DateTime(timezone=False)),
    CheckConstraint(
        "supervisor_generation > 0",
        name="ck_pc_artifact_processing_leases_generation_positive",
    ),
)

ARTIFACT_PROCESSING_BINDING_STATES_TABLE = Table(
    "pc_artifact_processing_binding_states",
    SHARED_METADATA,
    Column("binding_name", identity_string(MAX_BINDING_NAME_LENGTH), primary_key=True),
    Column("last_auto_wave_completed_at", DateTime(timezone=False)),
    Column("last_schedule_checkpoint_at", DateTime(timezone=False)),
    Column("scan_generation", BigInteger, nullable=False, server_default="0"),
    Column("scan_in_progress", Boolean, nullable=False, server_default="0"),
    Column("scan_upper_pending_sequence", BigInteger),
    CheckConstraint("scan_generation >= 0", name="ck_pc_processing_scan_generation"),
)

ARTIFACT_PROCESSING_SEQUENCES_TABLE = Table(
    "pc_artifact_processing_sequences",
    SHARED_METADATA,
    Column("singleton", Integer, primary_key=True, autoincrement=False),
    Column("sequence", BigInteger, nullable=False),
    CheckConstraint("singleton = 1 AND sequence >= 0", name="ck_pc_processing_sequence"),
)

ARTIFACT_PROCESSING_INTENTS_TABLE = Table(
    "pc_artifact_processing_intents",
    SHARED_METADATA,
    Column("binding_name", identity_string(MAX_BINDING_NAME_LENGTH), primary_key=True),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("pending_sequence", BigInteger, nullable=False, unique=True),
    Column("dirty_generation", BigInteger, nullable=False, server_default="0"),
    Column("clean_generation", BigInteger, nullable=False, server_default="0"),
    Column("requested_generation", BigInteger, nullable=False, server_default="0"),
    Column("handled_generation", BigInteger, nullable=False, server_default="0"),
    Column("last_auto_scan_generation", BigInteger, nullable=False, server_default="0"),
    Column("consecutive_dream_attempts", BigInteger, nullable=False, server_default="0"),
    # Markers mirror the counters so discovery reads an index range instead of comparing two columns per row.
    Column("is_requested", Boolean, nullable=False, server_default="0"),
    Column("is_dirty", Boolean, nullable=False, server_default="0"),
    # The claim names the one invocation allowed to commit for this row; database time decides its expiry.
    Column("claim_token", String(36), nullable=True),
    Column("claim_expires_at", DateTime(timezone=False).with_variant(DATETIME(fsp=6), "mysql"), nullable=True),
    # Canonical JSON of the last failure or block. The generation advances on every assignment, also a clear.
    Column("last_report", _canonical_payload_type(), nullable=True),
    Column("report_generation", BigInteger, nullable=False, server_default="0"),
    CheckConstraint("pending_sequence > 0", name="ck_pc_processing_intent_sequence"),
    CheckConstraint(
        "clean_generation >= 0 AND clean_generation <= dirty_generation",
        name="ck_pc_processing_intent_dirty",
    ),
    CheckConstraint(
        "handled_generation >= 0 AND handled_generation <= requested_generation",
        name="ck_pc_processing_intent_request",
    ),
    CheckConstraint("last_auto_scan_generation >= 0", name="ck_pc_processing_intent_scan"),
    Index("ix_pc_processing_intent_binding_sequence", "binding_name", "pending_sequence"),
    Index("ix_pc_processing_intent_requested", "binding_name", "is_requested", "pending_sequence"),
    Index("ix_pc_processing_intent_dirty", "binding_name", "is_dirty", "pending_sequence"),
)

# Messages of the database-table processing queue. A message may be lost or repeated: the intent row
# decides what runs. Every deployment has the table, whichever queue it selects.
ARTIFACT_PROCESSING_QUEUE_TABLE = Table(
    "pc_artifact_processing_queue",
    SHARED_METADATA,
    Column("binding_name", identity_string(MAX_BINDING_NAME_LENGTH), primary_key=True),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("put_at", DateTime(timezone=False).with_variant(DATETIME(fsp=6), "mysql"), nullable=False),
    Column("report_generation", BigInteger, nullable=False),
    Index("ix_pc_processing_queue_put", "binding_name", "put_at"),
)

TOPIC_MEMORY_PROCESSING_TARGETS_TABLE = Table(
    "pc_topic_memory_processing_targets",
    SHARED_METADATA,
    Column("binding_name", identity_string(MAX_BINDING_NAME_LENGTH), primary_key=True),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("target_request_generation", BigInteger, nullable=False),
    Column("source_through", BigInteger, nullable=False),
    Column("captured_flush_generation", BigInteger, nullable=False),
    Column("observed_dirty_generation", BigInteger, nullable=False),
    CheckConstraint(
        "target_request_generation > 0 AND source_through >= 0 "
        "AND captured_flush_generation >= 0 AND observed_dirty_generation >= 0",
        name="ck_pc_topic_processing_target",
    ),
)

# These are migration receipts, not execution or retry history. They are kept
# after maintenance so a crash after legacy cleanup can still be verified.
ARTIFACT_PROCESSING_SCHEMA_TABLE = Table(
    "pc_artifact_processing_schema",
    SHARED_METADATA,
    Column("singleton", Integer, primary_key=True, autoincrement=False),
    Column("schema_version", Integer, nullable=False),
    Column("source_version", Integer, nullable=False, server_default="1490"),
    Column("phase", identity_string(32), nullable=False),
    Column("migration_id", identity_string(64), nullable=False),
    Column("config_manifest", Text, nullable=False),
    CheckConstraint("singleton = 1", name="ck_pc_processing_schema_singleton"),
)

ARTIFACT_PROCESSING_MIGRATION_RECEIPTS_TABLE = Table(
    "pc_artifact_processing_migration_receipts",
    SHARED_METADATA,
    Column("migration_id", identity_string(64), primary_key=True),
    Column("binding_name", identity_string(MAX_BINDING_NAME_LENGTH), primary_key=True),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("source_snapshot", _canonical_payload_type(), nullable=False),
    Column("requested_generation", BigInteger, nullable=False),
    Column("dirty_generation", BigInteger, nullable=False),
    Column("source_through", BigInteger, nullable=False),
)

TOPIC_MEMORY_WORK_BUDGETS_TABLE = Table(
    "pc_topic_memory_work_budgets",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("binding_name", identity_string(MAX_BINDING_NAME_LENGTH), primary_key=True),
    Column("source_after", BigInteger, primary_key=True),
    Column("source_through", BigInteger, nullable=False),
    Column("attempt_id", identity_string(36), nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("requests", BigInteger, nullable=False),
    Column("tokens", BigInteger, nullable=False),
    Column("failure_code", String(64), nullable=False),
    Column("attempt_source_through", BigInteger, nullable=True),
    Column("started_at", DateTime(timezone=False), nullable=True),
    Column("finished_at", DateTime(timezone=False), nullable=True),
    Column("supervisor_group", identity_string(64), nullable=True),
    Column("supervisor_generation", BigInteger, nullable=True),
    Column("holder_id", identity_string(36), nullable=True),
    Column("last_error_code", String(64), nullable=True),
    CheckConstraint("source_after >= 0 AND source_through > source_after", name="ck_pc_topic_budget_window"),
    CheckConstraint("attempts > 0 AND requests >= 0 AND tokens >= 0", name="ck_pc_topic_budget_usage"),
    CheckConstraint(
        "attempt_source_through IS NULL OR "
        "(attempt_source_through > source_after AND attempt_source_through <= source_through)",
        name="ck_pc_topic_budget_attempt_range",
    ),
)


TOPIC_MEMORY_WORK_BLOCKS_TABLE = Table(
    "pc_topic_memory_work_blocks",
    SHARED_METADATA,
    Column("block_id", identity_string(36), primary_key=True),
    Column("attempt_id", identity_string(36), nullable=False),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), nullable=False),
    Column("binding_name", identity_string(MAX_BINDING_NAME_LENGTH), nullable=False),
    Column("source_after", BigInteger, nullable=False),
    Column("source_through", BigInteger, nullable=True),
    Column("budget_source_through", BigInteger, nullable=True),
    Column("legacy_source_through", BigInteger, nullable=True),
    Column("target_source_through", BigInteger, nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("requests", BigInteger, nullable=False),
    Column("tokens", BigInteger, nullable=False),
    Column("last_error_code", String(64), nullable=True),
    Column("error_code", String(64), nullable=False),
    Column("blocked_at", DateTime(timezone=False), nullable=False),
    Column("retried_at", DateTime(timezone=False), nullable=True),
    Column("retry_request_generation", BigInteger, nullable=True),
    CheckConstraint(
        "source_after >= 0 AND target_source_through > source_after "
        "AND (source_through IS NULL OR (source_through > source_after AND source_through <= target_source_through)) "
        "AND (budget_source_through IS NULL OR "
        "(budget_source_through > source_after AND budget_source_through <= target_source_through)) "
        "AND (source_through IS NULL OR budget_source_through IS NULL OR source_through <= budget_source_through) "
        "AND (legacy_source_through IS NULL OR "
        "(legacy_source_through > source_after AND legacy_source_through <= target_source_through))",
        name="ck_pc_topic_block_window",
    ),
    CheckConstraint("attempts > 0 AND requests >= 0 AND tokens >= 0", name="ck_pc_topic_block_usage"),
    CheckConstraint(
        "(retried_at IS NULL AND retry_request_generation IS NULL) OR "
        "(retried_at IS NOT NULL AND retry_request_generation IS NOT NULL AND retry_request_generation > 0)",
        name="ck_pc_topic_block_acceptance",
    ),
    UniqueConstraint("scope_id", "binding_name", "source_after", "attempt_id", name="uq_pc_topic_block_identity"),
)


TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE = Table(
    "pc_topic_memory_revision_publications",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), primary_key=True),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("published_at", DateTime(timezone=False).with_variant(DATETIME(fsp=6), "mysql"), nullable=False),
    ForeignKeyConstraint(
        ("scope_id", "family", "artifact_id", "revision"),
        (
            "pc_artifacts.scope_id",
            "pc_artifacts.family",
            "pc_artifacts.artifact_id",
            "pc_artifacts.revision",
        ),
        ondelete="RESTRICT",
    ),
    CheckConstraint("family = 'topic-memory'", name="ck_pc_topic_memory_publications_family"),
    CheckConstraint("revision > 0", name="ck_pc_topic_memory_publications_revision_positive"),
)


TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE = Table(
    "pc_topic_memory_retrieval_shape",
    SHARED_METADATA,
    Column("singleton", Integer, primary_key=True, autoincrement=False),
    Column("shape", identity_string(16), nullable=False),
    Column("profile_fingerprint", identity_string(64)),
    CheckConstraint("singleton = 1", name="ck_pc_topic_memory_retrieval_shape_singleton"),
    CheckConstraint("shape IN ('fts', 'hybrid')", name="ck_pc_topic_memory_retrieval_shape_value"),
    CheckConstraint(
        "(shape = 'fts' AND profile_fingerprint IS NULL) OR (shape = 'hybrid' AND profile_fingerprint IS NOT NULL)",
        name="ck_pc_topic_memory_retrieval_shape_profile",
    ),
)


TOPIC_MEMORY_ACTIVE_TOPICS_TABLE = Table(
    "pc_topic_memory_active_topics",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), nullable=False),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("revision", Integer, nullable=False),
    Column("title", _entry_text_type(), nullable=False),
    Column("summary", _entry_text_type(), nullable=False),
    Column("searchable_text", _entry_text_type(), nullable=False),
    Column("source_count", Integer, nullable=False),
    ForeignKeyConstraint(
        ("scope_id", "family", "artifact_id", "revision"),
        (
            "pc_topic_memory_revision_publications.scope_id",
            "pc_topic_memory_revision_publications.family",
            "pc_topic_memory_revision_publications.artifact_id",
            "pc_topic_memory_revision_publications.revision",
        ),
        ondelete="RESTRICT",
    ),
    CheckConstraint("family = 'topic-memory'", name="ck_pc_topic_memory_active_topics_family"),
    CheckConstraint("revision > 0", name="ck_pc_topic_memory_active_topics_revision_positive"),
    CheckConstraint("source_count >= 0", name="ck_pc_topic_memory_active_topics_sources_nonnegative"),
)


TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE = Table(
    "pc_topic_memory_active_chunks",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), nullable=False),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("revision", Integer, nullable=False),
    Column("chunk_ordinal", Integer, primary_key=True),
    Column("start_offset", Integer, nullable=False),
    Column("end_offset", Integer, nullable=False),
    Column("chunk_text", _entry_text_type(), nullable=False),
    Column("searchable_text", _entry_text_type(), nullable=False),
    Column("policy_version", identity_string(32), nullable=False),
    ForeignKeyConstraint(
        ("scope_id", "family", "artifact_id", "revision"),
        (
            "pc_topic_memory_revision_publications.scope_id",
            "pc_topic_memory_revision_publications.family",
            "pc_topic_memory_revision_publications.artifact_id",
            "pc_topic_memory_revision_publications.revision",
        ),
        ondelete="RESTRICT",
    ),
    CheckConstraint("family = 'topic-memory'", name="ck_pc_topic_memory_active_chunks_family"),
    CheckConstraint("revision > 0", name="ck_pc_topic_memory_active_chunks_revision_positive"),
    CheckConstraint("chunk_ordinal >= 0", name="ck_pc_topic_memory_active_chunks_ordinal_nonnegative"),
    CheckConstraint("start_offset >= 0", name="ck_pc_topic_memory_active_chunks_start_nonnegative"),
    CheckConstraint("end_offset > start_offset", name="ck_pc_topic_memory_active_chunks_offsets"),
)

CONNECTOR_CHECKPOINTS_TABLE = Table(
    "pc_connector_checkpoints",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("binding_id", identity_string(MAX_SOURCE_ID_LENGTH), primary_key=True),
    Column("connector_name", identity_string(MAX_SOURCE_TYPE_LENGTH), nullable=False),
    Column("connector_version", identity_string(MAX_SOURCE_TYPE_LENGTH), nullable=False),
    Column("checkpoint", _canonical_payload_type(), nullable=False),
)

SOURCE_DEFINITION_MANIFESTS_TABLE = Table(
    "pc_source_definition_manifests",
    SHARED_METADATA,
    Column("definition_name", identity_string(MAX_SOURCE_TYPE_LENGTH), primary_key=True),
    Column("definition_version", identity_string(MAX_SOURCE_TYPE_LENGTH), primary_key=True),
    Column("fingerprint", identity_string(71), nullable=False),
    Column("manifest", _canonical_payload_type(), nullable=False),
    UniqueConstraint("definition_name", "fingerprint", name="uq_pc_source_definition_manifest_fingerprint"),
)


def _instant_type():
    return DateTime(timezone=True).with_variant(DATETIME(fsp=6), "mysql")


# Collection runners: the Server's own runner and every device runner that synced. A runner reports
# the Source plugins it loaded; a name is bound to the credential subject that first synced with it.
SOURCE_RUNNERS_TABLE = Table(
    "pc_source_runners",
    SHARED_METADATA,
    # The name: unique across the deployment, decided by the Server at registration, and never changed.
    Column("runner", identity_string(128), primary_key=True),
    Column("display_name", identity_string(256), nullable=False),
    # The principal that registered the runner; only it syncs and reports under this name.
    Column("principal_type", identity_string(64), nullable=False),
    Column("principal_id", identity_string(256), nullable=False),
    # Makes a suggested-name registration repeatable for its principal; null for a fixed name.
    Column("registration_id", identity_string(64), nullable=True),
    Column("registered_at", _instant_type(), nullable=False),
    Column("capabilities", _canonical_payload_type(), nullable=False),
    Column("capabilities_digest", identity_string(64), nullable=False),
    # Null until the runner syncs, including after a restore.
    Column("last_seen_at", _instant_type(), nullable=True),
    UniqueConstraint("principal_type", "principal_id", "registration_id", name="uq_pc_source_runner_registration"),
)

# Collection targets users assign to runners. Users write the configuration columns; the runner writes
# the status columns together with the target's checkpoint.
SOURCE_COLLECT_TARGETS_TABLE = Table(
    "pc_source_collect_targets",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("target_id", identity_string(64), primary_key=True),
    Column("runner", identity_string(128), nullable=False),
    Column("capability", identity_string(64), nullable=False),
    Column("target_key", identity_string(64), nullable=False),
    Column("parameters", _canonical_payload_type(), nullable=False),
    Column("enabled", Boolean, nullable=False),
    # Increases with every change a runner must not collect across: parameters, enabling, transfer, checkpoint reset.
    Column("config_version", BigInteger, nullable=False, server_default="1"),
    Column("updated_at", _instant_type(), nullable=False),
    Column("updated_by", identity_string(256), nullable=False),
    Column("last_attempt_at", _instant_type(), nullable=True),
    Column("last_success_at", _instant_type(), nullable=True),
    Column("consecutive_failures", BigInteger, nullable=False, server_default="0"),
    Column("last_error_code", identity_string(128), nullable=True),
    Column("last_error_message", identity_string(1024), nullable=True),
    # The last successful attempt left more to collect; such targets go first in the Server runner's next call.
    Column("has_more", Boolean, nullable=False, server_default="0"),
    UniqueConstraint("scope_id", "runner", "capability", "target_key", name="uq_pc_source_collect_target_key"),
    Index("ix_pc_source_collect_targets_runner", "runner"),
)

EXTERNAL_SKILL_REGISTRATIONS_TABLE = Table(
    "pc_external_skill_registrations",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("external_skill_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("provider", identity_string(MAX_SOURCE_TYPE_LENGTH), nullable=False),
    Column("agent_kind", identity_string(MAX_SOURCE_TYPE_LENGTH), nullable=False),
    Column("host_id", identity_string(MAX_EXTERNAL_SKILL_HOST_ID_LENGTH), nullable=False),
    Column("installation_scope", identity_string(16), nullable=False),
    Column("locator", identity_string(MAX_EXTERNAL_SKILL_LOCATOR_LENGTH), nullable=False),
    Column("locator_hash", identity_string(64), nullable=False),
    Column("fingerprint", identity_string(64), nullable=False),
    Column("name", identity_string(MAX_EXTERNAL_SKILL_NAME_LENGTH), nullable=False),
    Column("description", identity_string(MAX_EXTERNAL_SKILL_DESCRIPTION_LENGTH), nullable=False),
    UniqueConstraint(
        "scope_id",
        "provider",
        "host_id",
        "installation_scope",
        "locator_hash",
        name="uq_pc_external_skill_registrations_binding",
    ),
    CheckConstraint(
        "installation_scope IN ('user', 'project', 'plugin')",
        name="ck_pc_external_skill_registrations_scope",
    ),
)

SKILL_PACKAGES_TABLE = Table(
    "pc_skill_packages",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("tree_digest", identity_string(64), primary_key=True),
    Column("archive_digest", identity_string(64), nullable=False),
    Column("archive_bytes", _canonical_payload_type(), nullable=False),
    Column("manifest", _canonical_payload_type(), nullable=False),
    Column("file_count", Integer, nullable=False),
    Column("uncompressed_size", BigInteger, nullable=False),
    Column("archive_size", BigInteger, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("file_count > 0 AND file_count <= 256", name="ck_pc_skill_packages_file_count"),
    CheckConstraint(
        "uncompressed_size > 0 AND uncompressed_size <= 4194304",
        name="ck_pc_skill_packages_uncompressed_size",
    ),
    CheckConstraint(
        "archive_size > 0 AND archive_size <= 5242880",
        name="ck_pc_skill_packages_archive_size",
    ),
)

AGENT_SKILL_TARGETS_TABLE = Table(
    "pc_agent_skill_targets",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("target_id", identity_string(64), primary_key=True),
    Column("display_name", identity_string(128), nullable=False),
    Column("agent_kind", identity_string(32), nullable=False),
    Column("installation_scope", identity_string(16), nullable=False),
    Column("delivery_mode", identity_string(16), nullable=False),
    Column("installation_id", identity_string(128)),
    Column("state", identity_string(16), nullable=False),
    Column("enrollment_token_digest", identity_string(64)),
    Column("enrollment_expires_at", DateTime(timezone=True)),
    Column("credential_subject", identity_string(128)),
    Column("credential_verifier", identity_string(64)),
    Column("receiver_version", identity_string(64)),
    Column("environment_fingerprint", identity_string(64)),
    Column("machine_hostname", identity_string(255)),
    Column("workspace_name", identity_string(128)),
    Column("last_seen_at", DateTime(timezone=True)),
    Column("generation", BigInteger, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint(
        "scope_id",
        "agent_kind",
        "installation_scope",
        "installation_id",
        name="uq_pc_agent_skill_targets_installation",
    ),
    UniqueConstraint("enrollment_token_digest", name="uq_pc_agent_skill_targets_enrollment_token"),
    UniqueConstraint("credential_subject", name="uq_pc_agent_skill_targets_credential_subject"),
    UniqueConstraint("credential_verifier", name="uq_pc_agent_skill_targets_credential_verifier"),
    CheckConstraint("agent_kind IN ('codex', 'claude_code')", name="ck_pc_agent_skill_targets_agent_kind"),
    CheckConstraint(
        "installation_scope IN ('project')",
        name="ck_pc_agent_skill_targets_installation_scope",
    ),
    CheckConstraint("delivery_mode = 'agent_pull'", name="ck_pc_agent_skill_targets_delivery_mode"),
    CheckConstraint("state IN ('pending', 'active', 'revoked')", name="ck_pc_agent_skill_targets_state"),
    CheckConstraint(
        "(state = 'pending' AND enrollment_token_digest IS NOT NULL AND enrollment_expires_at IS NOT NULL "
        "AND installation_id IS NULL AND credential_subject IS NULL AND credential_verifier IS NULL) OR "
        "(state = 'active' AND enrollment_token_digest IS NULL AND enrollment_expires_at IS NULL "
        "AND installation_id IS NOT NULL AND credential_subject IS NOT NULL AND credential_verifier IS NOT NULL) OR "
        "(state = 'revoked' AND enrollment_token_digest IS NULL AND enrollment_expires_at IS NULL "
        "AND credential_verifier IS NULL)",
        name="ck_pc_agent_skill_targets_state_payload",
    ),
    CheckConstraint("generation >= 0", name="ck_pc_agent_skill_targets_generation_nonnegative"),
)

SKILL_PUBLICATIONS_TABLE = Table(
    "pc_skill_publications",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("target_id", identity_string(64), primary_key=True),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("desired_state", identity_string(16), nullable=False, server_default="published"),
    Column("desired_revision", Integer, nullable=False),
    Column("desired_tree_digest", identity_string(64), nullable=False),
    Column("observed_revision", Integer),
    Column("observed_tree_digest", identity_string(64)),
    Column("observed_generation", BigInteger),
    Column("destination", _entry_text_type()),
    Column("state", identity_string(32), nullable=False),
    Column("selected_runtime_variant", identity_string(128)),
    Column("environment_fingerprint", identity_string(64)),
    Column("last_error_code", identity_string(128)),
    Column("observed_at", DateTime(timezone=True)),
    Column("generation", BigInteger, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("desired_revision > 0", name="ck_pc_skill_publications_desired_revision_positive"),
    CheckConstraint(
        "observed_revision IS NULL OR observed_revision > 0",
        name="ck_pc_skill_publications_observed_revision_positive",
    ),
    CheckConstraint(
        "desired_state IN ('published', 'unpublished')",
        name="ck_pc_skill_publications_desired_state",
    ),
    CheckConstraint(
        "state IN ('unpublished', 'pending', 'current', 'update_available', "
        "'delivery_failed', 'conflict', 'drifted', 'incompatible')",
        name="ck_pc_skill_publications_state",
    ),
    CheckConstraint(
        "observed_generation IS NULL OR observed_generation >= 0",
        name="ck_pc_skill_publications_observed_generation_nonnegative",
    ),
    CheckConstraint("generation >= 0", name="ck_pc_skill_publications_generation_nonnegative"),
)

MODEL_USAGE_DAILY_TABLE = Table(
    "pc_model_usage_daily",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("usage_date", Date, primary_key=True),
    Column("purpose", identity_string(64), primary_key=True),
    Column("operation", identity_string(16), primary_key=True),
    Column("requests", BigInteger, nullable=False),
    Column("input_tokens", BigInteger, nullable=False),
    Column("output_tokens", BigInteger, nullable=False),
    Column("input_complete", Boolean, nullable=False),
    Column("output_complete", Boolean, nullable=False),
    CheckConstraint(
        "operation IN ('generation', 'embedding')",
        name="ck_pc_model_usage_daily_operation",
    ),
    CheckConstraint("requests >= 0", name="ck_pc_model_usage_daily_requests_nonnegative"),
    CheckConstraint("input_tokens >= 0", name="ck_pc_model_usage_daily_input_nonnegative"),
    CheckConstraint("output_tokens >= 0", name="ck_pc_model_usage_daily_output_nonnegative"),
)

RECALL_TOKEN_DAILY_TABLE = Table(
    "pc_recall_token_daily",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("usage_date", Date, primary_key=True),
    Column("estimator_id", identity_string(128), primary_key=True),
    Column("estimator_version", identity_string(64), primary_key=True),
    Column("preparations", BigInteger, nullable=False),
    Column("ready_preparations", BigInteger, nullable=False),
    Column("comparable_preparations", BigInteger, nullable=False),
    Column("baseline_tokens", BigInteger, nullable=False),
    Column("recalled_tokens", BigInteger, nullable=False),
    CheckConstraint("preparations >= 0", name="ck_pc_recall_token_daily_preparations_nonnegative"),
    CheckConstraint("ready_preparations >= 0", name="ck_pc_recall_token_daily_ready_nonnegative"),
    CheckConstraint("comparable_preparations >= 0", name="ck_pc_recall_token_daily_comparable_nonnegative"),
    CheckConstraint(
        "comparable_preparations <= ready_preparations",
        name="ck_pc_recall_token_daily_comparable_ready",
    ),
    CheckConstraint("ready_preparations <= preparations", name="ck_pc_recall_token_daily_ready_total"),
    CheckConstraint("baseline_tokens >= 0", name="ck_pc_recall_token_daily_baseline_nonnegative"),
    CheckConstraint("recalled_tokens >= 0", name="ck_pc_recall_token_daily_recalled_nonnegative"),
)

RECALL_EFFORT_DAILY_TABLE = Table(
    "pc_recall_effort_daily",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("usage_date", Date, primary_key=True),
    Column("policy_id", identity_string(128), primary_key=True),
    Column("assessment", identity_string(64), primary_key=True),
    *(
        Column(
            name,
            BigInteger,
            CheckConstraint(f"{name} >= 0", name=f"ck_recall_effort_{name}_nonnegative"),
            nullable=False,
        )
        for name in (
            "preparations",
            "rounds",
            "expanded_preparations",
            "admission_expansions",
            "policy_floor_expansions",
            "candidate_round_samples",
            "candidates_assessed",
            "final_candidate_pool",
            "added_embeddings",
            "added_generation_calls",
            "truncated_items",
            "dropped_items",
            "dropped_below_min_bytes",
            "dropped_no_fitting_truncation",
        )
    ),
    CheckConstraint(
        "dropped_items = dropped_below_min_bytes + dropped_no_fitting_truncation",
        name="ck_pc_recall_effort_daily_drop_total",
    ),
)


SHARED_TABLES = (
    SOURCE_JOURNAL_HEADS_TABLE,
    SOURCES_TABLE,
    ARTIFACTS_TABLE,
    ARTIFACT_HANDLES_TABLE,
    ARTIFACT_HEADS_TABLE,
    ARTIFACT_LINEAGE_SOURCES_TABLE,
    ARTIFACT_SOURCE_LOCATORS_TABLE,
    ARTIFACT_LINEAGE_ARTIFACTS_TABLE,
    ARTIFACT_PUBLICATIONS_TABLE,
    CANDIDATE_VERSIONS_TABLE,
    CANDIDATE_HEADS_TABLE,
    PORTABLE_RESTORE_RECEIPTS_TABLE,
    PROFILE_POLICIES_TABLE,
    SOURCE_CURSORS_TABLE,
    MEMORY_SOURCE_WINDOWS_TABLE,
    ARTIFACT_PROCESSING_LEASES_TABLE,
    ARTIFACT_PROCESSING_BINDING_STATES_TABLE,
    TOPIC_MEMORY_WORK_BUDGETS_TABLE,
    TOPIC_MEMORY_WORK_BLOCKS_TABLE,
    ARTIFACT_PROCESSING_PENDING_TABLE,
    ARTIFACT_PROCESSING_AUTO_WAVE_TARGETS_TABLE,
    ARTIFACT_PROCESSING_SEQUENCES_TABLE,
    ARTIFACT_PROCESSING_INTENTS_TABLE,
    ARTIFACT_PROCESSING_QUEUE_TABLE,
    TOPIC_MEMORY_PROCESSING_TARGETS_TABLE,
    ARTIFACT_PROCESSING_SCHEMA_TABLE,
    ARTIFACT_PROCESSING_MIGRATION_RECEIPTS_TABLE,
    CONNECTOR_CHECKPOINTS_TABLE,
    SOURCE_DEFINITION_MANIFESTS_TABLE,
    SOURCE_RUNNERS_TABLE,
    SOURCE_COLLECT_TARGETS_TABLE,
    EXTERNAL_SKILL_REGISTRATIONS_TABLE,
    SKILL_PACKAGES_TABLE,
    AGENT_SKILL_TARGETS_TABLE,
    SKILL_PUBLICATIONS_TABLE,
)


MAX_MEMORY_ENTRY_ID_LENGTH = 128
MAX_MEMORY_ENTRY_KIND_LENGTH = 128
MAX_MEMORY_HASH_LENGTH = 64


# Retained, unused legacy entry history. It no longer references public
# Artifact rows: migrated collections live only in the Memory archive.
MEMORY_ENTRY_VERSIONS_TABLE = Table(
    "pc_memory_entry_versions",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), nullable=False),
    Column("memory_artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("entry_id", identity_string(MAX_MEMORY_ENTRY_ID_LENGTH), nullable=False),
    Column("entry_version_id", identity_string(MAX_MEMORY_ENTRY_ID_LENGTH), primary_key=True),
    Column("version", Integer, nullable=False),
    Column("previous_version_id", identity_string(MAX_MEMORY_ENTRY_ID_LENGTH)),
    Column("kind", identity_string(MAX_MEMORY_ENTRY_KIND_LENGTH), nullable=False),
    Column("text", _entry_text_type(), nullable=False),
    Column("source_refs", _canonical_payload_type(), nullable=False),
    Column("artifact_refs", _canonical_payload_type(), nullable=False),
    Column("entry_content_hash", identity_string(MAX_MEMORY_HASH_LENGTH), nullable=False),
    Column("created_in_revision", Integer, nullable=False),
    UniqueConstraint(
        "scope_id",
        "memory_artifact_id",
        "entry_id",
        "version",
        name="uq_pc_memory_entry_versions_logical_version",
    ),
    UniqueConstraint(
        "scope_id",
        "memory_artifact_id",
        "entry_id",
        "entry_version_id",
        name="uq_pc_memory_entry_versions_identity",
    ),
    CheckConstraint("version > 0", name="ck_pc_memory_entry_versions_version_positive"),
    CheckConstraint(
        "created_in_revision > 0",
        name="ck_pc_memory_entry_versions_revision_positive",
    ),
)

MEMORY_ENTRY_HEADS_TABLE = Table(
    "pc_memory_entry_heads",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), nullable=False),
    Column("memory_artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("head_revision", Integer, nullable=False),
    Column("entry_id", identity_string(MAX_MEMORY_ENTRY_ID_LENGTH), primary_key=True),
    Column("entry_version_id", identity_string(MAX_MEMORY_ENTRY_ID_LENGTH), nullable=False),
    Column("entry_content_hash", identity_string(MAX_MEMORY_HASH_LENGTH), nullable=False),
    Column("searchable_text", _entry_text_type(), nullable=False),
    ForeignKeyConstraint(
        ("scope_id", "memory_artifact_id", "entry_id", "entry_version_id"),
        (
            "pc_memory_entry_versions.scope_id",
            "pc_memory_entry_versions.memory_artifact_id",
            "pc_memory_entry_versions.entry_id",
            "pc_memory_entry_versions.entry_version_id",
        ),
        ondelete="RESTRICT",
    ),
    CheckConstraint("head_revision > 0", name="ck_pc_memory_entry_heads_revision_positive"),
)


MEMORY_TABLES = (MEMORY_ENTRY_VERSIONS_TABLE, MEMORY_ENTRY_HEADS_TABLE)

TOPIC_MEMORY_TABLES = (
    TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE,
    TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE,
    TOPIC_MEMORY_ACTIVE_TOPICS_TABLE,
    TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE,
)

# OceanBase requires FK column lengths to match the parent. A normalized-key
# fingerprint keeps composite indexes within 3072 bytes without narrowing any
# Unicode identity or label. Queries also compare the full key, not just its hash.
ARTIFACT_TAGS_TABLE = Table(
    "pc_artifact_tags",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), primary_key=True),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), primary_key=True),
    Column("target_type", identity_string(12), primary_key=True),
    Column("target_id", identity_string(MAX_MEMORY_ENTRY_ID_LENGTH), primary_key=True),
    Column("tag_key_hash", LargeBinary(32).with_variant(BINARY(32), "mysql"), primary_key=True),
    Column("tag_key", identity_string(128), nullable=False),
    Column("tag", String(64), nullable=False),
    Column("assigned_at", DateTime(timezone=True).with_variant(DATETIME(fsp=6), "mysql"), nullable=False),
    ForeignKeyConstraint(
        ("scope_id", "family", "artifact_id"),
        ("pc_artifact_heads.scope_id", "pc_artifact_heads.family", "pc_artifact_heads.artifact_id"),
        ondelete="CASCADE",
    ),
    CheckConstraint(
        "(target_type = 'artifact' AND target_id = artifact_id) OR "
        "(target_type = 'memory_entry' AND family = 'memory')",
        name="ck_pc_artifact_tags_target",
    ),
    Index(
        "ix_pc_artifact_tags_family_key",
        "scope_id",
        "family",
        "tag_key_hash",
        "target_type",
        "artifact_id",
        "target_id",
    ),
    Index("ix_pc_artifact_tags_key", "scope_id", "tag_key_hash", "family", "target_type", "artifact_id", "target_id"),
)

STATISTICS_TABLES = (MODEL_USAGE_DAILY_TABLE, RECALL_TOKEN_DAILY_TABLE, RECALL_EFFORT_DAILY_TABLE)

DECISION_OBSERVATIONS_TABLE = Table(
    "pc_decision_observations",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("observation_id", identity_string(128), primary_key=True),
    Column("operation_id", identity_string(256), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("consumer", identity_string(128), nullable=False),
    Column("policy_id", identity_string(256), nullable=False),
    Column("policy_version", identity_string(64), nullable=False),
    Column("mode", identity_string(16), nullable=False),
    Column("privacy_boundary", identity_string(32), nullable=False),
    Column("coverage", identity_string(16), nullable=False),
    Column("verdict", identity_string(16), nullable=False),
    Column("assessment_source", identity_string(32), nullable=False),
    Column("final_action", identity_string(128), nullable=False),
    Column("used_fallback", Boolean, nullable=False),
    Column("fallback_reason", identity_string(128)),
    Column("provider_id", identity_string(128)),
    Column("backend_model_id", identity_string(256)),
    Column("model_policy_id", identity_string(256)),
    Column("requests", BigInteger, nullable=False),
    Column("input_tokens", BigInteger),
    Column("output_tokens", BigInteger),
    Column("latency_ms", Float),
    Column("payload", _canonical_payload_type(), nullable=False),
    Index("ix_pc_decision_observations_scope_created", "scope_id", "created_at", "observation_id"),
    Index("ix_pc_decision_observations_operation", "scope_id", "operation_id", "created_at"),
    CheckConstraint("requests >= 0", name="ck_pc_decision_observations_requests_nonnegative"),
    CheckConstraint(
        "input_tokens IS NULL OR input_tokens >= 0", name="ck_pc_decision_observations_input_tokens_nonnegative"
    ),
    CheckConstraint(
        "output_tokens IS NULL OR output_tokens >= 0", name="ck_pc_decision_observations_output_tokens_nonnegative"
    ),
    CheckConstraint("latency_ms IS NULL OR latency_ms >= 0", name="ck_pc_decision_observations_latency_nonnegative"),
)

DECISION_OBSERVATION_TABLES = (DECISION_OBSERVATIONS_TABLE,)

DREAM_RUNS_TABLE = Table(
    "pc_dream_runs",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("run_id", identity_string(64), primary_key=True),
    Column("principal_key", identity_string(64), nullable=False),
    Column("idempotency_key", identity_string(128), nullable=False),
    Column("request_digest", identity_string(71), nullable=False),
    Column("proposal_fingerprint", String(71), nullable=True),
    Column("operation", identity_string(32), nullable=False),
    Column("status", identity_string(16), nullable=False),
    Column("accepted_at", BigInteger, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("request_generation", BigInteger, nullable=False),
    Column("payload", _canonical_payload_type(), nullable=False),
    ForeignKeyConstraint(("scope_id",), ("pc_scopes.scope_id",), ondelete="CASCADE"),
    UniqueConstraint("scope_id", "principal_key", "idempotency_key", name="uq_pc_dream_idempotency"),
    Index("ix_pc_dream_dispatch", "scope_id", "operation", "status", "request_generation"),
    Index("ix_pc_dream_list", "scope_id", "accepted_at", "run_id"),
    Index("ix_pc_dream_operation_list", "scope_id", "operation", "accepted_at", "run_id"),
    CheckConstraint("generation >= 0", name="ck_pc_dream_generation"),
    Index("ix_pc_dream_runs_proposal_fingerprint", "scope_id", "principal_key", "proposal_fingerprint"),
)

RECEIPT_MIGRATION_REVIEW_TABLE = Table(
    "pc_receipt_migration_review",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("source_id", identity_string(MAX_SOURCE_ID_LENGTH), primary_key=True),
    Column("reason", String(64), nullable=False),
)

CONTEXT_BOOTSTRAP_RECEIPTS_TABLE = Table(
    "pc_context_bootstrap_receipts",
    SHARED_METADATA,
    Column("receipt_id", identity_string(64), primary_key=True),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), nullable=False),
    Column("event_key", identity_string(64), nullable=True),
    Column("request_digest", identity_string(71), nullable=False),
    Column("integration", identity_string(64), nullable=False),
    Column("lifecycle", identity_string(16), nullable=False),
    Column("profile", identity_string(64), nullable=False),
    Column("state", identity_string(16), nullable=False),
    Column("reason", identity_string(32), nullable=True),
    Column("max_bytes", Integer, nullable=False),
    Column("package_digest", identity_string(71), nullable=True),
    Column("content_bytes", Integer, nullable=False),
    Column("truncated", Boolean, nullable=False),
    Column("items", _canonical_payload_type(), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(("scope_id",), ("pc_scopes.scope_id",), ondelete="CASCADE"),
    UniqueConstraint("event_key", name="uq_pc_context_bootstrap_receipts_event"),
    Index("ix_pc_context_bootstrap_receipts_created_at", "created_at"),
    CheckConstraint(
        "state IN ('pending', 'injected', 'skipped', 'failed')",
        name="ck_pc_context_bootstrap_receipts_state",
    ),
    CheckConstraint("max_bytes >= 512 AND max_bytes <= 8192", name="ck_pc_context_bootstrap_receipts_budget"),
    CheckConstraint("content_bytes >= 0", name="ck_pc_context_bootstrap_receipts_content_bytes"),
)

CONTEXT_PREPARE_DIAGNOSTICS_TABLE = Table(
    "pc_context_prepare_diagnostics",
    SHARED_METADATA,
    Column("record_id", identity_string(64), primary_key=True),
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), nullable=False),
    Column("started_at", DateTime(timezone=True).with_variant(DATETIME(fsp=6), "mysql"), nullable=False),
    Column("finished_at", DateTime(timezone=True).with_variant(DATETIME(fsp=6), "mysql"), nullable=False),
    Column("duration_ms", Float, nullable=False),
    Column("status", identity_string(16), nullable=False),
    Column("principal_type", identity_string(16)),
    Column("principal_id", identity_string(255)),
    Column("request_id", identity_string(128)),
    Column("trace_id", identity_string(64)),
    Column("query_digest", identity_string(71), nullable=False),
    Column("requested_max_bytes", Integer, nullable=False),
    Column("content_bytes", BigInteger),
    Column("selected_count", Integer),
    Column("error_code", identity_string(64)),
    Column("receipt_payload", _canonical_payload_type()),
    Column("prepared_content", _entry_text_type()),
    Column("diagnostics_payload", _canonical_payload_type(), nullable=False),
    Column("query_text", Text().with_variant(MEDIUMTEXT(charset="utf8mb4", collation="utf8mb4_bin"), "mysql")),
    Index("ix_pc_context_prepare_scope_finished", "scope_id", "finished_at", "record_id"),
    Index("ix_pc_context_prepare_scope_status_finished", "scope_id", "status", "finished_at", "record_id"),
    CheckConstraint("status IN ('ready', 'empty', 'failed', 'cancelled')", name="ck_pc_context_prepare_status"),
    CheckConstraint("duration_ms >= 0", name="ck_pc_context_prepare_duration"),
    CheckConstraint("requested_max_bytes >= 512 AND requested_max_bytes <= 32768", name="ck_pc_context_prepare_budget"),
    CheckConstraint("content_bytes IS NULL OR content_bytes >= 0", name="ck_pc_context_prepare_content_bytes"),
    CheckConstraint("selected_count IS NULL OR selected_count >= 0", name="ck_pc_context_prepare_selected_count"),
)

# The recurrence ledger is append-only: every correction is a new row, and the
# only write path is the existing task-outcome incubation window.
RECURRENCE_MATCH_TABLE = Table(
    "pc_recurrence_match",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("match_key", identity_string(71), primary_key=True),
    Column("task_outcome_source_type", identity_string(MAX_SOURCE_TYPE_LENGTH), nullable=False),
    Column("task_outcome_source_id", identity_string(MAX_SOURCE_ID_LENGTH), nullable=False),
    Column("task_outcome_position", BigInteger, nullable=False),
    Column("failure_item_kind", String(16), nullable=False),
    Column("failure_item_index", Integer, nullable=False),
    Column("failure_item_digest", identity_string(71), nullable=False),
    Column("candidate_set_mode", String(32), nullable=False),
    Column("candidate_set_digest", identity_string(71), nullable=False),
    Column("result", String(16), nullable=False),
    Column("target_family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH)),
    Column("target_artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH)),
    Column("target_revision", Integer),
    Column("signature_key", _entry_text_type()),
    Column("payload", _canonical_payload_type(), nullable=False),
    ForeignKeyConstraint(("scope_id",), ("pc_scopes.scope_id",), ondelete="CASCADE"),
    UniqueConstraint(
        "scope_id",
        "task_outcome_source_type",
        "task_outcome_source_id",
        "failure_item_kind",
        "failure_item_index",
        name="uq_pc_recurrence_match_identity",
    ),
    CheckConstraint(
        "result IN ('matched', 'unmatched', 'ambiguous')",
        name="ck_pc_recurrence_match_result",
    ),
    CheckConstraint(
        "candidate_set_mode IN ('handoff_citations', 'scope_heads')",
        name="ck_pc_recurrence_match_candidate_set_mode",
    ),
    CheckConstraint(
        "failure_item_kind IN ('observation', 'check')",
        name="ck_pc_recurrence_match_failure_item_kind",
    ),
    CheckConstraint("task_outcome_position > 0", name="ck_pc_recurrence_match_position_positive"),
    CheckConstraint("failure_item_index >= 0", name="ck_pc_recurrence_match_item_index_nonnegative"),
)

RECURRENCE_OBSERVATION_TABLE = Table(
    "pc_recurrence_observation",
    SHARED_METADATA,
    Column("scope_id", identity_string(MAX_SCOPE_ID_LENGTH), primary_key=True),
    Column("observation_id", identity_string(71), primary_key=True),
    Column("selection_key", identity_string(71), nullable=False),
    Column("verdict_key", identity_string(71), nullable=False),
    Column("event", String(16), nullable=False),
    Column("match_basis", String(8), nullable=False),
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), nullable=False),
    Column("artifact_id", identity_string(MAX_ARTIFACT_ID_LENGTH), nullable=False),
    Column("revision", Integer, nullable=False),
    # A normalized cue is unbounded text, so only its 32-byte fingerprint is indexed.
    Column("signature_key", _entry_text_type(), nullable=False),
    Column("signature_key_hash", LargeBinary(32).with_variant(BINARY(32), "mysql"), nullable=False),
    Column("task_outcome_source_type", identity_string(MAX_SOURCE_TYPE_LENGTH), nullable=False),
    Column("task_outcome_source_id", identity_string(MAX_SOURCE_ID_LENGTH), nullable=False),
    Column("task_outcome_position", BigInteger, nullable=False),
    Column("payload", _canonical_payload_type(), nullable=False),
    ForeignKeyConstraint(("scope_id",), ("pc_scopes.scope_id",), ondelete="CASCADE"),
    UniqueConstraint("scope_id", "selection_key", name="uq_pc_recurrence_observation_selection"),
    UniqueConstraint("scope_id", "verdict_key", name="uq_pc_recurrence_observation_verdict"),
    Index("ix_pc_recurrence_observation_revision", "scope_id", "family", "artifact_id", "revision"),
    Index(
        "ix_pc_recurrence_observation_outcome",
        "scope_id",
        "task_outcome_source_type",
        "task_outcome_source_id",
        "task_outcome_position",
    ),
    Index("ix_pc_recurrence_observation_key", "scope_id", "signature_key_hash"),
    CheckConstraint(
        "event IN ('selected', 'recurred', 'avoided')",
        name="ck_pc_recurrence_observation_event",
    ),
    CheckConstraint("revision > 0", name="ck_pc_recurrence_observation_revision_positive"),
    CheckConstraint(
        "task_outcome_position > 0",
        name="ck_pc_recurrence_observation_position_positive",
    ),
)

RECURRENCE_TABLES = (RECURRENCE_MATCH_TABLE, RECURRENCE_OBSERVATION_TABLE)

GATEWAY_EPOCH_ADMISSION_TABLE = Table(
    "pc_gateway_epoch_admission",
    SHARED_METADATA,
    Column("singleton", Integer, primary_key=True, autoincrement=False),
)

GATEWAY_CONVERSATIONS_TABLE = Table(
    "pc_gateway_conversations",
    SHARED_METADATA,
    Column("handle", identity_string(64), primary_key=True),
    Column("session_key", identity_string(64), nullable=False),
    Column("active_key", identity_string(64)),
    Column("establishment_reference", identity_string(128), nullable=False),
    Column("compatibility", identity_string(1024), nullable=False),
    Column("lifecycle", identity_string(16), nullable=False),
    Column("expires_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
    Column("execution_state", identity_string(24), nullable=False),
    Column("owner", identity_string(128)),
    Column("process_generation", identity_string(64), nullable=False),
    Column("version", BigInteger, nullable=False),
    Column("snapshot_revision", BigInteger, nullable=False, server_default="0"),
    Column("last_transition_id", identity_string(128)),
    Column("request_hash", identity_string(64)),
    Column("result_version", BigInteger),
    UniqueConstraint("active_key", name="uq_pc_gateway_active"),
    UniqueConstraint("session_key", "establishment_reference", name="uq_pc_gateway_establishment"),
    UniqueConstraint("session_key", "last_transition_id", name="uq_pc_gateway_transition"),
    Index("ix_pc_gateway_expiry", "owner", "expires_at"),
)

GATEWAY_REPLAY_BLOCKS_TABLE = Table(
    "pc_gateway_replay_blocks",
    SHARED_METADATA,
    Column("epoch_handle", identity_string(64), primary_key=True),
    Column("message_anchor", identity_string(255), primary_key=True),
    Column("ordinal", BigInteger, nullable=False),
    Column("message_position", BigInteger, nullable=False),
    Column("insertion_position", Integer, nullable=False),
    Column("content", LargeBinary().with_variant(MEDIUMBLOB(), "mysql"), nullable=False),
    Column("core_binding", LargeBinary().with_variant(MEDIUMBLOB(), "mysql")),
    Column("metadata", LargeBinary().with_variant(MEDIUMBLOB(), "mysql")),
    Column("format_version", Integer, nullable=False, default=1),
    ForeignKeyConstraint(
        ("epoch_handle",),
        ("pc_gateway_conversations.handle",),
        ondelete="CASCADE",
    ),
    UniqueConstraint("epoch_handle", "ordinal", name="uq_pc_gateway_replay_blocks_ordinal"),
    Index(
        "ix_pc_gateway_replay_blocks_order",
        "epoch_handle",
        "message_position",
        "insertion_position",
        "ordinal",
    ),
    CheckConstraint("ordinal >= 0", name="ck_pc_gateway_replay_blocks_ordinal"),
    CheckConstraint("message_position >= 0", name="ck_pc_gateway_replay_blocks_message_position"),
    CheckConstraint("insertion_position >= 0", name="ck_pc_gateway_replay_blocks_insertion_position"),
    CheckConstraint("format_version > 0", name="ck_pc_gateway_replay_blocks_format_version"),
)

# Tool receipts span Epoch switches. Pending effects must outlive Epoch cleanup.
GATEWAY_TOOL_CALLS_TABLE = Table(
    "pc_gateway_tool_calls",
    SHARED_METADATA,
    Column("call_key", identity_string(64), primary_key=True),
    Column("invocation_key", identity_string(64), nullable=False),
    Column("claim_hash", identity_string(64), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("expires_at", BigInteger),
    Column("result", LargeBinary().with_variant(MEDIUMBLOB(), "mysql")),
    UniqueConstraint("invocation_key", name="uq_pc_gateway_tool_invocation"),
    Index("ix_pc_gateway_tool_expiry", "expires_at", "call_key"),
)

GATEWAY_PERSISTENCE_TABLES = (GATEWAY_CONVERSATIONS_TABLE, GATEWAY_REPLAY_BLOCKS_TABLE, GATEWAY_TOOL_CALLS_TABLE)

LEXICAL_PROJECTION_VERSIONS_TABLE = Table(
    "pc_lexical_projection_versions",
    SHARED_METADATA,
    Column("projection", String(128), primary_key=True),
    Column("analyzer_version", String(64), nullable=False),
)

VECTOR_BACKFILL_STATE_TABLE = Table(
    "pc_vector_backfill_state",
    SHARED_METADATA,
    Column("family", identity_string(MAX_ARTIFACT_FAMILY_LENGTH), primary_key=True),
    Column("profile_fingerprint", identity_string(64), nullable=False),
    Column("status", identity_string(16), nullable=False),
    Column("cursor_json", Text),
    Column("progress_json", Text, nullable=False),
    Column("last_error_code", identity_string(64)),
    Column("verified_at", DateTime(timezone=True).with_variant(DATETIME(fsp=6), "mysql")),
    Column("updated_at", DateTime(timezone=True).with_variant(DATETIME(fsp=6), "mysql"), nullable=False),
    CheckConstraint("family IN ('atomic-memory', 'topic-memory')", name="ck_pc_vector_backfill_family"),
    CheckConstraint("status IN ('running', 'verifying', 'failed', 'completed')", name="ck_pc_vector_backfill_status"),
    CheckConstraint(
        "(status = 'completed' AND verified_at IS NOT NULL) OR (status <> 'completed' AND verified_at IS NULL)",
        name="ck_pc_vector_backfill_verified",
    ),
    CheckConstraint(
        "(status = 'failed' AND last_error_code IS NOT NULL) OR (status <> 'failed' AND last_error_code IS NULL)",
        name="ck_pc_vector_backfill_error",
    ),
)

BUILTIN_TABLES = (
    SCOPE_TABLES
    + SHARED_TABLES
    + TOPIC_MEMORY_TABLES
    + MEMORY_TABLES
    + STATISTICS_TABLES
    + DECISION_OBSERVATION_TABLES
    + RECURRENCE_TABLES
    + (
        ARTIFACT_TAGS_TABLE,
        DREAM_RUNS_TABLE,
        RECEIPT_MIGRATION_REVIEW_TABLE,
        CONTEXT_BOOTSTRAP_RECEIPTS_TABLE,
        CONTEXT_PREPARE_DIAGNOSTICS_TABLE,
        LEXICAL_PROJECTION_VERSIONS_TABLE,
    )
)
