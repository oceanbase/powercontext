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

"""Offline memory.v1 -> atomic-memory.v1 domain conversion.

The input models, hash algorithm, SQL columns and output encoding in this file
are frozen. Do not substitute today's Memory/Artifact repositories or models:
old history must retain its original interpretation. The normal projection
publisher remains the boundary for a deployment's current search format.

Legacy tables remain read-only evidence. Idempotency follows deterministic
identities and exact imported revisions, not a processing schema marker. Each
entry commits independently; retry verifies existing content before continuing.
No old cursor, accepted request, Source, or collection content is rewritten.
"""

from __future__ import annotations

import json
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from time import perf_counter
from types import SimpleNamespace
from typing import Any, ClassVar, Literal

import rfc8785
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError
from sqlalchemy import inspect, or_, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import Artifact
from powercontext.builtin.artifacts.search import analyze_text
from powercontext.builtin.authz import ArtifactOwnerRelation, PrincipalRef, ResourceRef
from powercontext.builtin.authz.repository import RelationalAccessRepository
from powercontext.builtin.persistence.atomic_memory_identity import legacy_entry_artifact_id
from powercontext.builtin.persistence.atomic_memory_index import (
    AtomicMemoryIndex,
    AtomicMemoryProjectionPublisher,
    PreparedAtomicMemoryProjection,
    atomic_memory_embedding_input_hash,
    atomic_memory_profile_fingerprint,
    drop_obsolete_atomic_memory_projection,
)
from powercontext.builtin.persistence.atomic_memory_readiness import (
    AtomicMemoryMigrationError,
    assert_atomic_memory_migration_ready,
    ensure_supported_atomic_memory_schema,
)
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.experience_index import ensure_artifact_head_searchable_text
from powercontext.builtin.persistence.lease_maintenance import lease_layout, scheduling_leases
from powercontext.builtin.persistence.migrations.atomic_memory_archive import (
    ARCHIVE_TABLE_NAME,
    LEGACY_CITATION_COLUMN,
    LegacyCollection,
    archive_collection,
    ensure_archive_table,
    load_collections,
)
from powercontext.builtin.persistence.migrations.atomic_memory_archive import (
    BINDING_COLUMNS as _BINDING_COLUMNS,
)
from powercontext.builtin.persistence.migrations.atomic_memory_archive import (
    HEAD_COLUMNS as _LEGACY_HEAD_COLUMNS,
)
from powercontext.builtin.persistence.migrations.atomic_memory_archive import (
    IDEMPOTENCY_COLUMNS as _IDEMPOTENCY_COLUMNS,
)
from powercontext.builtin.persistence.migrations.atomic_memory_archive import (
    OWNER_COLUMNS as _OWNER_COLUMNS,
)
from powercontext.builtin.persistence.migrations.atomic_memory_archive import (
    TAG_COLUMNS as _TAG_COLUMNS,
)
from powercontext.builtin.persistence.migrations.atomic_memory_archive import rows as _rows
from powercontext.builtin.persistence.migrations.atomic_memory_archive import table_names as _tables
from powercontext.builtin.persistence.migrations.atomic_memory_references import (
    CandidateDecision,
    convert_references,
    drop_legacy_citation_columns,
    drop_legacy_foreign_keys,
    remove_legacy_collections,
    residual_issues,
)
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_LEASES_TABLE

MIGRATION_ID = "powercontext.memory.v1-to-atomic-memory.v1"
DEFAULT_SNAPSHOT_BUDGET_BYTES = 256 * 1024 * 1024
OWNER_DECISIONS_FORMAT = "powercontext.atomic-memory-owner-decisions.v1"
_FAMILY = "atomic-memory"
_PROJECTION_FORMAT = "powercontext.atomic-memory.current.v1"
_ENTRY_HASH_DOMAIN = b"powercontext:entry-content:v1\0"


class AtomicMemoryMigrationReport(BaseModel):
    migration: str = MIGRATION_ID
    action: Literal["plan", "apply", "verify"]
    ready: bool = False
    counts: dict[str, int] = Field(default_factory=dict)
    errors: tuple[str, ...] = ()
    processing_snapshot_hash: str | None = None


class AtomicMemorySnapshotBudgetError(AtomicMemoryMigrationError):
    """The frozen processing snapshot exceeds its admitted working set."""

    def __init__(self, table: str, required: int, budget: int) -> None:
        super().__init__((
            f"processing snapshot budget exceeded for {table}: estimated {required} bytes, budget {budget} bytes; "
            "size --snapshot-budget-mib for this offline working set before retrying",
        ))


@dataclass(frozen=True)
class OwnerDecision:
    """An operator-attested Owner for one ownerless legacy entry."""

    scope_id: str
    memory_id: str
    entry_id: str
    owner: PrincipalRef
    idempotency_key: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.scope_id, self.memory_id, self.entry_id)


def load_owner_decisions(payload: Mapping[str, Any]) -> dict[tuple[str, str, str], OwnerDecision]:
    """Validate exact owner recovery attestations without inferring identity."""

    if payload.get("format") != OWNER_DECISIONS_FORMAT or not isinstance(payload.get("decisions"), list):
        raise ValueError(f"owner decision file must use format {OWNER_DECISIONS_FORMAT}")  # noqa: TRY003
    result: dict[tuple[str, str, str], OwnerDecision] = {}
    for item in payload["decisions"]:
        fields = {"scope_id", "memory_id", "entry_id", "action", "owner", "idempotency_key"}
        if not isinstance(item, dict) or set(item) != fields or item.get("action") != "establish":
            raise ValueError("owner decisions support only the establish action")  # noqa: TRY003
        owner = item.get("owner")
        if not isinstance(owner, dict) or not {"type", "id"} <= set(owner) <= {"type", "id", "description"}:
            raise ValueError("owner must contain type, id and optional description")  # noqa: TRY003
        for name, maximum in (("scope_id", 256), ("memory_id", 128), ("entry_id", 128), ("idempotency_key", 255)):
            if not isinstance(item[name], str) or not item[name].strip() or len(item[name]) > maximum:
                raise ValueError(f"owner decision has invalid {name}")  # noqa: TRY003
        decision = OwnerDecision(
            scope_id=item["scope_id"],
            memory_id=item["memory_id"],
            entry_id=item["entry_id"],
            owner=PrincipalRef(type=owner["type"], id=owner["id"], description=owner.get("description")),
            idempotency_key=item["idempotency_key"],
        )
        if decision.key in result:
            raise ValueError(f"invalid or duplicate owner decision for {decision.key}")  # noqa: TRY003
        result[decision.key] = decision
    return result


class _FrozenValue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _SourceRef(_FrozenValue):
    source_type: str
    source_id: str


class _ArtifactRef(_FrozenValue):
    family: str
    artifact_id: str
    revision: StrictInt = Field(ge=1)


class _Pointer(_FrozenValue):
    entry_id: str
    entry_version_id: str
    entry_content_hash: str
    state: Literal["active", "inactive"]


class _Manifest(_FrozenValue):
    entries: tuple[_Pointer, ...] = ()
    format: Literal["flat-v1"] = "flat-v1"


class _Change(_FrozenValue):
    op: Literal["add", "revise", "deactivate", "reactivate", "compact"]
    entry_id: str
    from_entry_version_id: str | None
    to_entry_version_id: str | None
    reason: str | None = None


class _MemoryContent(_FrozenValue):
    schema_: Literal["powercontext.memory.v1"] = Field(alias="schema")
    manifest: _Manifest
    changes: tuple[_Change, ...] = ()


class _AtomicContent(_FrozenValue):
    schema_: Literal["powercontext.atomic-memory.v1"] = Field(default="powercontext.atomic-memory.v1", alias="schema")
    kind: str
    text: str
    creation: None = None


class _AtomicArtifact(Artifact[_AtomicContent]):
    family: ClassVar[str] = _FAMILY


@dataclass(frozen=True)
class _Entry:
    scope_id: str
    memory_id: str
    entry_id: str
    versions: tuple[dict[str, Any], ...]
    state: Literal["active", "forgotten", "retired"]
    state_version: int
    collection_revision: int
    collection_content_hash: str
    owners: tuple[dict[str, Any], ...] = ()
    tags: tuple[dict[str, Any], ...] = ()
    bindings: tuple[dict[str, Any], ...] = ()

    @property
    def artifact_id(self) -> str:
        return legacy_entry_artifact_id(self.scope_id, self.memory_id, self.entry_id)

    @property
    def tail(self) -> dict[str, Any]:
        return self.versions[-1]


@dataclass(frozen=True)
class _Inventory:
    entries: tuple[_Entry, ...]
    counts: dict[str, int]
    errors: tuple[str, ...]
    processing_snapshot_hash: str
    collections: Mapping[tuple[str, str], LegacyCollection] = field(default_factory=dict)


_HEAD_COLUMNS = (*_LEGACY_HEAD_COLUMNS, "merged_into_id")

