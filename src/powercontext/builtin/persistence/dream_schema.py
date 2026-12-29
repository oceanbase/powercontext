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

"""Read-only Dream preflight before business initialization.

This domain check does not replace RFC 1771's full-database readiness gate.
"""

from pathlib import Path

from sqlalchemy import CheckConstraint, Connection, inspect
from sqlalchemy.engine.reflection import Inspector
from sqlalchemy.ext.asyncio import AsyncEngine

from powercontext.builtin.persistence.database import begin_mysql_read_snapshot
from powercontext.builtin.persistence.tables import CANDIDATE_HEADS_TABLE, CANDIDATE_VERSIONS_TABLE


class DreamSchemaNotReadyError(RuntimeError):
    """Existing storage requires explicit unified maintenance before business use."""

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        super().__init__(
            f"{reason}: {detail}. Startup never migrates Dream storage. The versioned bundle accepts only empty "
            "targets and registered historical layouts; select the full Server bundle for supported upgrades. See "
            "docs/operate/database-migrations.md for the current acceptance boundary."
        )


async def assert_dream_schema_ready(
    engine: AsyncEngine,
    *,
    logical_references: bool = False,
    _archive_recovery: bool = False,
    _spawned_worker: bool = False,
) -> bool:
    """Check before any DDL and report whether the Server owns the database."""
    async with engine.connect() as connection:
        if connection.dialect.name == "sqlite":
            from powercontext.builtin.persistence.migrations.locking import assert_no_local_migration

            for _, name, filename in await connection.exec_driver_sql("PRAGMA database_list"):
                if name == "main" and filename:
                    assert_no_local_migration(Path(filename))
            # SQLite's legacy transaction mode does not begin a transaction for
            # SELECTs. Pin one read snapshot before checking authority against
            # projections, while still allowing concurrent WAL writers.
            await connection.exec_driver_sql("BEGIN")
        elif connection.dialect.name == "mysql":
            await begin_mysql_read_snapshot(connection)
        return await connection.run_sync(
            check_dream_schema,
            logical_references=logical_references,
            _archive_recovery=_archive_recovery,
            _spawned_worker=_spawned_worker,
        )


def check_dream_schema(
    connection: Connection,
    *,
    logical_references: bool = False,
    _archive_recovery: bool = False,
    _spawned_worker: bool = False,
) -> bool:
    inspector = inspect(connection)
    names = set(inspector.get_table_names())
    if "pc_schema_revision" in names:
        from powercontext.builtin.persistence.migrations.server_readiness import check_server_schema

        check_server_schema(
            connection,
            logical_references=logical_references,
            _archive_recovery=_archive_recovery,
            _startup=True,
            _spawned_worker=_spawned_worker,
        )
        if connection.dialect.name == "mysql":
            _check_managed_topic_recovery(connection)
        return True
    if logical_references:
        raise DreamSchemaNotReadyError(
            "migration_required", "Logical references require managed Server storage initialized with db-migrate"
        )
    _check_unmanaged_dream_schema(inspector, names)
    return False


def _check_unmanaged_dream_schema(inspector: Inspector, names: set[str]) -> None:
    if names & {"pc_catalog_change_candidate_heads", "pc_catalog_change_candidate_versions"}:
        raise DreamSchemaNotReadyError("unknown_baseline", "Unpublished Catalog Change storage is unsupported")
    old = names & {"pc_artifact_candidate_heads", "pc_artifact_candidate_versions"}
    current = names & {"pc_candidate_heads", "pc_candidate_versions"}
    if old:
        reason = "recovery_required" if current else "migration_required"
        raise DreamSchemaNotReadyError(reason, "Legacy or ambiguous Candidate storage")
    if current and len(current) != 2:
        raise DreamSchemaNotReadyError("recovery_required", "Incomplete Candidate table pair")
    if any(name.startswith(("pc_candidate_heads_", "pc_candidate_versions_", "pc_dream_upgrade_")) for name in names):
        raise DreamSchemaNotReadyError("recovery_required", "Unregistered Candidate migration residue")

    _check_candidate_constraints(inspector, names)

    for name, required in (
        ("pc_dream_runs", {"proposal_fingerprint"}),
        ("pc_artifact_processing_intents", {"consecutive_dream_attempts"}),
    ):
        if name in names and not required <= {column["name"] for column in inspector.get_columns(name)}:
            raise DreamSchemaNotReadyError(
                "migration_required", "Dream provenance, deduplication or scheduling needs upgrading"
            )
    if "pc_dream_runs" in names and not any(
        index["name"] == "ix_pc_dream_runs_proposal_fingerprint"
        and index["column_names"] == ["scope_id", "principal_key", "proposal_fingerprint"]
        for index in inspector.get_indexes("pc_dream_runs")
    ):
        raise DreamSchemaNotReadyError("migration_required", "Dream deduplication index is missing")


def _check_managed_topic_recovery(connection: Connection) -> None:
    from powercontext.builtin.persistence.migrations.models import MigrationError
    from powercontext.builtin.persistence.topic_memory_recovery_schema import BLOCKS, BUDGET, recovery_inventory

    # Managed admission owns column compatibility. Preserve the reservation
    # of Topic recovery names without bootstrapping or comparing local columns.
    if recovery_inventory(connection).keys() != {BUDGET, BLOCKS}:
        raise MigrationError("incompatible_schema", "Unexpected managed Topic recovery objects.")


def _check_candidate_constraints(inspector: Inspector, names: set[str]) -> None:
    for table in (CANDIDATE_VERSIONS_TABLE, CANDIDATE_HEADS_TABLE):
        if table.name not in names:
            continue
        columns = {column["name"] for column in inspector.get_columns(table.name)}
        required_checks = {
            constraint.name for constraint in table.constraints if isinstance(constraint, CheckConstraint)
        }
        checks = {constraint["name"] for constraint in inspector.get_check_constraints(table.name)}
        required_keys = {
            (tuple(key.column_keys), tuple(element.target_fullname for element in key.elements), key.ondelete)
            for key in table.foreign_key_constraints
        }
        actual_keys = set()
        for key in inspector.get_foreign_keys(table.name):
            ondelete = key.get("options", {}).get("ondelete")
            # MySQL-compatible servers omit their default RESTRICT action from
            # SHOW CREATE TABLE; NO ACTION has the same immediate semantics.
            if inspector.dialect.name == "mysql" and ondelete in {None, "NO ACTION"}:
                ondelete = "RESTRICT"
            actual_keys.add((
                tuple(key["constrained_columns"]),
                tuple(f"{key['referred_table']}.{column}" for column in key["referred_columns"]),
                ondelete,
            ))
        if not set(table.c.keys()) <= columns or not required_checks <= checks or not required_keys <= actual_keys:
            raise DreamSchemaNotReadyError("migration_required", "Candidate columns or constraints need upgrading")
