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

"""Cumulative 000 domain step for repairing blank or missing Scope descriptors."""

from __future__ import annotations

from sqlalchemy import Connection, column, inspect, select, table, text

from powercontext.builtin.persistence.migrations.models import MigrationError

# Authoritative historical domain tables that reference a Scope (excludes audit/probe tables
# such as pc_access_audit and retained diagnostic tables such as pc_context_prepare_diagnostics
# so denied checks or deleted Scopes are never recreated).
AUTHORITATIVE_SCOPE_TABLES: tuple[str, ...] = (
    "pc_scope_context_references",
    "pc_scope_external_references",
    "pc_scope_creation_requests",
    "pc_scope_settings",
    "pc_scope_bindings",
    "pc_sources",
    "pc_source_journal_heads",
    "pc_artifacts",
    "pc_artifact_handles",
    "pc_artifact_heads",
    "pc_artifact_lineage_sources",
    "pc_artifact_source_locators",
    "pc_artifact_lineage_artifacts",
    "pc_candidate_versions",
    "pc_candidate_heads",
    "pc_profile_policies",
    "pc_memory_source_windows",
    "pc_source_cursors",
    "pc_artifact_processing_pending",
    "pc_artifact_processing_auto_wave_targets",
    "pc_artifact_processing_intents",
    "pc_topic_memory_processing_targets",
    "pc_artifact_processing_migration_receipts",
    "pc_topic_memory_work_budgets",
    "pc_topic_memory_work_blocks",
    "pc_topic_memory_revision_publications",
    "pc_topic_memory_active_topics",
    "pc_topic_memory_active_chunks",
    "pc_connector_checkpoints",
    "pc_source_collect_targets",
    "pc_external_skill_registrations",
    "pc_skill_packages",
    "pc_agent_skill_targets",
    "pc_skill_publications",
    "pc_model_usage_daily",
    "pc_recall_token_daily",
    "pc_recall_effort_daily",
    "pc_memory_entry_versions",
    "pc_memory_entry_heads",
    "pc_artifact_tags",
    "pc_decision_observations",
    "pc_dream_runs",
    "pc_receipt_migration_review",
    "pc_context_bootstrap_receipts",
    "pc_recurrence_match",
    "pc_recurrence_observation",
)


def _missing_scope_ids(connection: Connection) -> set[str]:
    scope_ids: set[str] = set()
    inspector = inspect(connection)
    existing_tables = set(inspector.get_table_names())
    scopes = table("pc_scopes", column("scope_id"))
    for name in AUTHORITATIVE_SCOPE_TABLES:
        if name not in existing_tables:
            continue
        columns = {c["name"] for c in inspector.get_columns(name)}
        if "scope_id" not in columns:
            continue
        src = table(name, column("scope_id"))
        # Filter against pc_scopes in SQL so detection uses the same database
        # collation as INSERT ... WHERE NOT EXISTS (e.g., seekDB/OceanBase trailing spaces).
        stmt = (
            select(src.c.scope_id)
            .distinct()
            .where(
                src.c.scope_id.is_not(None),
                ~select(1).select_from(scopes).where(scopes.c.scope_id == src.c.scope_id).exists(),
            )
        )
        rows = connection.execute(stmt)
        scope_ids.update(str(row[0]) for row in rows if row[0])
    return scope_ids


def _is_blank(value: object) -> bool:
    return value is None or not str(value).strip()


def count_invalid_scope_descriptors(connection: Connection) -> int:
    """Return the count of pc_scopes rows or referenced scopes needing descriptor repair."""
    rows = connection.execute(
        text("SELECT title, summary, scope_id_search, title_search, summary_search FROM pc_scopes")
    ).tuples()
    blank_count = sum(1 for row in rows if any(_is_blank(val) for val in row))
    return blank_count + len(_missing_scope_ids(connection))


def repair_scope_descriptors(connection: Connection) -> None:
    """Backfill missing scopes and repair blank title/summary/search fields."""
    for scope_id in sorted(_missing_scope_ids(connection)):
        connection.execute(
            text(
                "INSERT INTO pc_scopes (scope_id,title,summary,scope_id_search,title_search,summary_search,version) "
                "SELECT :scope,:scope,:scope,:scope,:scope,:scope,1 "
                "WHERE NOT EXISTS (SELECT 1 FROM pc_scopes WHERE scope_id=:scope)"
            ),
            {"scope": scope_id},
        )
    rows = connection.execute(
        text("SELECT scope_id, title, summary, scope_id_search, title_search, summary_search FROM pc_scopes")
    ).mappings()
    for row in rows:
        scope_id = str(row["scope_id"])
        title = row["title"]
        summary = row["summary"]
        scope_id_search = row["scope_id_search"]
        title_search = row["title_search"]
        summary_search = row["summary_search"]

        new_title = scope_id if _is_blank(title) else str(title)
        new_summary = scope_id if _is_blank(summary) else str(summary)
        new_scope_id_search = scope_id if _is_blank(scope_id_search) else str(scope_id_search)
        new_title_search = new_title if _is_blank(title_search) else str(title_search)
        new_summary_search = new_summary if _is_blank(summary_search) else str(summary_search)

        if (
            new_title != title
            or new_summary != summary
            or new_scope_id_search != scope_id_search
            or new_title_search != title_search
            or new_summary_search != summary_search
        ):
            connection.execute(
                text(
                    "UPDATE pc_scopes SET "
                    "title = :title, summary = :summary, "
                    "scope_id_search = :scope_id_search, "
                    "title_search = :title_search, "
                    "summary_search = :summary_search "
                    "WHERE scope_id = :scope_id"
                ),
                {
                    "scope_id": scope_id,
                    "title": new_title,
                    "summary": new_summary,
                    "scope_id_search": new_scope_id_search,
                    "title_search": new_title_search,
                    "summary_search": new_summary_search,
                },
            )


def preflight(connection, *, configuration):
    return


def apply(connection, *, configuration):
    repair_scope_descriptors(connection)


def verify(connection, *, configuration):
    if count_invalid_scope_descriptors(connection) > 0:
        raise MigrationError(
            "scope_descriptors_repair_failed",
            "Scope descriptors still contain blank or missing entries after repair.",
        )


def validate(connection, *, configuration):
    # Managed startup stays read-only and serves a read fallback for blank descriptors;
    # persistent repair is performed via db-migrate (000 or --bundle scope-descriptors).
    return