_LINEAGE_ARTIFACT_COLUMNS = (
    "scope_id",
    "family",
    "artifact_id",
    "revision",
    "ordinal",
    "upstream_family",
    "upstream_artifact_id",
    "upstream_revision",
    "is_merge_input",
)
_VERSION_COLUMNS = (
    "scope_id",
    "family",
    "memory_artifact_id",
    "entry_id",
    "entry_version_id",
    "version",
    "previous_version_id",
    "kind",
    "text",
    "source_refs",
    "artifact_refs",
    "entry_content_hash",
    "created_in_revision",
)
_PROCESSING_TABLES = (
    "pc_sources",
    "pc_source_journal_heads",
    "pc_source_cursors",
    "pc_memory_source_windows",
    "pc_artifact_processing_pending",
    "pc_artifact_processing_auto_wave_targets",
    "pc_artifact_processing_binding_states",
    "pc_artifact_processing_intents",
    "pc_artifact_processing_sequences",
    "pc_topic_memory_processing_targets",
    "pc_candidate_heads",
    "pc_candidate_versions",
    "pc_artifact_candidate_heads",
    "pc_artifact_candidate_versions",
)
_PROCESSING_COLUMNS = {
    "pc_sources": {"scope_id", "source_type", "source_id", "payload", "journal_position"},
    "pc_source_journal_heads": {"scope_id", "position"},
    "pc_source_cursors": {"scope_id", "binding_name", "cursor", "generation"},
    "pc_memory_source_windows": {"scope_id", "source_through", "window_limit"},
    "pc_artifact_processing_pending": {
        "binding_name",
        "scope_id",
        "source_through",
        "flush_generation",
        "handled_flush_generation",
    },
    "pc_artifact_processing_auto_wave_targets": {
        "wave_id",
        "binding_name",
        "scope_id",
        "source_through",
        "completed",
    },
    "pc_artifact_processing_binding_states": {
        "binding_name",
        "last_auto_wave_completed_at",
        "last_schedule_checkpoint_at",
        "scan_generation",
        "scan_in_progress",
        "scan_upper_pending_sequence",
    },
    "pc_artifact_processing_intents": {
        "binding_name",
        "scope_id",
        "pending_sequence",
        "dirty_generation",
        "clean_generation",
        "requested_generation",
        "handled_generation",
        "last_auto_scan_generation",
    },
    "pc_artifact_processing_sequences": {"singleton", "sequence"},
    "pc_topic_memory_processing_targets": {
        "binding_name",
        "scope_id",
        "target_request_generation",
        "source_through",
        "captured_flush_generation",
        "observed_dirty_generation",
    },
    "pc_candidate_heads": {
        "scope_id",
        "candidate_id",
        "family",
        "version",
        "status",
        "result_family",
        "result_artifact_id",
        "result_revision",
        "decision_reason",
    },
    "pc_candidate_versions": {
        "scope_id",
        "candidate_id",
        "version",
        "family",
        "proposal",
        "source_refs",
        "artifact_refs",
        "memory_citations",
        "target_family",
        "target_artifact_id",
        "target_revision",
        "reason",
    },
}

_PROCESSING_COLUMNS["pc_artifact_candidate_heads"] = set(_PROCESSING_COLUMNS["pc_candidate_heads"])
_PROCESSING_COLUMNS["pc_artifact_candidate_versions"] = set(_PROCESSING_COLUMNS["pc_candidate_versions"])
_PROCESSING_COLUMNS["pc_candidate_heads"].update({"candidate_kind", "result_payload"})


async def _merge_schema_errors(connection: AsyncConnection, tables: set[str]) -> tuple[str, ...]:
    missing = []
    for table, column in (
        ("pc_artifact_heads", "merged_into_id"),
        ("pc_artifact_lineage_artifacts", "is_merge_input"),
    ):
        if table in tables:
            columns = await connection.run_sync(lambda value, table_name=table: inspect(value).get_columns(table_name))
            if column not in {item["name"] for item in columns}:
                missing.append(f"{table}.{column}")
    return () if not missing else ("Artifact merge columns require explicit upgrade: " + ", ".join(missing),)


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _decode(value: Any) -> Any:
    if isinstance(value, bytes | bytearray | memoryview):
        return json.loads(bytes(value))
    if isinstance(value, str):
        return json.loads(value)
    raise ValueError("expected a stored JSON payload")  # noqa: TRY003


def _digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _resource_key(scope_id: str, family: str, artifact_id: str, entry_id: str | None = None) -> str:
    return _json_bytes({
        "type": "artifact",
        "scope_id": scope_id,
        "identity": {"family": family, "artifact_id": artifact_id},
        "selector": None if entry_id is None else {"type": "memory_entry", "entry_id": entry_id},
    }).decode("utf-8")


def _grant_creation_hash(binding: Mapping[str, Any], resource_key: str) -> str:
    # Frozen binding.create digest. Revocation changes no creation fields;
    # replacement creates a separate binding and a binding.replace receipt.
    expires_at = binding["expires_at"]
    if expires_at is not None:
        expiry = datetime.fromisoformat(str(expires_at))
        _require(expiry.tzinfo is not None, "grant creation receipt has an invalid expiry")
        expires_at = expiry.astimezone(UTC).isoformat(timespec="microseconds")
    return _digest(
        "\0".join((
            binding["subject_type"],
            binding["subject_id"],
            resource_key,
            binding["role"],
            binding["reason"] or "",
            expires_at or "",
        ))
    )


async def _grant_creation_receipt(
    connection: AsyncConnection, binding: Mapping[str, Any], legacy_key: str, new_key: str
) -> tuple[dict[str, Any], str] | None:
    receipts = await _rows(
        connection,
        "pc_access_idempotency",
        _IDEMPOTENCY_COLUMNS,
        "WHERE actor_id = :actor AND idempotency_key_hash = :key",
        actor=binding["granted_by_id"],
        key=_digest(binding["idempotency_key"]),
    )
    prefix = f"{binding['binding_id']}: grant creation receipt"
    _require(len(receipts) == 1, f"{prefix} is missing or ambiguous")
    receipt = receipts[0]
    if receipt["operation"] == "binding.replace":
        _require(
            receipt["secondary_binding_id"] == binding["binding_id"] and bool(receipt["result_binding_id"]),
            f"{prefix} replacement association differs",
        )
        return None
    _require(
        receipt["operation"] == "binding.create"
        and receipt["result_binding_id"] == binding["binding_id"]
        and receipt["secondary_binding_id"] is None,
        f"{prefix} association differs",
    )
    new_hash = _grant_creation_hash(binding, new_key)
    _require(
        receipt["payload_hash"] in {new_hash, _grant_creation_hash(binding, legacy_key)},
        f"{prefix} payload hash differs",
    )
    return receipt, new_hash


async def _mapped_grants(connection: AsyncConnection, entry: _Entry) -> list[dict[str, Any]]:
    return await _rows(
        connection,
        "pc_access_relationships",
        _BINDING_COLUMNS,
        "WHERE resource_type = 'artifact' AND scope_id = :scope AND family = 'atomic-memory' AND artifact_id = :id",
        scope=entry.scope_id,
        id=entry.artifact_id,
    )


async def _migrate_grant_receipts(connection: AsyncConnection, entry: _Entry) -> int:
    legacy_key = _resource_key(entry.scope_id, "memory", entry.memory_id, entry.entry_id)
    new_key = _resource_key(entry.scope_id, _FAMILY, entry.artifact_id)
    migrated = 0
    for binding in await _mapped_grants(connection, entry):
        try:
            creation = await _grant_creation_receipt(connection, binding, legacy_key, new_key)
        except ValueError as error:
            raise AtomicMemoryMigrationError((str(error),)) from error
        if creation is None or creation[0]["payload_hash"] == creation[1]:
            continue
        receipt, new_hash = creation
        result = await connection.execute(
            text(
                "UPDATE pc_access_idempotency SET payload_hash = :new_hash "
                "WHERE actor_id = :actor_id AND idempotency_key_hash = :idempotency_key_hash "
                "AND operation = 'binding.create' AND payload_hash = :payload_hash "
                "AND result_binding_id = :result_binding_id AND secondary_binding_id IS NULL"
            ),
            {**receipt, "new_hash": new_hash},
        )
        if result.rowcount != 1:
            raise AtomicMemoryMigrationError((
                f"{binding['binding_id']}: grant creation receipt changed during maintenance",
            ))
        migrated += 1
    return migrated


def _content(row: Mapping[str, Any]) -> _AtomicContent:
    return _AtomicContent(kind=str(row["kind"]), text=str(row["text"]))


def _normalize(value: Any) -> Any:
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    if isinstance(value, dict):
        return {unicodedata.normalize("NFC", key): _normalize(item) for key, item in value.items()}
    return value


