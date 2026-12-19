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

"""Explicit, resumable maintenance migration of processing scheduling state.

Stop all old hosts and Workers and pause input/API writes before applying.
Each apply call performs one bounded step and joins a caller-owned transaction.
Commit that transaction before invoking the next step. MySQL DDL may commit
independently; every DDL step therefore checks its actual postcondition again.
Ordinary runtime startup only bootstraps a provably empty database or validates
the completed marker. It never imports old work or discards old wave targets.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import timedelta
from typing import Any, cast

from pydantic import BaseModel
from sqlalchemy import (
    Boolean,
    Connection,
    and_,
    case,
    delete,
    exists,
    func,
    insert,
    inspect,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.mysql import TINYINT
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.builtin.persistence.processing import ArtifactProcessingPendingRepository
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.supervision import database_utc_now
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_AUTO_WAVE_TARGETS_TABLE as WAVES,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_BINDING_STATES_TABLE as STATES,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_INTENTS_TABLE as INTENTS,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_LEASES_TABLE as LEASES,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_MIGRATION_RECEIPTS_TABLE as RECEIPTS,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_PENDING_TABLE as PENDING,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_SCHEMA_TABLE as SCHEMA,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_SEQUENCES_TABLE as SEQUENCES,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACTS_TABLE,
    SOURCES_TABLE,
)
from powercontext.builtin.persistence.tables import (
    SOURCE_CURSORS_TABLE as CURSORS,
)
from powercontext.builtin.persistence.tables import (
    SOURCE_JOURNAL_HEADS_TABLE as HEADS,
)
from powercontext.builtin.persistence.tables import (
    TOPIC_MEMORY_PROCESSING_TARGETS_TABLE as TARGETS,
)
from powercontext.builtin.runtime.processing_registry import REGISTERED_PROCESSING_FAMILIES

PROCESSING_SCHEMA_VERSION = 1515
_TOPIC_BINDING = "topic-memory-source-window"
_DEFAULT_BINDINGS = {
    "memory-source-window": "memory",
    _TOPIC_BINDING: "topic-memory",
    "experience-incubation": "experience",
    "profile-source-window": "profile",
}
_STATE_COLUMNS = {
    "last_schedule_checkpoint_at": "DATETIME NULL",
    "scan_generation": "BIGINT NOT NULL DEFAULT 0",
    "scan_in_progress": "BOOLEAN NOT NULL DEFAULT 0",
    "scan_upper_pending_sequence": "BIGINT NULL",
}
# Intent columns of later releases: name -> (SQLite definition, MySQL definition). An intents table created before
# them gets them here; the markers are derived from the counters, and the claim and report columns start empty.
_INTENT_COLUMNS = {
    "is_requested": ("BOOLEAN NOT NULL DEFAULT 0", "BOOLEAN NOT NULL DEFAULT 0"),
    "is_dirty": ("BOOLEAN NOT NULL DEFAULT 0", "BOOLEAN NOT NULL DEFAULT 0"),
    "claim_token": ("VARCHAR(36)", "VARCHAR(36) NULL"),
    "claim_expires_at": ("DATETIME", "DATETIME(6) NULL"),
    "last_report": ("BLOB", "MEDIUMBLOB NULL"),
    "report_generation": ("BIGINT NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0"),
}
_MARKER_COLUMNS = ("is_requested", "is_dirty")
_INTENT_INDEXES = ("ix_pc_processing_intent_requested", "ix_pc_processing_intent_dirty")
# Phase prefix while those columns are added, followed by the phase to return to. It is written before the first
# ADD COLUMN, so the columns a later run finds under it are the ones this migration added.
_INTENT_COLUMNS_PHASE = "intent_columns:"
_NEW_TABLES = (SCHEMA, RECEIPTS, SEQUENCES, INTENTS, TARGETS)


class ProcessingSchemaNotReadyError(PersistenceError):
    """Processing state needs explicit offline migration or a matching mode."""

    def __init__(self, *, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class ProcessingMigrationPlan(BaseModel):
    schema_version: int = PROCESSING_SCHEMA_VERSION
    phase: str
    required: bool
    missing_state_columns: tuple[str, ...]
    missing_intent_columns: tuple[str, ...] = ()
    legacy_pending_count: int
    legacy_wave_count: int
    conservative_automatic_bindings: tuple[str, ...]
    # Differences in existing tables that this migration does not repair. Apply refuses while any remain.
    unsupported_schema: tuple[str, ...] = ()


class ProcessingMigrationProgress(BaseModel):
    phase: str
    processed: int = 0
    complete: bool = False


class ProcessingMigrationVerification(BaseModel):
    ready: bool
    issues: tuple[str, ...] = ()


async def plan_processing_migration(
    connection: AsyncConnection,
    *,
    config_manifest: Mapping[str, Any] | str | None = None,
) -> ProcessingMigrationPlan:
    """Inspect migration needs without writing or exposing per-Scope data."""

    columns = await _columns(connection, STATES.name)
    marker = await _marker(connection)
    manifest = _manifest(config_manifest)
    return ProcessingMigrationPlan(
        phase="uninitialized" if marker is None else str(marker["phase"]),
        required=marker is None
        or marker["phase"] != "complete"
        or await _intent_upgrade_pending(connection)
        or (
            config_manifest is not None
            and _deployment_manifest(str(marker["config_manifest"])) != _deployment_manifest(manifest)
        ),
        missing_state_columns=tuple(name for name in _STATE_COLUMNS if name not in columns),
        missing_intent_columns=await _missing_intent_columns(connection),
        legacy_pending_count=await _count_if_present(connection, PENDING),
        legacy_wave_count=await _count_if_present(connection, WAVES),
        conservative_automatic_bindings=_automatic_bindings(manifest),
        unsupported_schema=(
            *await _schema_issues(connection, repairable=False),
            *await _foreign_intent_columns(connection),
        ),
    )


async def bootstrap_processing_schema(
    connection: AsyncConnection,
    config_manifest: Mapping[str, Any] | str | None = None,
) -> None:
    """Mark an empty, current-schema database ready; never upgrade legacy work.

    Call after normal create_all, before any API, domain initializer or Worker
    can write. Existing complete databases are only checked. The absence of a
    marker alone is never proof that a database is new.
    """

    marker = await _marker(connection)
    if marker is not None:
        await assert_processing_schema_ready(connection, config_manifest)
        return
    columns = await _columns(connection, STATES.name)
    if not set(_STATE_COLUMNS) <= columns.keys():
        raise ProcessingSchemaNotReadyError(reason="Legacy processing schema requires offline processing migration")
    for table in _NEW_TABLES:
        if not await _has_table(connection, table.name):
            raise ProcessingSchemaNotReadyError(
                reason="Processing tables must be created before fresh database bootstrap"
            )
    await _seed_fresh_marker(connection, _manifest(config_manifest))
    marker = await _marker(connection, for_update=True)
    if marker is not None and marker["phase"] == "complete":
        await assert_processing_schema_ready(connection, config_manifest)
        return
    for table in (HEADS, SOURCES_TABLE, ARTIFACTS_TABLE, CURSORS, PENDING, WAVES, LEASES, STATES, INTENTS):
        if await _count_if_present(connection, table):
            raise ProcessingSchemaNotReadyError(reason="Existing processing data requires offline processing migration")
    problems = await _schema_issues(connection)
    if problems:
        raise ProcessingSchemaNotReadyError(reason="; ".join(problems))
    await _phase(connection, "complete")


async def _seed_fresh_marker(connection: AsyncConnection, manifest: str) -> None:
    values = {
        "singleton": 1,
        "schema_version": PROCESSING_SCHEMA_VERSION,
        "source_version": PROCESSING_SCHEMA_VERSION,
        "phase": "bootstrap",
        "migration_id": "fresh",
        "config_manifest": manifest,
    }
    if connection.dialect.name == "sqlite":
        statement = sqlite_insert(SCHEMA).values(**values).on_conflict_do_nothing()
    elif connection.dialect.name == "mysql":
        statement = (
            mysql_insert(SCHEMA).values(**values).on_duplicate_key_update(schema_version=SCHEMA.c.schema_version)
        )
    else:
        raise ProcessingSchemaNotReadyError(reason="Unsupported processing database dialect")
    # An upsert serializes fresh OceanBase candidates without a read/insert
    # race. Its marker is rolled back with this transaction on legacy detection.
    await connection.execute(statement)


async def assert_processing_schema_ready(
    connection: AsyncConnection,
    config_manifest: Mapping[str, Any] | str | None = None,
) -> None:
    """Reject incomplete migration and mixed deployment modes before dispatch."""

    marker = await _marker(connection)
    if marker is None or marker["schema_version"] != PROCESSING_SCHEMA_VERSION or marker["phase"] != "complete":
        raise ProcessingSchemaNotReadyError(
            reason="Processing schema is not ready; complete offline plan/apply/verify first"
        )
    if config_manifest is not None and _deployment_manifest(str(marker["config_manifest"])) != _deployment_manifest(
        _manifest(config_manifest)
    ):
        raise ProcessingSchemaNotReadyError(
            reason="Processing configuration differs from the completed maintenance manifest"
        )
    if not set(_STATE_COLUMNS) <= (await _columns(connection, STATES.name)).keys():
        raise ProcessingSchemaNotReadyError(reason="Processing scan schema is incomplete")
    problems = await _schema_issues(connection)
    if problems:
        raise ProcessingSchemaNotReadyError(reason="; ".join(problems))
    if await _intent_upgrade_pending(connection):
        raise ProcessingSchemaNotReadyError(
            reason="Processing intent markers are not indexed; complete offline plan/apply/verify first"
        )


async def apply_processing_migration(  # noqa: C901 - explicit durable maintenance phases
    connection: AsyncConnection,
    *,
    config_manifest: Mapping[str, Any] | str | None = None,
    migration_id: str = "rfc1515",
    batch_size: int = 100,
    add_intent_columns: bool = True,
) -> ProcessingMigrationProgress:
    """Apply one resumable step; caller commits this transaction before retry.

    A different manifest on an already migrated database is an offline mode
    switch. It requires a new migration ID and invalidates every old Lease, but
    never remaps domain inputs or increments accepted request counters again.

    An existing intents table without the columns of a later release first
    gets them, before any other step writes. A column of that name which this
    migration did not add is refused before anything changes.
    ``add_intent_columns=False`` is for a caller that adds and later removes
    those columns itself.
    """

    if not migration_id or len(migration_id) > 64:
        raise ProcessingSchemaNotReadyError(reason="Migration ID must contain 1 to 64 characters")
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size < 1:
        raise ProcessingSchemaNotReadyError(reason="Migration batch size must be a positive integer")
    manifest = _manifest(config_manifest)
    # This migration creates its missing tables and adds the scan state columns. Any other difference
    # in a table that already exists would only surface at verification, after Leases were invalidated
    # and the phase advanced, so it is refused before the first write of every step.
    unsupported = await _schema_issues(connection, repairable=False)
    if add_intent_columns:
        unsupported.extend(await _foreign_intent_columns(connection))
    if unsupported:
        raise ProcessingSchemaNotReadyError(
            reason="The processing schema of this database is not supported by this release and this migration "
            "does not upgrade it: " + "; ".join(unsupported) + ". Nothing was changed."
        )
    marker = await _marker(connection)
    # A run interrupted after its last ADD COLUMN leaves no column missing, and on a released layout no index
    # either, so the recorded phase alone says this step is unfinished.
    resuming = marker is not None and str(marker["phase"]).startswith(_INTENT_COLUMNS_PHASE)
    if add_intent_columns and (resuming or await _intent_upgrade_pending(connection)):
        marker = await _marker(connection, for_update=True)
        if marker is None:
            raise ProcessingSchemaNotReadyError(reason="An intents table without a migration marker is not supported")
        phase = str(marker["phase"])
        if not phase.startswith(_INTENT_COLUMNS_PHASE):
            # Committed as its own step: MySQL commits each ADD COLUMN, and an interrupted run must
            # leave a phase that plan, verify and startup report as unfinished.
            await _phase(connection, _INTENT_COLUMNS_PHASE + phase)
            return ProcessingMigrationProgress(phase=_INTENT_COLUMNS_PHASE + phase)
        await _upgrade_intent_columns(connection)
        await _phase(connection, phase.removeprefix(_INTENT_COLUMNS_PHASE))
        return ProcessingMigrationProgress(phase=phase.removeprefix(_INTENT_COLUMNS_PHASE))
    if marker is None:
        await connection.run_sync(lambda sync: SCHEMA.create(sync, checkfirst=True))
        await connection.execute(
            insert(SCHEMA).values(
                singleton=1,
                schema_version=PROCESSING_SCHEMA_VERSION,
                source_version=1490,
                phase="schema",
                migration_id=migration_id,
                config_manifest=manifest,
            )
        )
        return ProcessingMigrationProgress(phase="schema")
    if marker["phase"] == "complete":
        if _deployment_manifest(str(marker["config_manifest"])) == _deployment_manifest(manifest):
            return ProcessingMigrationProgress(phase="complete", complete=True)
        if marker["migration_id"] == migration_id:
            raise ProcessingSchemaNotReadyError(reason="A mode switch requires a new migration ID")
        await connection.execute(
            update(SCHEMA)
            .where(SCHEMA.c.singleton == 1)
            .values(
                source_version=PROCESSING_SCHEMA_VERSION,
                phase="invalidate",
                migration_id=migration_id,
                config_manifest=manifest,
            )
        )
        return ProcessingMigrationProgress(phase="invalidate")
    if marker["migration_id"] != migration_id or marker["config_manifest"] != manifest:
        raise ProcessingSchemaNotReadyError(reason="Resume the unfinished migration with its original ID and manifest")
    phase = str(marker["phase"])
    if phase == "schema":
        for table in (*_NEW_TABLES, STATES):
            if not await _has_table(connection, table.name):
                await connection.run_sync(lambda sync, owned=table: owned.create(sync, checkfirst=True))
                return ProcessingMigrationProgress(phase="schema")
        columns = await _columns(connection, STATES.name)
        for name, definition in _STATE_COLUMNS.items():
            if name not in columns:
                # Names/definitions are fixed constants, never user SQL.
                await connection.exec_driver_sql(f"ALTER TABLE {STATES.name} ADD COLUMN {name} {definition}")
                return ProcessingMigrationProgress(phase="schema")
        problems = await _schema_issues(connection)
        if problems:
            raise ProcessingSchemaNotReadyError(reason="; ".join(problems))
        await _phase(connection, "invalidate")
        return ProcessingMigrationProgress(phase="invalidate")
    if phase == "invalidate":
        holder = "migration-" + hashlib.sha256(migration_id.encode()).hexdigest()[:24]
        expired_at = await database_utc_now(connection) - timedelta(seconds=1)
        await connection.execute(
            update(LEASES).values(
                holder_id=holder, supervisor_generation=LEASES.c.supervisor_generation + 1, lease_expires_at=expired_at
            )
        )
        next_phase = "backfill" if marker["source_version"] < PROCESSING_SCHEMA_VERSION else "verify"
        await _phase(connection, next_phase)
        return ProcessingMigrationProgress(phase=next_phase)
    if phase == "backfill":
        keys = await _unmapped_keys(connection, migration_id, manifest, batch_size)
        for binding_name, scope_id in keys:
            await _migrate_scope(connection, migration_id, manifest, binding_name, scope_id)
        if not keys:
            await _phase(connection, "checkpoint")
            return ProcessingMigrationProgress(phase="checkpoint")
        return ProcessingMigrationProgress(phase="backfill", processed=len(keys))
    if phase == "checkpoint":
        await connection.execute(
            update(STATES)
            .where(STATES.c.last_schedule_checkpoint_at.is_(None))
            .values(last_schedule_checkpoint_at=STATES.c.last_auto_wave_completed_at)
        )
        await _phase(connection, "verify")
        return ProcessingMigrationProgress(phase="verify")
    if phase == "verify":
        report = await verify_processing_migration(
            connection, config_manifest=config_manifest, intent_markers=add_intent_columns
        )
        if report.issues:
            raise ProcessingSchemaNotReadyError(
                reason="Processing migration verification failed: " + "; ".join(report.issues)
            )
        await _phase(connection, "cleanup")
        return ProcessingMigrationProgress(phase="cleanup")
    if phase == "cleanup":
        # Only scheduling snapshots are obsolete. Topic Pending, Cursor, budget
        # and evidence remain domain-owned. Keep the empty legacy table so
        # create_all cannot accidentally change upgrade detection.
        await connection.execute(delete(WAVES))
        await _phase(connection, "complete")
        return ProcessingMigrationProgress(phase="complete", complete=True)
    raise ProcessingSchemaNotReadyError(reason="Unknown processing migration phase")


async def verify_processing_migration(  # noqa: C901 - independent persisted invariants
    connection: AsyncConnection,
    *,
    config_manifest: Mapping[str, Any] | str | None = None,
    intent_markers: bool = True,
) -> ProcessingMigrationVerification:
    """Check durable postconditions using bounded pages, including on resume.

    ``intent_markers=False`` leaves out the marker indexes, for a caller that
    adds the marker columns without them and removes them again.
    """

    marker = await _marker(connection)
    if marker is None:
        return ProcessingMigrationVerification(ready=False, issues=("missing migration marker",))
    if str(marker["phase"]).startswith(_INTENT_COLUMNS_PHASE):
        # The schema checks below would report the columns this step has yet to add or index.
        return ProcessingMigrationVerification(ready=False, issues=("intent marker backfill is not complete",))
    issues: list[str] = []
    if marker["schema_version"] != PROCESSING_SCHEMA_VERSION:
        issues.append("unsupported schema version")
    if config_manifest is not None and _deployment_manifest(str(marker["config_manifest"])) != _deployment_manifest(
        _manifest(config_manifest)
    ):
        issues.append("configuration manifest mismatch")
    if not set(_STATE_COLUMNS) <= (await _columns(connection, STATES.name)).keys():
        issues.append("incomplete scan state columns")
    for table in _NEW_TABLES:
        if not await _has_table(connection, table.name):
            issues.append("missing " + table.name)
    if not issues:
        issues.extend(await _schema_issues(connection))
    if not issues and intent_markers and await _intent_upgrade_pending(connection):
        issues.append("intent markers are not indexed")
    if issues:
        return ProcessingMigrationVerification(ready=False, issues=tuple(issues))
    if marker["phase"] not in {"verify", "cleanup", "complete"}:
        return ProcessingMigrationVerification(ready=False, issues=("migration backfill is not complete",))
    migration_id = str(marker["migration_id"])
    manifest = str(marker["config_manifest"])
    if marker["source_version"] < PROCESSING_SCHEMA_VERSION and marker["phase"] != "complete":
        if await _unmapped_keys(connection, migration_id, manifest, 1):
            issues.append("legacy inputs remain without migration receipts")
        after: tuple[str, str] | None = None
        while True:
            statement = select(RECEIPTS).where(RECEIPTS.c.migration_id == migration_id)
            if after is not None:
                statement = statement.where(
                    or_(
                        RECEIPTS.c.binding_name > after[0],
                        and_(RECEIPTS.c.binding_name == after[0], RECEIPTS.c.scope_id > after[1]),
                    )
                )
            rows = (
                (await connection.execute(statement.order_by(RECEIPTS.c.binding_name, RECEIPTS.c.scope_id).limit(100)))
                .mappings()
                .all()
            )
            if not rows:
                break
            for receipt in rows:
                binding, scope = str(receipt["binding_name"]), str(receipt["scope_id"])
                intent = await ArtifactProcessingIntentRepository().load(connection, scope, binding)
                if (
                    intent is None
                    or intent.requested_generation < receipt["requested_generation"]
                    or intent.dirty_generation < receipt["dirty_generation"]
                ):
                    issues.append("receipt has no matching invocation and dirty state")
                    break
                snapshot = await _snapshot(connection, binding, scope)
                if _snapshot_bytes(snapshot) != bytes(receipt["source_snapshot"]):
                    issues.append("legacy inputs or Cursor changed during maintenance")
                    break
                if receipt["source_through"] > 0 and receipt["requested_generation"] > 0 and binding == _TOPIC_BINDING:
                    target = (
                        (
                            await connection.execute(
                                select(TARGETS).where(TARGETS.c.binding_name == binding, TARGETS.c.scope_id == scope)
                            )
                        )
                        .mappings()
                        .one_or_none()
                    )
                    if (
                        target is None
                        or target["source_through"] < receipt["source_through"]
                        or target["target_request_generation"] != receipt["requested_generation"]
                    ):
                        issues.append("accepted Topic target is missing or changed")
                        break
            if issues:
                break
            after = str(rows[-1]["binding_name"]), str(rows[-1]["scope_id"])
    invalid = await connection.scalar(
        select(func.count())
        .select_from(INTENTS)
        .where(
            or_(
                INTENTS.c.clean_generation < 0,
                INTENTS.c.clean_generation > INTENTS.c.dirty_generation,
                INTENTS.c.handled_generation < 0,
                INTENTS.c.handled_generation > INTENTS.c.requested_generation,
                INTENTS.c.pending_sequence <= 0,
            )
        )
    )
    if invalid:
        issues.append("intent counter invariant violated")
    maximum = int(await connection.scalar(select(func.max(INTENTS.c.pending_sequence))) or 0)
    sequence = int(await connection.scalar(select(SEQUENCES.c.sequence).where(SEQUENCES.c.singleton == 1)) or 0)
    if sequence < maximum:
        issues.append("sequence allocator is behind registered intents")
    return ProcessingMigrationVerification(ready=not issues and marker["phase"] == "complete", issues=tuple(issues))


async def _migrate_scope(
    connection: AsyncConnection, migration_id: str, manifest: str, binding_name: str, scope_id: str
) -> None:
    if binding_name not in _bindings(manifest):
        raise ProcessingSchemaNotReadyError(reason="Legacy binding has no explicit Family mapping: " + binding_name)
    snapshot = await _snapshot(connection, binding_name, scope_id)
    cursor = int(snapshot["cursor"])
    if int(snapshot["completed_through"]) > cursor:
        raise ProcessingSchemaNotReadyError(reason="Completed legacy target is not covered by its Cursor")
    pending_through = int(snapshot["pending_through"])
    dirty = max(int(snapshot["head"]), pending_through) > cursor
    unhandled = int(snapshot["flush"]) > int(snapshot["handled_flush"])
    conservative = (
        binding_name in _automatic_bindings(manifest) and pending_through > cursor and int(snapshot["wave_count"]) == 0
    )
    accepted = unhandled or conservative or int(snapshot["unfinished_count"]) > 0
    through = max(pending_through if unhandled or conservative else 0, int(snapshot["unfinished_through"]))
    if through > int(snapshot["head"]):
        raise ProcessingSchemaNotReadyError(reason="Legacy processing target exceeds its Source head")
    intents = ArtifactProcessingIntentRepository()
    intent = await intents.ensure(connection, scope_id, binding_name)
    if dirty and intent.dirty_generation == intent.clean_generation:
        intent = await intents.mark_dirty(connection, scope_id, binding_name)
    if accepted and intent.requested_generation == intent.handled_generation:
        intent = await intents.request(connection, scope_id, binding_name)
    if binding_name == _TOPIC_BINDING:
        if dirty and int(snapshot["head"]) > pending_through:
            await ArtifactProcessingPendingRepository().raise_source(
                connection, scope_id, binding_name, int(snapshot["head"])
            )
        if accepted:
            target = (
                (
                    await connection.execute(
                        select(TARGETS)
                        .where(TARGETS.c.binding_name == binding_name, TARGETS.c.scope_id == scope_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            values = {
                "target_request_generation": intent.requested_generation,
                "source_through": through,
                "captured_flush_generation": int(snapshot["flush"]),
                "observed_dirty_generation": intent.dirty_generation,
            }
            if target is None:
                await connection.execute(insert(TARGETS).values(binding_name=binding_name, scope_id=scope_id, **values))
            else:
                values["source_through"] = max(through, int(target["source_through"]))
                await connection.execute(
                    update(TARGETS)
                    .where(TARGETS.c.binding_name == binding_name, TARGETS.c.scope_id == scope_id)
                    .values(**values)
                )
    # A receipt and all of its side effects commit together. Existence is tested
    # by the bounded anti-join before processing; it never executes an upsert++.
    await connection.execute(
        insert(RECEIPTS).values(
            migration_id=migration_id,
            binding_name=binding_name,
            scope_id=scope_id,
            source_snapshot=_snapshot_bytes(await _snapshot(connection, binding_name, scope_id)),
            requested_generation=intent.requested_generation,
            dirty_generation=intent.dirty_generation,
            source_through=through,
        )
    )


async def _snapshot(connection: AsyncConnection, binding_name: str, scope_id: str) -> dict[str, int]:
    pending = await ArtifactProcessingPendingRepository().load(connection, scope_id, binding_name)
    cursor = await SourceCursorRepository().load(connection, scope_id, binding_name)
    wave = (
        (
            await connection.execute(
                select(
                    func.count().label("count"),
                    func.sum(case((WAVES.c.completed.is_(False), 1), else_=0)).label("unfinished_count"),
                    func.max(case((WAVES.c.completed.is_(False), WAVES.c.source_through), else_=0)).label(
                        "unfinished_through"
                    ),
                    func.max(case((WAVES.c.completed.is_(True), WAVES.c.source_through), else_=0)).label(
                        "completed_through"
                    ),
                ).where(WAVES.c.binding_name == binding_name, WAVES.c.scope_id == scope_id)
            )
        )
        .mappings()
        .one()
    )
    return {
        "pending_through": 0 if pending is None else pending.source_through,
        "flush": 0 if pending is None else pending.flush_generation,
        "handled_flush": 0 if pending is None else pending.handled_flush_generation,
        "cursor": 0 if cursor is None else cursor.cursor.sequence,
        "cursor_generation": 0 if cursor is None else cursor.generation,
        "head": int(await connection.scalar(select(HEADS.c.position).where(HEADS.c.scope_id == scope_id)) or 0),
        "wave_count": int(wave["count"]),
        "unfinished_count": int(wave["unfinished_count"] or 0),
        "unfinished_through": int(wave["unfinished_through"] or 0),
        "completed_through": int(wave["completed_through"] or 0),
    }


async def _unmapped_keys(
    connection: AsyncConnection, migration_id: str, manifest: str, limit: int
) -> tuple[tuple[str, str], ...]:
    queries = [select(PENDING.c.binding_name, PENDING.c.scope_id), select(WAVES.c.binding_name, WAVES.c.scope_id)]
    queries.extend(select(literal(binding).label("binding_name"), HEADS.c.scope_id) for binding in _bindings(manifest))
    keys = queries[0].union(*queries[1:]).subquery()
    recorded = exists(
        select(1).where(
            RECEIPTS.c.migration_id == migration_id,
            RECEIPTS.c.binding_name == keys.c.binding_name,
            RECEIPTS.c.scope_id == keys.c.scope_id,
        )
    )
    rows = await connection.execute(
        select(keys.c.binding_name, keys.c.scope_id)
        .where(~recorded)
        .order_by(keys.c.binding_name, keys.c.scope_id)
        .limit(limit)
    )
    return tuple((str(binding), str(scope)) for binding, scope in rows)


async def _phase(connection: AsyncConnection, phase: str) -> None:
    await connection.execute(update(SCHEMA).where(SCHEMA.c.singleton == 1).values(phase=phase))


async def _marker(connection: AsyncConnection, *, for_update: bool = False) -> Mapping[str, Any] | None:
    if not await _has_table(connection, SCHEMA.name):
        return None
    statement = select(SCHEMA).where(SCHEMA.c.singleton == 1)
    if for_update:
        statement = statement.with_for_update()
    row = (await connection.execute(statement)).mappings().one_or_none()
    return None if row is None else dict(row)


async def _columns(connection: AsyncConnection, table_name: str) -> dict[str, dict[str, Any]]:
    if not await _has_table(connection, table_name):
        return {}
    columns = await connection.run_sync(lambda sync: inspect(sync).get_columns(table_name))
    return {str(column["name"]): dict(column) for column in columns}


async def _schema_issues(connection: AsyncConnection, *, repairable: bool = True) -> list[str]:  # noqa: C901 - DDL postconditions
    """Validate existing DDL, not merely the presence of an earlier ADD COLUMN.

    With ``repairable=False``, leave out what the migration brings itself: a
    table that does not exist yet, a missing scan state column and a missing
    intent column of a later release.
    """

    problems: list[str] = []
    for table in (*_NEW_TABLES, STATES):
        columns = await _columns(connection, table.name)
        if not columns and not repairable:
            continue
        for expected in table.columns:
            actual = columns.get(expected.name)
            if actual is None:
                if not repairable and (
                    (table is STATES and expected.name in _STATE_COLUMNS)
                    or (table is INTENTS and expected.name in _INTENT_COLUMNS)
                ):
                    continue
                problems.append(f"missing {table.name}.{expected.name}")
                continue
            mysql_boolean = (
                connection.dialect.name == "mysql"
                and isinstance(expected.type, Boolean)
                and isinstance(actual["type"], TINYINT)
                and getattr(actual["type"], "display_width", None) in {None, 1}
            )
            if actual["type"]._type_affinity is not expected.type._type_affinity and not mysql_boolean:
                problems.append(f"incompatible type for {table.name}.{expected.name}")
            if bool(actual["nullable"]) != expected.nullable:
                problems.append(f"incompatible nullability for {table.name}.{expected.name}")
            if expected.server_default is not None:
                actual_default = str(actual.get("default") or "").strip("()'\"")
                if actual_default != str(getattr(expected.server_default, "arg", None)):
                    problems.append(f"incompatible default for {table.name}.{expected.name}")
        if columns:
            primary = await connection.run_sync(lambda sync, owned=table: inspect(sync).get_pk_constraint(owned.name))
            if tuple(primary.get("constrained_columns") or ()) != tuple(column.name for column in table.primary_key):
                problems.append(f"incompatible primary key for {table.name}")
    if not problems and (repairable or await _has_table(connection, INTENTS.name)):
        unique = await connection.run_sync(lambda sync: inspect(sync).get_unique_constraints(INTENTS.name))
        if not any(tuple(item.get("column_names") or ()) == ("pending_sequence",) for item in unique):
            problems.append("intent pending sequence is not unique")
    return problems


async def _missing_intent_columns(connection: AsyncConnection) -> tuple[str, ...]:
    columns = await _columns(connection, INTENTS.name)
    return tuple(name for name in _INTENT_COLUMNS if columns and name not in columns)


async def _intent_upgrade_pending(connection: AsyncConnection) -> bool:
    if not await _has_table(connection, INTENTS.name):
        return False
    if await _missing_intent_columns(connection):
        return True
    indexes = await connection.run_sync(lambda sync: inspect(sync).get_indexes(INTENTS.name))
    return not set(_INTENT_INDEXES) <= {index["name"] for index in indexes}


async def _foreign_intent_columns(connection: AsyncConnection) -> list[str]:
    """Intent columns found while their upgrade is pending that neither this migration nor a release added."""

    if not await _intent_upgrade_pending(connection):
        return []
    marker = await _marker(connection)
    if marker is not None and str(marker["phase"]).startswith(_INTENT_COLUMNS_PHASE):
        return []
    # SQLite and the native backends both match column names without regard to case.
    present = {name.lower() for name in await _columns(connection, INTENTS.name)}
    indexes = {
        str(index["name"]).lower()
        for index in await connection.run_sync(lambda sync: inspect(sync).get_indexes(INTENTS.name))
    }
    # A release that has the markers created them with their indexes, before the claim and report columns existed.
    released = set(_MARKER_COLUMNS) if set(_MARKER_COLUMNS) <= present and set(_INTENT_INDEXES) <= indexes else set()
    return [
        f"{INTENTS.name}.{name} was not added by this migration"
        for name in _INTENT_COLUMNS
        if name in present and name not in released
    ]


async def _upgrade_intent_columns(connection: AsyncConnection) -> None:
    """Add the intent columns of later releases, derive their values, then index them.

    Runs under the intent columns phase, so every column of that name that it
    finds is one it added. MySQL commits each DDL statement; a run interrupted
    anywhere here derives the values again on the next run.
    """

    for name in await _missing_intent_columns(connection):
        definition = _INTENT_COLUMNS[name][connection.dialect.name == "mysql"]
        # Names/definitions are fixed constants, never user SQL.
        await connection.exec_driver_sql(f"ALTER TABLE {INTENTS.name} ADD COLUMN {name} {definition}")
    requested = INTENTS.c.requested_generation > INTENTS.c.handled_generation
    dirty = INTENTS.c.dirty_generation > INTENTS.c.clean_generation
    await connection.execute(
        update(INTENTS)
        .where(or_(INTENTS.c.is_requested != requested, INTENTS.c.is_dirty != dirty))
        .values(is_requested=requested, is_dirty=dirty)
    )
    existing = {
        index["name"] for index in await connection.run_sync(lambda sync: inspect(sync).get_indexes(INTENTS.name))
    }
    for index in INTENTS.indexes:
        if index.name in _INTENT_INDEXES and index.name not in existing:
            await connection.run_sync(lambda sync, owned=index: owned.create(sync))


async def _has_table(connection: AsyncConnection, name: str) -> bool:
    return bool(await connection.run_sync(lambda sync: inspect(sync).has_table(name)))


async def _count_if_present(connection: AsyncConnection, table: Any) -> int:
    if not await _has_table(connection, table.name):
        return 0
    return int(await connection.scalar(select(func.count()).select_from(table)) or 0)


def _manifest(value: Mapping[str, Any] | str | None) -> str:
    decoded = json.loads(value) if isinstance(value, str) else dict(value or {})
    if not isinstance(decoded, dict):
        raise ProcessingSchemaNotReadyError(reason="Processing manifest must be a JSON object")
    if decoded.get("mode", "global") not in {"global", "dedicated"}:
        raise ProcessingSchemaNotReadyError(reason="Unknown processing Supervisor mode")
    return json.dumps(decoded, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _deployment_manifest(manifest: str) -> str:
    value = json.loads(manifest)
    value.pop("legacy_automatic_bindings", None)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def unregistered_families(manifest: Mapping[str, Any] | str | None) -> tuple[str, ...]:
    """The Families a Processing declaration names that this release registers no Worker for, in sorted order."""
    try:
        families = json.loads(_manifest(manifest))["capabilities"]
        return tuple(sorted({name for name in families if name not in REGISTERED_PROCESSING_FAMILIES}))
    except (ProcessingSchemaNotReadyError, KeyError, TypeError, ValueError):
        # A malformed declaration names nothing to report here; the readiness refusal reports the declaration.
        return ()


def widens_capabilities(persisted: Mapping[str, Any] | str | None, configured: Mapping[str, Any] | str | None) -> bool:
    """Whether ``configured`` only adds capabilities to the declaration a database already stores.

    Mode and bindings repeat the persisted declaration and every persisted capability stays, so nothing another
    instance could disagree with is withdrawn. Who may adopt the change without the offline switch is the caller's
    decision: only the one process of a database may.
    """
    try:
        stored, target = (json.loads(_manifest(value)) for value in (persisted, configured))
        stored_families, target_families = stored["capabilities"], target["capabilities"]
    except (ProcessingSchemaNotReadyError, KeyError, TypeError, ValueError):
        # A missing or malformed declaration is not a widening; the readiness gate refuses it.
        return False
    if not isinstance(stored_families, list) or not isinstance(target_families, list):
        return False
    if unregistered_families(target):
        # The runtime has no Worker for such a Family, and the switch refuses it too. Once recorded, the declaration
        # could not be left again without a recovery.
        return False
    return (
        stored.get("mode", "global") == target.get("mode", "global")
        and stored.get("bindings", _DEFAULT_BINDINGS) == target.get("bindings", _DEFAULT_BINDINGS)
        and set(stored_families) < set(target_families)
    )


def persisted_processing_manifest(connection: Connection) -> dict[str, Any] | None:
    """The declaration a managed database stores, read without a business runtime; None where it has none."""
    if SCHEMA.name not in inspect(connection).get_table_names():
        return None
    row = connection.exec_driver_sql(
        "SELECT config_manifest FROM pc_artifact_processing_schema WHERE singleton=1"
    ).first()
    return json.loads(row[0]) if row is not None else None


def _bindings(manifest: str) -> dict[str, str]:
    value = json.loads(manifest).get("bindings", _DEFAULT_BINDINGS)
    if not isinstance(value, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in value.items()):
        raise ProcessingSchemaNotReadyError(reason="Manifest bindings must map stable binding names to Family names")
    return cast(dict[str, str], value)


def _automatic_bindings(manifest: str) -> tuple[str, ...]:
    value = json.loads(manifest).get("legacy_automatic_bindings", [_TOPIC_BINDING])
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ProcessingSchemaNotReadyError(reason="Legacy automatic bindings must be a list")
    return tuple(value)


def _snapshot_bytes(value: Mapping[str, int]) -> bytes:
    return json.dumps(dict(value), sort_keys=True, separators=(",", ":")).encode()


__all__ = [
    "PROCESSING_SCHEMA_VERSION",
    "ProcessingMigrationPlan",
    "ProcessingMigrationProgress",
    "ProcessingMigrationVerification",
    "ProcessingSchemaNotReadyError",
    "apply_processing_migration",
    "assert_processing_schema_ready",
    "bootstrap_processing_schema",
    "persisted_processing_manifest",
    "plan_processing_migration",
    "unregistered_families",
    "verify_processing_migration",
    "widens_capabilities",
]