def _entry_hash(row: Mapping[str, Any]) -> str:
    def refs(column: str) -> list[Any]:
        values = _normalize(_decode(row[column]))
        encoded = {rfc8785.dumps(item): item for item in values}
        return [encoded[key] for key in sorted(encoded)]

    payload = {
        "kind": unicodedata.normalize("NFC", str(row["kind"])).strip(),
        "text": unicodedata.normalize("NFC", str(row["text"])).strip(),
        "source_refs": refs("source_refs"),
        "artifact_refs": refs("artifact_refs"),
    }
    return sha256(_ENTRY_HASH_DOMAIN + rfc8785.dumps(payload)).hexdigest()


async def preflight_processing_snapshot(
    connection: AsyncConnection,
    *,
    snapshot_budget_bytes: int = DEFAULT_SNAPSHOT_BUDGET_BYTES,
    tables: set[str] | None = None,
) -> None:
    """Admit each processing table using scalar byte counts, without fetching its payloads."""

    if isinstance(snapshot_budget_bytes, bool) or snapshot_budget_bytes <= 0:
        raise ValueError("snapshot budget must be a positive number of bytes")  # noqa: TRY003
    if tables is None:
        tables = await _tables(connection)
    quote = connection.dialect.identifier_preparer.quote
    for name in _PROCESSING_TABLES:
        if name not in tables:
            continue
        columns = await connection.run_sync(lambda value, table_name=name: inspect(value).get_columns(table_name))
        lengths = [
            f"COALESCE(LENGTH(CAST({quote(column['name'])} AS BLOB)), 0)"
            if connection.dialect.name == "sqlite"
            else f"COALESCE(OCTET_LENGTH({quote(column['name'])}), 0)"
            for column in columns
        ]
        size = " + ".join(lengths)
        count, total, largest = (
            await connection.execute(
                text(
                    f"SELECT COUNT(*), COALESCE(SUM({size}), 0), COALESCE(MAX({size}), 0) FROM {quote(name)}"  # noqa: S608 - inspected columns and frozen table names
                )
            )
        ).one()
        # JSON escaping can expand scalar bytes sixfold. Reserve for row/list
        # objects and for one row's Unicode/hex/JSON intermediates before fetching.
        overhead = 512 * (len(columns) + 1) + sum(len(_json_bytes(column["name"])) for column in columns)
        required = 4096 + 6 * int(total) + overhead * int(count) + 32 * int(largest)
        if required > snapshot_budget_bytes:
            raise AtomicMemorySnapshotBudgetError(name, required, snapshot_budget_bytes)


async def _processing_snapshot(
    connection: AsyncConnection,
    tables: set[str],
    errors: list[str],
    *,
    snapshot_budget_bytes: int = DEFAULT_SNAPSHOT_BUDGET_BYTES,
) -> str:
    await preflight_processing_snapshot(connection, tables=tables, snapshot_budget_bytes=snapshot_budget_bytes)
    digest = sha256()
    for name in _PROCESSING_TABLES:
        if name in tables:
            await _hash_processing_table(connection, name, errors, digest.update, snapshot_budget_bytes)
    return digest.hexdigest()


async def _hash_processing_table(
    connection: AsyncConnection,
    name: str,
    errors: list[str],
    update_digest: Callable[[bytes], None],
    snapshot_budget_bytes: int,
) -> None:
    # One table owns its complete sorting buffer; no previous table's last row
    # or encoding intermediates survive into the next table.
    encoded: list[bytes] = []
    retained = 4096
    statement = text(f"SELECT * FROM {name}")  # noqa: S608 - frozen processing table names
    async with connection.stream(statement, execution_options={"yield_per": 1}) as records:
        async for row in records.mappings():
            values = dict(row)
            # Completion drops the emptied legacy citation column from Candidate revisions.
            optional = {LEGACY_CITATION_COLUMN} | (
                {"consecutive_dream_attempts"} if name == "pc_artifact_processing_intents" else set()
            )
            # Retained extension fields participate in the complete snapshot
            # hash below; they do not invalidate the required task contract.
            if not (_PROCESSING_COLUMNS[name] - optional) <= set(values):
                errors.append(f"{name}: unsupported persisted task columns; complete processing schema migration first")
            if name == "pc_source_cursors":
                try:
                    cursor = _decode(values["cursor"])
                    if set(cursor) != {"sequence"} or type(cursor["sequence"]) is not int or cursor["sequence"] < 0:
                        errors.append(
                            f"{name}: unsupported cursor format at {values['scope_id']}/{values['binding_name']}"
                        )
                except (TypeError, ValueError, KeyError):
                    errors.append(f"{name}: undecodable cursor")
            if (
                name in {"pc_candidate_heads", "pc_artifact_candidate_heads"}
                and values.get("family") == "memory"
                and values.get("status") == "pending"
            ):
                errors.append(f"pending legacy Memory candidate {values['candidate_id']} requires explicit resolution")
            projected = {
                key: {"bytes": bytes(value).hex()}
                if isinstance(value, bytes | bytearray | memoryview)
                else value.isoformat()
                if isinstance(value, datetime)
                else value
                for key, value in values.items()
            }
            value = _json_bytes(projected)
            retained += len(value) + 64
            required = retained + 4 * len(value)
            if required > snapshot_budget_bytes:
                raise AtomicMemorySnapshotBudgetError(name, required, snapshot_budget_bytes)
            encoded.append(value)
    update_digest(name.encode())
    encoded.sort()
    for value in encoded:
        update_digest(value)


async def _inventory(  # noqa: C901 - One frozen historical inventory.
    connection: AsyncConnection, *, snapshot_budget_bytes: int = DEFAULT_SNAPSHOT_BUDGET_BYTES
) -> _Inventory:
    tables = await _tables(connection)
    errors: list[str] = []
    counts = {
        "containers": 0,
        "collection_revisions": 0,
        "entries": 0,
        "entry_versions": 0,
        "active": 0,
        "forgotten": 0,
        "retired": 0,
    }
    if "pc_artifacts" not in tables:
        return _Inventory((), counts, (), sha256(b"").hexdigest())
    legacy_present = (
        bool(await connection.scalar(text("SELECT COUNT(*) FROM pc_artifacts WHERE family = 'memory'")))
        or ARCHIVE_TABLE_NAME in tables
    )
    required = {
        "pc_artifact_heads",
        "pc_memory_entry_versions",
        "pc_artifact_lineage_artifacts",
        "pc_artifact_lineage_sources",
        "pc_artifact_tags",
        "pc_sources",
        "pc_access_owners",
        "pc_access_relationships",
        "pc_access_idempotency",
    }
    if legacy_present and not required <= tables:
        return _Inventory(
            (),
            counts,
            ("legacy migration tables are absent: " + ", ".join(sorted(required - tables)),),
            sha256(b"").hexdigest(),
        )
    processing_hash = await _processing_snapshot(
        connection, tables, errors, snapshot_budget_bytes=snapshot_budget_bytes
    )
    try:
        collections = await load_collections(connection, tables) if legacy_present else {}
    except ValueError as error:
        return _Inventory((), counts, (str(error),), sha256(b"").hexdigest())
    snapshots = [row for collection in collections.values() for row in collection.revisions]
    versions = (
        []
        if "pc_memory_entry_versions" not in tables
        else await _rows(connection, "pc_memory_entry_versions", _VERSION_COLUMNS)
    )
    for row in await _rows(
        connection,
        "pc_artifacts",
        ("scope_id", "revision", "content"),
        "WHERE family = 'prompt' AND artifact_id = 'memory.extract'",
    ):
        current = await connection.scalar(
            text(
                "SELECT revision FROM pc_artifact_heads WHERE scope_id = :scope_id AND family = 'prompt' "
                "AND artifact_id = 'memory.extract'"
            ),
            {"scope_id": row["scope_id"]},
        )
        if current == row["revision"]:
            try:
                if _decode(row["content"]).get("mode") == "custom":
                    errors.append(
                        f"{row['scope_id']}: custom memory.extract requires explicit Atomic Prompt conversion"
                    )
            except (ValueError, AttributeError):
                errors.append(f"{row['scope_id']}: legacy extraction Prompt is undecodable")
    grouped_versions: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in versions:
        grouped_versions[(row["scope_id"], row["memory_artifact_id"])].append(row)
    empty = LegacyCollection("", "", (), None, (), (), (), archived=False)
    entries: list[_Entry] = []
    for key in sorted(set(collections) | set(grouped_versions)):
        prefix = f"{key[0]}/{key[1]}"
        collection = collections.get(key, empty)
        old_revisions = sorted(collection.revisions, key=lambda item: item["revision"])
        rows = grouped_versions[key]
        counts["containers"] += 1
        counts["collection_revisions"] += len(old_revisions)
        counts["entry_versions"] += len(rows)
        try:
            migrated = [
                replace(
                    entry,
                    owners=collection.owners_for(entry.entry_id),
                    tags=collection.tags_for(entry.entry_id),
                    bindings=collection.bindings_for(entry.entry_id),
                )
                for entry in _validate_container(key, old_revisions, rows, collection.head)
            ]
            await _validate_legacy_bindings(
                connection, key, collection.bindings, {entry.entry_id for entry in migrated}
            )
            for entry in migrated:
                await _validate_evidence(connection, collections, entry)
                _validate_owner(entry)
                await _validate_mapped_owner(connection, entry)
                counts[entry.state] += 1
            entries.extend(migrated)
        except (ValueError, ValidationError) as error:
            errors.append(f"{prefix}: {error}")
    counts["entries"] = len(entries)
    counts["legacy_collection_payload_bytes"] = sum(len(bytes(row["content"])) for row in snapshots)
    counts["atomic_content_payload_bytes"] = sum(
        len(_content(row).model_dump_json(by_alias=True).encode("utf-8")) for entry in entries for row in entry.versions
    )
    return _Inventory(tuple(entries), counts, tuple(errors), processing_hash, collections)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _validate_container(  # noqa: C901
    key: tuple[str, str],
    snapshots: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    head: dict[str, Any] | None,
) -> tuple[_Entry, ...]:
    _require(bool(snapshots), "entry history has no owning collection history")
    _require(
        [item["revision"] for item in snapshots] == list(range(1, len(snapshots) + 1)),
        "collection revisions are not continuous from 1",
    )
    _require(
        head is not None and head["revision"] == snapshots[-1]["revision"],
        "collection head does not point to its history tail",
    )
    by_entry: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_version: dict[str, dict[str, Any]] = {}
    for row in rows:
        _require(row["family"] == "memory", "entry history uses an unsupported Family")
        _require(row["entry_version_id"] not in by_version, "duplicate entry-version identity")
        by_version[row["entry_version_id"]] = row
        by_entry[row["entry_id"]].append(row)
    for entry_id, chain in by_entry.items():
        chain.sort(key=lambda item: item["version"])
        _require(
            [item["version"] for item in chain] == list(range(1, len(chain) + 1)),
            f"{entry_id}: versions are not continuous from 1",
        )
        previous = None
        for row in chain:
            _require(row["previous_version_id"] == previous, f"{entry_id}: broken or branched previous-version chain")
            _require(row["entry_content_hash"] == _entry_hash(row), f"{entry_id}: content hash disagrees")
            _require(1 <= row["created_in_revision"] <= len(snapshots), f"{entry_id}: creation revision is absent")
            _require(bool(row["kind"].strip()) and len(row["kind"]) <= 128, f"{entry_id}: invalid kind")
            _require(
                bool(row["text"].strip()) and len(row["text"].encode("utf-8")) <= 8192, f"{entry_id}: invalid text"
            )
            previous = row["entry_version_id"]
    previous_manifest: dict[str, _Pointer] = {}
    last_seen: dict[str, _Pointer] = {}
    state_versions: dict[str, int] = defaultdict(int)
    compacted: set[str] = set()
    observed_versions: set[str] = set()
    for snapshot in snapshots:
        content = _MemoryContent.model_validate_json(bytes(snapshot["content"]), strict=True)
        manifest = {pointer.entry_id: pointer for pointer in content.manifest.entries}
        _require(len(manifest) == len(content.manifest.entries), "manifest repeats a logical entry")
        changes = {change.entry_id: change for change in content.changes}
        _require(len(changes) == len(content.changes), "changes repeat a logical entry")
        for entry_id in set(previous_manifest) | set(manifest) | set(changes):
            before, after, change = previous_manifest.get(entry_id), manifest.get(entry_id), changes.get(entry_id)
            if after is not None:
                row = by_version.get(after.entry_version_id)
                _require(
                    row is not None and row["entry_id"] == entry_id,
                    f"{entry_id}: manifest pointer has another identity or is missing",
                )
                if row is None:
                    raise ValueError("manifest version is missing")  # noqa: TRY003
                _require(row["entry_content_hash"] == after.entry_content_hash, f"{entry_id}: manifest hash differs")
                _require(
                    row["created_in_revision"] <= snapshot["revision"],
                    f"{entry_id}: manifest references a future version",
                )
                _require(entry_id not in compacted, f"{entry_id}: compacted identity reappears")
                if row["created_in_revision"] == snapshot["revision"]:
                    observed_versions.add(after.entry_version_id)
                last_seen[entry_id] = after
            if before == after:
                _require(change is None, f"{entry_id}: change without a manifest transition")
                continue
            _require(change is not None, f"{entry_id}: manifest transition lacks a change")
            if change is None:
                raise ValueError("manifest transition lacks a change")  # noqa: TRY003
            expected_from = None if before is None or change.op == "reactivate" else before.entry_version_id
            expected_to = None if after is None or change.op == "deactivate" else after.entry_version_id
            _require(
                change.from_entry_version_id == expected_from and change.to_entry_version_id == expected_to,
                f"{entry_id}: change pointers disagree",
            )
            if before is None:
                _require(
                    change.op == "add" and after is not None and after.state == "active", f"{entry_id}: invalid add"
                )
            elif after is None:
                _require(
                    change.op == "compact" and before.state == "inactive", f"{entry_id}: unexplained disappearance"
                )
                compacted.add(entry_id)
                state_versions[entry_id] += 1
            elif before.entry_version_id != after.entry_version_id:
                _require(change.op == "revise" and before.state == after.state, f"{entry_id}: invalid revise")
                _require(
                    by_version[after.entry_version_id]["previous_version_id"] == before.entry_version_id,
                    f"{entry_id}: manifest skips an entry version",
                )
            else:
                expected = "deactivate" if after.state == "inactive" else "reactivate"
                _require(change.op == expected, f"{entry_id}: invalid lifecycle change")
                state_versions[entry_id] += 1
        previous_manifest = manifest
    _require(observed_versions == set(by_version), "entry versions are not present at their creation revisions")
    result: list[_Entry] = []
    for entry_id, chain in sorted(by_entry.items()):
        pointer = last_seen.get(entry_id)
        _require(
            pointer is not None and pointer.entry_version_id == chain[-1]["entry_version_id"],
            f"{entry_id}: current or last compacted pointer is behind the entry tail",
        )
        state = (
            "retired"
            if entry_id in compacted
            else "active"
            if previous_manifest[entry_id].state == "active"
            else "forgotten"
        )
        result.append(
            _Entry(
                key[0],
                key[1],
                entry_id,
                tuple(chain),
                state,
                state_versions[entry_id],
                snapshots[-1]["revision"],
                sha256(bytes(snapshots[-1]["content"])).hexdigest(),
            )
        )
    return tuple(result)


async def _validate_evidence(
    connection: AsyncConnection, collections: Mapping[tuple[str, str], LegacyCollection], entry: _Entry
) -> None:
    for row in entry.versions:
        for value in _decode(row["source_refs"]):
            ref = _SourceRef.model_validate_json(_json_bytes(value), strict=True)
            present = await connection.scalar(
                text("SELECT 1 FROM pc_sources WHERE scope_id = :scope AND source_type = :type AND source_id = :id"),
                {"scope": entry.scope_id, "type": ref.source_type, "id": ref.source_id},
            )
            _require(present == 1, f"{entry.entry_id}: exact Source evidence is missing")
        for value in _decode(row["artifact_refs"]):
            ref = _ArtifactRef.model_validate_json(_json_bytes(value), strict=True)
            if ref.family == "memory":
                # A cited collection may already have left public tables for the archive.
                collection = collections.get((entry.scope_id, ref.artifact_id))
                present = int(
                    collection is not None and any(item["revision"] == ref.revision for item in collection.revisions)
                )
            else:
                present = await connection.scalar(
                    text(
                        "SELECT 1 FROM pc_artifacts WHERE scope_id = :scope AND family = :family AND artifact_id = :id AND revision = :revision"
                    ),
                    {"scope": entry.scope_id, "family": ref.family, "id": ref.artifact_id, "revision": ref.revision},
                )
            _require(present == 1, f"{entry.entry_id}: exact Artifact evidence is missing")


def _validate_owner(entry: _Entry) -> None:
    # Without enforced access a legacy entry may have no Owner; it then maps to none.
    _require(len(entry.owners) <= 1, f"{entry.entry_id}: per-entry Owner is ambiguous")
    for owner in entry.owners:
        _require(
            owner["object_key_hash"]
            == _digest(_resource_key(entry.scope_id, "memory", entry.memory_id, entry.entry_id)),
            f"{entry.entry_id}: legacy Owner identity hash differs",
        )
        _require(
            bool(owner["owner_id"]) and owner["owner_type"] in {"user", "service"},
            f"{entry.entry_id}: invalid formal Owner",
        )


async def _validate_mapped_owner(connection: AsyncConnection, entry: _Entry) -> None:
    new_owners = await _rows(
        connection,
        "pc_access_owners",
        _OWNER_COLUMNS,
        "WHERE owner_kind = 'artifact' AND object_key_hash = :key",
        key=_digest(_resource_key(entry.scope_id, _FAMILY, entry.artifact_id)),
    )
    if not entry.owners:
        return
    owner = entry.owners[0]
    _require(
        not new_owners
        or (
            len(new_owners) == 1
            and new_owners[0]["owner_type"] == owner["owner_type"]
            and new_owners[0]["owner_id"] == owner["owner_id"]
        ),
        f"{entry.entry_id}: mapped Owner conflicts",
    )


async def _owner_decision_status(
    connection: AsyncConnection,
    inventory: _Inventory,
    decisions: Mapping[tuple[str, str, str], OwnerDecision],
    *,
    require_owners: bool,
) -> tuple[dict[str, int], tuple[str, ...]]:
    entries = {(entry.scope_id, entry.memory_id, entry.entry_id): entry for entry in inventory.entries}
    errors: list[str] = []
    pending = completed = 0
    if inventory.errors:
        return {
            "owner_decisions": len(decisions),
            "pending_owner_repairs": 0,
            "completed_owner_repairs": 0,
        }, ()
    for key, decision in decisions.items():
        entry = entries.get(key)
        if entry is None:
            errors.append(f"owner decision targets unknown legacy entry {'/'.join(key)}")
            continue
        if entry.owners:
            errors.append(f"{'/'.join(key)}: entry already has a formal Owner; remove the owner decision")
            continue
        mapped = await _rows(
            connection,
            "pc_access_owners",
            _OWNER_COLUMNS,
            "WHERE owner_kind = 'artifact' AND object_key_hash = :key",
            key=_digest(_resource_key(entry.scope_id, _FAMILY, entry.artifact_id)),
        )
        if not mapped:
            pending += 1
        elif len(mapped) == 1 and (mapped[0]["owner_type"], mapped[0]["owner_id"], mapped[0]["idempotency_key"]) == (
            decision.owner.type,
            decision.owner.id,
            decision.idempotency_key,
        ):
            completed += 1
        else:
            errors.append(f"{'/'.join(key)}: mapped Owner conflicts with the owner decision")
    for key, entry in entries.items():
        if require_owners and not entry.owners and key not in decisions:
            mapped = await _rows(
                connection,
                "pc_access_owners",
                _OWNER_COLUMNS,
                "WHERE owner_kind = 'artifact' AND object_key_hash = :key",
                key=_digest(_resource_key(entry.scope_id, _FAMILY, entry.artifact_id)),
            )
            if len(mapped) != 1 or not mapped[0]["owner_type"] or not mapped[0]["owner_id"]:
                errors.append(f"{'/'.join(key)}: enforced access requires an explicit owner decision")
    return {
        "owner_decisions": len(decisions),
        "pending_owner_repairs": pending,
        "completed_owner_repairs": completed,
    }, tuple(errors)


async def _establish_owner_decision(
    database: AsyncDatabase, connection: AsyncConnection, entry: _Entry, decision: OwnerDecision
) -> None:
    await RelationalAccessRepository(database, connection=connection).establish_artifact_owner(
        ArtifactOwnerRelation(
            resource=ResourceRef.artifact(entry.scope_id, family=_FAMILY, artifact_id=entry.artifact_id),
            owner=decision.owner,
            established_at=datetime.now(UTC),
            policy_revision="pending",
            idempotency_key=decision.idempotency_key,
        )
    )


async def _validate_legacy_bindings(
    connection: AsyncConnection, key: tuple[str, str], bindings: tuple[dict[str, Any], ...], entry_ids: set[str]
) -> None:
    for binding in bindings:
        _require(
            binding["selector_type"] == "memory_entry" and bool(binding["selector_entry_id"]),
            "legacy Memory grant has no supported per-entry scope",
        )
        _require(binding["selector_entry_id"] in entry_ids, "legacy Memory grant targets an unknown entry identity")
        _require(
            binding["role"] in {"artifact.viewer", "artifact.owner"}, "legacy Memory grant has an unsupported role"
        )
        _require(
            binding["state"] in {"active", "revoked"} and binding["version"] > 0,
            "legacy Memory grant has an unsupported state",
        )
        _require(
            binding["resource_key_hash"]
            == _digest(_resource_key(key[0], "memory", key[1], binding["selector_entry_id"])),
            "legacy grant resource identity hash differs",
        )
        await _grant_creation_receipt(
            connection,
            binding,
            _resource_key(key[0], "memory", key[1], binding["selector_entry_id"]),
            _resource_key(key[0], _FAMILY, legacy_entry_artifact_id(key[0], key[1], binding["selector_entry_id"])),
        )


async def _processing_lease_layout(connection: AsyncConnection):
    try:
        return await connection.run_sync(lease_layout)
    except MigrationError as error:
        raise AtomicMemoryMigrationError((str(error),)) from error


async def plan_atomic_memory_migration(
    connection: AsyncConnection,
    *,
    index: AtomicMemoryIndex | None = None,
    decisions: Mapping[tuple[str, str, int], CandidateDecision] | None = None,
    snapshot_budget_bytes: int = DEFAULT_SNAPSHOT_BUDGET_BYTES,
    owner_decisions: Mapping[tuple[str, str, str], OwnerDecision] | None = None,
    require_owners: bool = False,
) -> AtomicMemoryMigrationReport:
    """Scan every legacy container, entry version and legacy reference without changing data."""

    try:
        await ensure_supported_atomic_memory_schema(connection)
        await _processing_lease_layout(connection)
        inventory = await _inventory(connection, snapshot_budget_bytes=snapshot_budget_bytes)
    except AtomicMemoryMigrationError as error:
        return AtomicMemoryMigrationReport(action="plan", errors=error.errors)
    owner_counts, owner_errors = await _owner_decision_status(
        connection, inventory, owner_decisions or {}, require_owners=require_owners
    )
    tables = await _tables(connection)
    pending = 0
    for entry in inventory.entries:
        present = await connection.scalar(
            text(
                "SELECT 1 FROM pc_artifact_heads WHERE scope_id = :scope AND family = 'atomic-memory' "
                "AND artifact_id = :id"
            ),
            {"scope": entry.scope_id, "id": entry.artifact_id},
        )
        pending += present is None
    schema_errors = await _merge_schema_errors(connection, tables)
    reference_counts: dict[str, int] = {}
    reference_errors: tuple[str, ...] = ()
    if not inventory.errors:
        reference_counts, reference_errors = await convert_references(
            dict(inventory.collections), dict(decisions or {}), connection=connection
        )
    verification = (
        await verify_atomic_memory_migration(connection, index=index, snapshot_budget_bytes=snapshot_budget_bytes)
        if pending == 0
        else None
    )
    errors = (
        (inventory.errors + schema_errors if verification is None else verification.errors)
        + reference_errors
        + owner_errors
    )
    return AtomicMemoryMigrationReport(
        action="plan",
        ready=(
            verification is not None
            and verification.ready
            and not reference_errors
            and not owner_errors
            and owner_counts["pending_owner_repairs"] == 0
        ),
        counts={
            **inventory.counts,
            **({} if verification is None else verification.counts),
            **{f"reference_{name}": value for name, value in reference_counts.items()},
            **owner_counts,
            "pending_entries": pending,
        },
        errors=tuple(dict.fromkeys(errors)),
        processing_snapshot_hash=inventory.processing_snapshot_hash,
    )


async def _insert(connection: AsyncConnection, table: str, columns: tuple[str, ...], values: Mapping[str, Any]) -> None:
    await connection.execute(
        text(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(':' + name for name in columns)})"  # noqa: S608
        ),
        {name: values.get(name) for name in columns},
    )


def _unique(values) -> tuple[dict[str, Any], ...]:
    result: list[dict[str, Any]] = []
    for value in values:
        if value not in result:
            result.append(value)
    return tuple(result)


def _imported_sources(row: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    return _unique(
        {"source_type": value["source_type"], "source_id": value["source_id"]} for value in _decode(row["source_refs"])
    )


def _imported_refs(row: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    # A legacy entry may cite a whole Memory collection; that relationship has
    # no single Atomic target and is archived instead of becoming evidence.
    return _unique(
        {"family": value["family"], "artifact_id": value["artifact_id"], "revision": value["revision"]}
        for value in _decode(row["artifact_refs"])
        if value["family"] != "memory"
    )


def _anchored_refs(entry: _Entry, row: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    """Lineage written by the earlier import, which anchored each version to its collection write."""
    values = [
        {"family": "memory", "artifact_id": entry.memory_id, "revision": row["created_in_revision"]},
        *_decode(row["artifact_refs"]),
    ]
    if row["version"] > 1:
        values.append({"family": _FAMILY, "artifact_id": entry.artifact_id, "revision": row["version"] - 1})
    return _unique(values)


async def _insert_lineage(connection: AsyncConnection, entry: _Entry, row: Mapping[str, Any]) -> None:
    identity = {
        "scope_id": entry.scope_id,
        "family": _FAMILY,
        "artifact_id": entry.artifact_id,
        "revision": row["version"],
    }
    for ordinal, source in enumerate(_imported_sources(row)):
        await _insert(
            connection,
            "pc_artifact_lineage_sources",
            ("scope_id", "family", "artifact_id", "revision", "ordinal", "source_type", "source_id"),
            {**identity, "ordinal": ordinal, **source},
        )
    for ordinal, ref in enumerate(_imported_refs(row)):
        await _insert(
            connection,
            "pc_artifact_lineage_artifacts",
            _LINEAGE_ARTIFACT_COLUMNS,
            {
                **identity,
                "ordinal": ordinal,
                "upstream_family": ref["family"],
                "upstream_artifact_id": ref["artifact_id"],
                "upstream_revision": ref["revision"],
                "is_merge_input": False,
            },
        )


async def _imported_lineage(
    connection: AsyncConnection, entry: _Entry, revision: int
) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
    where = "WHERE scope_id = :scope AND family = 'atomic-memory' AND artifact_id = :id AND revision = :revision"
    sources = await _rows(
        connection,
        "pc_artifact_lineage_sources",
        ("ordinal", "source_type", "source_id"),
        f"{where} ORDER BY ordinal",
        scope=entry.scope_id,
        id=entry.artifact_id,
        revision=revision,
    )
    refs = await _rows(
        connection,
        "pc_artifact_lineage_artifacts",
        ("ordinal", "upstream_family", "upstream_artifact_id", "upstream_revision", "is_merge_input"),
        f"{where} ORDER BY ordinal",
        scope=entry.scope_id,
        id=entry.artifact_id,
        revision=revision,
    )
    if any(item["is_merge_input"] for item in refs):
        raise AtomicMemoryMigrationError((f"{entry.entry_id}@{revision}: imported exact evidence differs",))
    if [item["ordinal"] for item in sources] != list(range(len(sources))) or [item["ordinal"] for item in refs] != list(
        range(len(refs))
    ):
        raise AtomicMemoryMigrationError((f"{entry.entry_id}@{revision}: imported lineage ordinals are not dense",))
    return (
        tuple({"source_type": item["source_type"], "source_id": item["source_id"]} for item in sources),
        tuple(
            {
                "family": item["upstream_family"],
                "artifact_id": item["upstream_artifact_id"],
                "revision": item["upstream_revision"],
            }
            for item in refs
        ),
    )


async def _history_issues(connection: AsyncConnection, entry: _Entry, *, repair: bool = False) -> list[str]:
    """Check imported versions; with ``repair``, rewrite the earlier anchored lineage to direct evidence."""
    errors: list[str] = []
    for row in entry.versions:
        imported = await _rows(
            connection,
            "pc_artifacts",
            ("content",),
            "WHERE scope_id = :scope AND family = 'atomic-memory' AND artifact_id = :id AND revision = :revision",
            scope=entry.scope_id,
            id=entry.artifact_id,
            revision=row["version"],
        )
        expected = _content(row).model_dump(mode="json", by_alias=True)
        if len(imported) != 1 or _decode(imported[0]["content"]) != expected:
            errors.append(f"{entry.entry_id}@{row['version']}: imported body differs or is missing")
            continue
        sources, refs = await _imported_lineage(connection, entry, row["version"])
        if sources == _imported_sources(row) and refs == _imported_refs(row):
            continue
        if sources or refs != _anchored_refs(entry, row):
            errors.append(f"{entry.entry_id}@{row['version']}: imported exact evidence differs")
        elif repair:
            await connection.execute(
                text(
                    "DELETE FROM pc_artifact_lineage_artifacts WHERE scope_id = :scope AND family = 'atomic-memory' "
                    "AND artifact_id = :id AND revision = :revision"
                ),
                {"scope": entry.scope_id, "id": entry.artifact_id, "revision": row["version"]},
            )
            await _insert_lineage(connection, entry, row)
        else:
            errors.append(f"{entry.entry_id}@{row['version']}: imported lineage still uses the collection anchor")
    return errors


async def _head(connection: AsyncConnection, entry: _Entry) -> dict[str, Any] | None:
    heads = await _rows(
        connection,
        "pc_artifact_heads",
        _HEAD_COLUMNS,
        "WHERE scope_id = :scope AND family = 'atomic-memory' AND artifact_id = :id",
        scope=entry.scope_id,
        id=entry.artifact_id,
    )
    return None if not heads else heads[0]


def _head_state(head: Mapping[str, Any]) -> str:
    lifecycle = head["lifecycle_state"]
    target = head["merged_into_id"]
    _require(lifecycle in {"active", "deprecated", "retired"}, "invalid Atomic Memory lifecycle")
    _require(
        target is None or (lifecycle == "deprecated" and target != head["artifact_id"]),
        "invalid merge destination",
    )
    _require(head["replacement_artifact_id"] is None, "Atomic Memory has an unsupported governance replacement")
    return "merged" if target is not None else "forgotten" if lifecycle == "deprecated" else lifecycle


async def _import_entry(connection: AsyncConnection, entry: _Entry) -> bool:
    head = await _head(connection, entry)
    if head is not None:
        errors = await _history_issues(connection, entry, repair=True)
        if errors or head["revision"] < entry.tail["version"]:
            raise AtomicMemoryMigrationError(tuple(errors) or (f"{entry.entry_id}: existing target is incomplete",))
        # A completed import may since have been revised, merged or retagged.
        # Its head and mutable metadata never return to the legacy snapshot.
        return False
    existing = await connection.scalar(
        text(
            "SELECT COUNT(*) FROM pc_artifacts WHERE scope_id = :scope AND family = 'atomic-memory' AND artifact_id = :id"
        ),
        {"scope": entry.scope_id, "id": entry.artifact_id},
    )
    if existing:
        raise AtomicMemoryMigrationError((f"{entry.entry_id}: target has orphan content; no overwrite allowed",))
    for row in entry.versions:
        await _insert(
            connection,
            "pc_artifacts",
            ("scope_id", "family", "artifact_id", "revision", "content"),
            {
                "scope_id": entry.scope_id,
                "family": _FAMILY,
                "artifact_id": entry.artifact_id,
                "revision": row["version"],
                "content": _content(row).model_dump_json(by_alias=True).encode("utf-8"),
            },
        )
        await _insert_lineage(connection, entry, row)
    summary = "active" if entry.state == "active" else "retired" if entry.state == "retired" else "deprecated"
    await _insert(
        connection,
        "pc_artifact_heads",
        _HEAD_COLUMNS,
        {
            "scope_id": entry.scope_id,
            "family": _FAMILY,
            "artifact_id": entry.artifact_id,
            "revision": entry.tail["version"],
            "searchable_text": None,
            "lifecycle_state": summary,
            "replacement_artifact_id": None,
            "governance_generation": entry.state_version,
            "merged_into_id": None,
        },
    )
    for owner in entry.owners:
        mapped_owner = {
            **owner,
            "object_key_hash": _digest(_resource_key(entry.scope_id, _FAMILY, entry.artifact_id)),
            "family": _FAMILY,
            "artifact_id": entry.artifact_id,
            "selector_type": None,
            "selector_entry_id": None,
        }
        present = await connection.scalar(
            text("SELECT COUNT(*) FROM pc_access_owners WHERE owner_kind = 'artifact' AND object_key_hash = :key"),
            {"key": mapped_owner["object_key_hash"]},
        )
        if not present:
            await _insert(connection, "pc_access_owners", _OWNER_COLUMNS, mapped_owner)
    for tag in entry.tags:
        await _insert(
            connection,
            "pc_artifact_tags",
            _TAG_COLUMNS,
            {
                **tag,
                "family": _FAMILY,
                "artifact_id": entry.artifact_id,
                "target_type": "artifact",
                "target_id": entry.artifact_id,
            },
        )
    bindings = entry.bindings
    new_key = _resource_key(entry.scope_id, _FAMILY, entry.artifact_id)
    for binding in bindings:
        singleton = None
        if binding["singleton_key"] is not None:
            singleton = _digest(json.dumps((new_key, binding["role"]), separators=(",", ":")))
        await connection.execute(
            text(
                "UPDATE pc_access_relationships SET family = 'atomic-memory', artifact_id = :id, selector_type = NULL, "
                "selector_entry_id = NULL, resource_key_hash = :key, singleton_key = :singleton "
                "WHERE binding_id = :binding AND resource_key_hash = :old_key"
            ),
            {
                "id": entry.artifact_id,
                "key": _digest(new_key),
                "singleton": singleton,
                "binding": binding["binding_id"],
                "old_key": binding["resource_key_hash"],
            },
        )
    return True


async def _load_tags(connection: AsyncConnection, scope_id: str, artifact_id: str) -> tuple[str, ...]:
    rows = await _rows(
        connection,
        "pc_artifact_tags",
        ("tag_key",),
        "WHERE scope_id = :scope AND family = 'atomic-memory' AND artifact_id = :id AND target_type = 'artifact' AND target_id = :id",
        scope=scope_id,
        id=artifact_id,
    )
    return tuple(sorted({row["tag_key"] for row in rows}))


async def apply_atomic_memory_migration(  # noqa: C901 - One ordered offline maintenance procedure.
    database: AsyncDatabase,
    index: AtomicMemoryIndex,
    *,
    maintenance_confirmed: bool,
    embedding_model: Any = None,
    decisions: Mapping[tuple[str, str, int], CandidateDecision] | None = None,
    snapshot_budget_bytes: int = DEFAULT_SNAPSHOT_BUDGET_BYTES,
    owner_decisions: Mapping[tuple[str, str, str], OwnerDecision] | None = None,
    require_owners: bool = False,
    require_evidence: bool = True,
) -> AtomicMemoryMigrationReport:
    """Archive, import, convert references, then remove legacy collections and citation columns from public tables.

    ``require_evidence`` is false only for a frozen pre-evidence revision that
    converts history before the registered evidence tables exist.
    """

    if not maintenance_confirmed:
        raise AtomicMemoryMigrationError(("apply requires stopped old writers and --maintenance-confirmed",))
    started = perf_counter()
    async with database.transaction() as connection:
        await ensure_supported_atomic_memory_schema(connection)
        lease_format = await _processing_lease_layout(connection)
    async with database.transaction() as connection:
        try:
            inventory = await _inventory(connection, snapshot_budget_bytes=snapshot_budget_bytes)
        except AtomicMemorySnapshotBudgetError as error:
            return AtomicMemoryMigrationReport(action="apply", errors=error.errors)
        owner_counts, owner_errors = await _owner_decision_status(
            connection, inventory, owner_decisions or {}, require_owners=require_owners
        )
        reference_errors: tuple[str, ...] = ()
        if not inventory.errors:
            _counts, reference_errors = await convert_references(
                dict(inventory.collections), dict(decisions or {}), connection=connection
            )
    if inventory.errors or reference_errors or owner_errors:
        return AtomicMemoryMigrationReport(
            action="apply",
            errors=inventory.errors + reference_errors + owner_errors,
            counts={**inventory.counts, **owner_counts},
            processing_snapshot_hash=inventory.processing_snapshot_hash,
        )
    async with database.transaction() as connection:
        await ensure_supported_atomic_memory_schema(connection)
        if "pc_artifact_heads" in await _tables(connection):
            await ensure_artifact_head_searchable_text(connection)
        await ensure_archive_table(connection)
        rebuilt_projection = await drop_obsolete_atomic_memory_projection(connection, index.table)
        await index.initialize(connection)
    archived = 0
    for scope_id, memory_id in sorted(inventory.collections):
        async with database.transaction() as connection:
            try:
                archived += await archive_collection(connection, scope_id, memory_id)
            except ValueError as error:
                raise AtomicMemoryMigrationError((str(error),)) from error
    async with database.transaction() as connection:
        archived_inventory = await _inventory(connection, snapshot_budget_bytes=snapshot_budget_bytes)
    if archived_inventory.errors:
        raise AtomicMemoryMigrationError(archived_inventory.errors)
    publisher = AtomicMemoryProjectionPublisher(index, embedding_model=embedding_model)
    imported = 0
    migrated_grant_receipts = 0
    for entry in archived_inventory.entries:
        async with database.transaction() as connection:
            head = await _head(connection, entry)
        prepared: PreparedAtomicMemoryProjection | None = None
        if head is None and entry.state == "active":
            prepared = await publisher.prepare(_content(entry.tail))
        async with database.transaction() as connection:
            # Explicit maintenance is still required; this detects writes to a
            # container between initial inspection and this entry's commit.
            current = await connection.execute(
                text(
                    "SELECT h.revision, a.content FROM pc_artifact_heads h JOIN pc_artifacts a "
                    "ON a.scope_id = h.scope_id AND a.family = h.family AND a.artifact_id = h.artifact_id AND a.revision = h.revision "
                    "WHERE h.scope_id = :scope AND h.family = 'memory' AND h.artifact_id = :id"
                ),
                {"scope": entry.scope_id, "id": entry.memory_id},
            )
            source = current.mappings().one_or_none()
            if source is not None and (
                source["revision"] != entry.collection_revision
                or sha256(bytes(source["content"])).hexdigest() != entry.collection_content_hash
            ):
                raise AtomicMemoryMigrationError(("legacy collection head changed during maintenance",))
            imported_entry = await _import_entry(connection, entry)
            owner_decision = (owner_decisions or {}).get((entry.scope_id, entry.memory_id, entry.entry_id))
            if owner_decision is not None:
                await _establish_owner_decision(database, connection, entry, owner_decision)
            migrated_grant_receipts += await _migrate_grant_receipts(connection, entry)
            if not imported_entry:
                continue
            if prepared is not None:
                record = SimpleNamespace(
                    artifact=_AtomicArtifact(
                        artifact_id=entry.artifact_id, revision=entry.tail["version"], content=_content(entry.tail)
                    ),
                    state=SimpleNamespace(state="active", state_version=entry.state_version),
                )
                await publisher.publish(connection, entry.scope_id, record, prepared)
            else:
                await publisher.remove(connection, entry.scope_id, entry.artifact_id)
            imported += 1
    async with database.transaction() as connection:
        tables = await _tables(connection)
        after = await _processing_snapshot(connection, tables, [], snapshot_budget_bytes=snapshot_budget_bytes)
        if after != inventory.processing_snapshot_hash:
            raise AtomicMemoryMigrationError((
                "cursor, generation, high-water mark or accepted processing work changed",
            ))
        if lease_format is not None:
            leases = ARTIFACT_PROCESSING_LEASES_TABLE
            expired = datetime(1970, 1, 1, tzinfo=UTC).replace(tzinfo=None)
            holder = "atomic-memory-v1-maintenance"
            await connection.execute(
                update(leases)
                .where(
                    scheduling_leases(lease_format),
                    or_(
                        leases.c.holder_id != holder,
                        leases.c.lease_expires_at.is_(None),
                        leases.c.lease_expires_at > expired,
                    ),
                )
                .values(
                    holder_id=holder, supervisor_generation=leases.c.supervisor_generation + 1, lease_expires_at=expired
                )
            )
    # Processing work was compared above; reference conversion intentionally rewrites Sources and Candidates.
    reference_counts, reference_errors = await convert_references(
        dict(archived_inventory.collections), dict(decisions or {}), database=database
    )
    if reference_errors:
        raise AtomicMemoryMigrationError(reference_errors)
    async with database.transaction() as connection:
        await drop_legacy_foreign_keys(connection)
    # Removal is the only completion evidence the startup gate reads, so the
    # import, references and projection are accepted before any collection leaves.
    async with database.transaction() as connection:
        report = await _verify_atomic_memory_migration(
            connection,
            index=index,
            check_projection=not rebuilt_projection,
            thorough=True,
            collections_removed=False,
            require_evidence=require_evidence,
            snapshot_budget_bytes=snapshot_budget_bytes,
        )
    if not report.ready:
        raise AtomicMemoryMigrationError(report.errors)
    try:
        removed = await remove_legacy_collections(database, dict(archived_inventory.collections))
    except ValueError as error:
        raise AtomicMemoryMigrationError((str(error),)) from error
    async with database.transaction() as connection:
        await drop_legacy_citation_columns(connection)
        if require_evidence and "pc_artifacts" in await _tables(connection):
            from powercontext.builtin.runtime.atomic_memory_rebuild import rebuild_atomic_memory_evidence

            # Imported revisions never accepted a declaration; derive neutral facts
            # from the converted lineage without manufacturing historical snapshots.
            await rebuild_atomic_memory_evidence(connection, index)
    async with database.transaction() as connection:
        residual = await residual_issues(
            connection, await _tables(connection), thorough=False, require_evidence=require_evidence
        )
    if rebuilt_projection:
        residual.append(
            "the obsolete development projection was recreated empty; run "
            "powercontext server atomic-memory-rebuild-projection --maintenance-confirmed"
        )
    return report.model_copy(
        update={
            "action": "apply",
            "ready": not residual,
            "errors": tuple(residual),
            "counts": {
                **report.counts,
                **{f"reference_{name}": value for name, value in reference_counts.items()},
                **owner_counts,
                "pending_owner_repairs": 0,
                "completed_owner_repairs": owner_counts["completed_owner_repairs"]
                + owner_counts["pending_owner_repairs"],
                "archived_collections": archived,
                "removed_collections": removed,
                "imported_entries": imported,
                "migrated_grant_receipts": migrated_grant_receipts,
                "elapsed_ms": int((perf_counter() - started) * 1000),
            },
        }
    )


async def verify_atomic_memory_migration(
    connection: AsyncConnection,
    *,
    index: AtomicMemoryIndex | None = None,
    thorough: bool = True,
    snapshot_budget_bytes: int = DEFAULT_SNAPSHOT_BUDGET_BYTES,
    owner_decisions: Mapping[tuple[str, str, str], OwnerDecision] | None = None,
    require_owners: bool = False,
) -> AtomicMemoryMigrationReport:
    """Prove import, reference conversion and removal plus current consistency; never reset a post-upgrade head."""

    report = await _verify_atomic_memory_migration(
        connection,
        index=index,
        check_projection=True,
        thorough=thorough,
        snapshot_budget_bytes=snapshot_budget_bytes,
    )
    if (not owner_decisions and not require_owners) or report.processing_snapshot_hash is None:
        return report
    inventory = await _inventory(connection, snapshot_budget_bytes=snapshot_budget_bytes)
    owner_counts, owner_errors = await _owner_decision_status(
        connection, inventory, owner_decisions or {}, require_owners=require_owners
    )
    return report.model_copy(
        update={
            "ready": report.ready and not owner_errors and owner_counts["pending_owner_repairs"] == 0,
            "counts": {**report.counts, **owner_counts},
            "errors": tuple(dict.fromkeys(report.errors + owner_errors)),
        }
    )


async def verify_atomic_memory_migration_authority(
    connection: AsyncConnection, *, snapshot_budget_bytes: int = DEFAULT_SNAPSHOT_BUDGET_BYTES
) -> AtomicMemoryMigrationReport:
    """Require completed history import before repairing only the derived current rows."""

    return await _verify_atomic_memory_migration(
        connection, check_projection=False, thorough=False, snapshot_budget_bytes=snapshot_budget_bytes
    )


async def _verify_atomic_memory_migration(  # noqa: C901 - One frozen import verification with optional projection checks.
    connection: AsyncConnection,
    *,
    index: AtomicMemoryIndex | None = None,
    check_projection: bool,
    thorough: bool,
    collections_removed: bool = True,
    require_evidence: bool = True,
    snapshot_budget_bytes: int = DEFAULT_SNAPSHOT_BUDGET_BYTES,
) -> AtomicMemoryMigrationReport:

    try:
        await ensure_supported_atomic_memory_schema(connection)
        await _processing_lease_layout(connection)
        inventory = await _inventory(connection, snapshot_budget_bytes=snapshot_budget_bytes)
    except AtomicMemoryMigrationError as error:
        return AtomicMemoryMigrationReport(action="verify", errors=error.errors)
    errors = list(inventory.errors)
    tables = await _tables(connection)
    errors.extend(
        await residual_issues(
            connection,
            tables,
            thorough=thorough,
            collections_removed=collections_removed,
            require_evidence=require_evidence,
        )
    )
    schema_errors = await _merge_schema_errors(connection, tables)
    required = {"pc_artifact_heads", "pc_artifact_lineage_artifacts"}
    if check_projection:
        required.add("pc_atomic_memory_current")
    if schema_errors or (inventory.entries and not required <= tables):
        errors.extend(schema_errors)
        if inventory.entries and not required <= tables:
            errors.append("Atomic Memory head/lineage/current tables are absent")
        return AtomicMemoryMigrationReport(
            action="verify",
            errors=tuple(errors),
            counts=inventory.counts,
            processing_snapshot_hash=inventory.processing_snapshot_hash,
        )
    verified = 0
    pending_grant_receipts = 0
    for entry in inventory.entries:
        prefix = f"{entry.scope_id}/{entry.memory_id}/{entry.entry_id}"
        previous_errors = len(errors)
        try:
            errors.extend(f"{prefix}: {issue}" for issue in await _history_issues(connection, entry))
            head = await _head(connection, entry)
            _require(head is not None, "mapped head is missing")
            if head is None:
                raise ValueError("mapped head is missing")  # noqa: TRY003, TRY301
            state = _head_state(head)
            _require(head["revision"] >= entry.tail["version"], "mapped head is behind imported history")
            _require(
                head["governance_generation"] >= entry.state_version,
                "mapped lifecycle generation is behind legacy history",
            )
            if head["revision"] == entry.tail["version"] and head["governance_generation"] == entry.state_version:
                _require(state == entry.state, "initial mapped lifecycle differs")
            legacy_bindings = await _rows(
                connection,
                "pc_access_relationships",
                ("binding_id",),
                "WHERE scope_id = :scope AND family = 'memory' AND artifact_id = :memory AND selector_entry_id = :entry",
                scope=entry.scope_id,
                memory=entry.memory_id,
                entry=entry.entry_id,
            )
            _require(not legacy_bindings, "legacy grants were not retargeted")
            for binding in await _mapped_grants(connection, entry):
                creation = await _grant_creation_receipt(
                    connection,
                    binding,
                    _resource_key(entry.scope_id, "memory", entry.memory_id, entry.entry_id),
                    _resource_key(entry.scope_id, _FAMILY, entry.artifact_id),
                )
                if creation is not None and creation[0]["payload_hash"] != creation[1]:
                    pending_grant_receipts += 1
                    errors.append(
                        f"{prefix}: {binding['binding_id']}: grant creation receipt uses legacy resource; rerun apply"
                    )
            if not check_projection:
                verified += len(errors) == previous_errors
                continue
            projection = (
                (
                    await connection.execute(
                        text(
                            "SELECT revision, state_version, content_hash, projection_format, kind, text, searchable_text, tag_keys, "
                            "embedding, profile_fingerprint, embedding_input_hash "
                            "FROM pc_atomic_memory_current WHERE scope_id = :scope AND artifact_id = :id"
                        ),
                        {"scope": entry.scope_id, "id": entry.artifact_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if state != "active":
                _require(projection is None, "nonactive memory remains in current projection")
            else:
                _require(projection is not None, "active memory has no current projection")
                if projection is None:
                    raise ValueError("active memory has no current projection")  # noqa: TRY003, TRY301
                content_row = (
                    await _rows(
                        connection,
                        "pc_artifacts",
                        ("content",),
                        "WHERE scope_id = :scope AND family = 'atomic-memory' AND artifact_id = :id AND revision = :revision",
                        scope=entry.scope_id,
                        id=entry.artifact_id,
                        revision=head["revision"],
                    )
                )[0]
                content = _decode(content_row["content"])
                _require(
                    projection["revision"] == head["revision"]
                    and projection["state_version"] == head["governance_generation"],
                    "projection versions differ",
                )
                _require(
                    projection["kind"] == content["kind"]
                    and projection["text"] == content["text"]
                    and projection["content_hash"] == sha256(rfc8785.dumps(_normalize(content))).hexdigest(),
                    "projection body or hash differs",
                )
                _require(projection["projection_format"] == _PROJECTION_FORMAT, "unsupported current projection format")
                _require(
                    projection["searchable_text"] == analyze_text(content["kind"] + "\n" + content["text"]),
                    "projection full-text body differs",
                )
                _require(
                    tuple(sorted(_decode(projection["tag_keys"])))
                    == await _load_tags(connection, entry.scope_id, entry.artifact_id),
                    "projection tags differ from formal tags",
                )
                if index is not None:
                    profile = index.capabilities.embedding_profile
                    if profile is None:
                        _require(
                            all(
                                projection[name] is None
                                for name in ("embedding", "profile_fingerprint", "embedding_input_hash")
                            ),
                            "no-vector current row retained a vector",
                        )
                    else:
                        _require(
                            projection["embedding"] is not None
                            and projection["profile_fingerprint"] == atomic_memory_profile_fingerprint(profile)
                            and projection["embedding_input_hash"]
                            == atomic_memory_embedding_input_hash(content["kind"], content["text"]),
                            "projection vector input/profile is incomplete",
                        )
            verified += len(errors) == previous_errors
        except (ValueError, KeyError, IndexError, AtomicMemoryMigrationError) as error:
            errors.append(f"{prefix}: {error}")
    return AtomicMemoryMigrationReport(
        action="verify",
        ready=not errors,
        counts={
            **inventory.counts,
            "verified_entries": verified,
            "pending_grant_receipts": pending_grant_receipts,
        },
        errors=tuple(errors),
        processing_snapshot_hash=inventory.processing_snapshot_hash,
    )


__all__ = [
    "DEFAULT_SNAPSHOT_BUDGET_BYTES",
    "MIGRATION_ID",
    "OWNER_DECISIONS_FORMAT",
    "AtomicMemoryMigrationError",
    "AtomicMemoryMigrationReport",
    "AtomicMemorySnapshotBudgetError",
    "OwnerDecision",
    "apply_atomic_memory_migration",
    "assert_atomic_memory_migration_ready",
    "load_owner_decisions",
    "plan_atomic_memory_migration",
    "preflight_processing_snapshot",
    "verify_atomic_memory_migration",
    "verify_atomic_memory_migration_authority",
]
