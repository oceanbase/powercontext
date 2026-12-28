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

"""Offline current-projection repair and verification of retained Atomic history."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from hashlib import sha256
from itertools import groupby
from time import perf_counter

from pydantic import BaseModel, Field
from sqlalchemy import and_, case, exists, func, inspect, literal, select, tuple_
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.atomic_memory.models import (
    AtomicMemory,
    AtomicMemoryContent,
    AtomicMemoryRecord,
    AtomicMemoryState,
    AtomicMemoryStateValue,
)
from powercontext.builtin.artifacts.memory.canonical import canonical_json
from powercontext.builtin.artifacts.search import analyze_text
from powercontext.builtin.inference import EmbeddingModel
from powercontext.builtin.persistence.artifact_governance import decode_artifact_governance
from powercontext.builtin.persistence.artifacts import ArtifactRepository
from powercontext.builtin.persistence.atomic_memory import (
    AtomicMemoryStateRepository,
    _atomic_state,
)
from powercontext.builtin.persistence.atomic_memory_evidence import (
    AtomicMemoryEvidenceAnnotation,
    AtomicMemoryEvidenceRepository,
)
from powercontext.builtin.persistence.atomic_memory_index import (
    AtomicMemoryIndex,
    AtomicMemoryIndexError,
    AtomicMemoryProjectionPublisher,
    atomic_memory_embedding_input,
    atomic_memory_embedding_input_hash,
    atomic_memory_profile_fingerprint,
    drop_obsolete_atomic_memory_projection,
    load_verification_tags,
)
from powercontext.builtin.persistence.atomic_memory_index_schema import (
    ATOMIC_MEMORY_EVIDENCE_PROJECTION_TABLE,
    ATOMIC_MEMORY_PROJECTION_FORMAT,
)
from powercontext.builtin.persistence.atomic_memory_readiness import (
    atomic_memory_readiness_issues,
    ensure_supported_atomic_memory_schema,
)
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.oceanbase.atomic_memory_index import OceanBaseAtomicMemoryIndex
from powercontext.builtin.persistence.revision_metadata_schema import ensure_artifact_revision_metadata_schema
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.persistence.tables import (
    ARTIFACT_HEADS_TABLE,
    ARTIFACT_LINEAGE_SOURCES_TABLE,
    ARTIFACT_REVISION_COLUMNS,
    ARTIFACTS_TABLE,
)
from powercontext.sources import SourceRef


class AtomicMemoryProjectionRebuildReport(BaseModel):
    ready: bool = False
    profile_fingerprint: str | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    errors: tuple[str, ...] = ()


async def _require_authority(connection: AsyncConnection, *, require_evidence: bool = True) -> None:
    await ensure_supported_atomic_memory_schema(connection)
    tables = set(await connection.run_sync(lambda sync: inspect(sync).get_table_names()))
    required = {
        "pc_artifact_heads",
        "pc_artifacts",
        "pc_artifact_tags",
        "pc_access_owners",
        "pc_access_relationships",
        "pc_access_relationship_heads",
    }
    if not required <= tables:
        raise AtomicMemoryIndexError(
            "authority-schema", "Atomic Memory authority is absent; complete initialization and history migration first"
        )
    issues = await atomic_memory_readiness_issues(connection, tables, require_evidence=require_evidence)
    if issues:
        raise AtomicMemoryIndexError("migration-pending", "Atomic Memory migration is not ready: " + "; ".join(issues))
    heads = ARTIFACT_HEADS_TABLE
    artifacts = ARTIFACTS_TABLE
    identity = and_(
        artifacts.c.scope_id == heads.c.scope_id,
        artifacts.c.family == heads.c.family,
        artifacts.c.artifact_id == heads.c.artifact_id,
    )
    missing_history_head = await connection.scalar(
        select(artifacts.c.artifact_id)
        .where(artifacts.c.family == AtomicMemory.family, ~exists(select(heads.c.artifact_id).where(identity)))
        .limit(1)
    )
    if missing_history_head is not None:
        raise AtomicMemoryIndexError("authority-orphan", "Atomic Memory history has no head")
    latest_revision = select(func.max(artifacts.c.revision)).where(identity).scalar_subquery()
    inconsistent_head = await connection.scalar(
        select(heads.c.artifact_id)
        .where(
            heads.c.family == AtomicMemory.family,
            (latest_revision.is_(None)) | (heads.c.revision != latest_revision),
        )
        .limit(1)
    )
    if inconsistent_head is not None:
        raise AtomicMemoryIndexError("authority-head", "Atomic Memory head does not select its latest revision")


async def _identity_batch(
    connection: AsyncConnection, after: tuple[str, str] | None, batch_size: int
) -> tuple[tuple[str, str], ...]:
    heads = ARTIFACT_HEADS_TABLE
    statement = select(heads.c.scope_id, heads.c.artifact_id).where(heads.c.family == AtomicMemory.family)
    if after is not None:
        statement = statement.where(tuple_(heads.c.scope_id, heads.c.artifact_id) > after)
    rows = (await connection.execute(statement.order_by(heads.c.scope_id, heads.c.artifact_id).limit(batch_size))).all()
    return tuple((str(row.scope_id), str(row.artifact_id)) for row in rows)


async def _evidence_history(
    connection: AsyncConnection,
    artifacts: ArtifactRepository,
    batch_size: int,
    sources: SourceRepository | None,
    *,
    selected_scope: str | None = None,
) -> AsyncIterator[tuple[AtomicMemoryEvidenceAnnotation, ...]]:
    table = ARTIFACTS_TABLE
    evidence = AtomicMemoryEvidenceRepository()
    if connection.dialect.name == "sqlite":
        batch_size = min(batch_size, 400)
    after: tuple[str, str, int] | None = None
    while True:
        statement = select(*ARTIFACT_REVISION_COLUMNS).where(table.c.family == AtomicMemory.family)
        if selected_scope is not None:
            statement = statement.where(table.c.scope_id == selected_scope)
        if after is not None:
            statement = statement.where(tuple_(table.c.scope_id, table.c.artifact_id, table.c.revision) > after)
        rows = (
            await connection.execute(
                statement.order_by(table.c.scope_id, table.c.artifact_id, table.c.revision).limit(batch_size)
            )
        ).all()
        if not rows:
            break
        # Rows are ordered by scope, so one page holds contiguous per-scope groups.
        for scope_id, group in groupby(rows, key=lambda row: str(row.scope_id)):
            revisions = tuple(group)
            lineage = ARTIFACT_LINEAGE_SOURCES_TABLE
            keys = tuple((str(row.artifact_id), int(row.revision)) for row in revisions)
            source_rows = (
                (
                    await connection.execute(
                        select(lineage)
                        .where(
                            lineage.c.scope_id == scope_id,
                            lineage.c.family == AtomicMemory.family,
                            tuple_(lineage.c.artifact_id, lineage.c.revision).in_(keys),
                        )
                        .order_by(lineage.c.artifact_id, lineage.c.revision, lineage.c.ordinal)
                    )
                )
                .mappings()
                .all()
            )
            by_revision: dict[tuple[str, int], list[SourceRef]] = {}
            for row in source_rows:
                by_revision.setdefault((str(row["artifact_id"]), int(row["revision"])), []).append(
                    SourceRef(source_type=row["source_type"], source_id=row["source_id"])
                )
            inputs = []
            for row in revisions:
                reference = ArtifactRef(
                    family=AtomicMemory.family, artifact_id=str(row.artifact_id), revision=int(row.revision)
                )
                AtomicMemoryContent.model_validate(artifacts.decode_content(row._mapping))
                # Evidence binds exact Source identities, independently of citation
                # positions introduced by a later schema revision.
                inputs.append((reference, by_revision.get((reference.artifact_id, reference.revision), ())))
                after = scope_id, reference.artifact_id, reference.revision
            annotations = await evidence.verify_many(connection, scope_id, inputs, sources=sources)
            # Body availability is a live verification result. The persisted projection
            # describes the accepted binding, which a later purge cannot rewrite.
            yield tuple(_retained_binding(item) for item in annotations)


def _retained_binding(annotation):
    if not any(source.verification for source in annotation.sources):
        return annotation
    return annotation.model_copy(
        update={"sources": tuple(source.model_copy(update={"verification": None}) for source in annotation.sources)}
    )


def _obsolete_evidence():
    projection = ATOMIC_MEMORY_EVIDENCE_PROJECTION_TABLE
    return ~exists(
        select(ARTIFACTS_TABLE.c.artifact_id).where(
            ARTIFACTS_TABLE.c.scope_id == projection.c.scope_id,
            ARTIFACTS_TABLE.c.family == AtomicMemory.family,
            ARTIFACTS_TABLE.c.artifact_id == projection.c.artifact_id,
            ARTIFACTS_TABLE.c.revision == projection.c.revision,
        )
    )


async def rebuild_atomic_memory_evidence(
    connection: AsyncConnection,
    index: AtomicMemoryIndex,
    *,
    batch_size: int = 100,
    sources: SourceRepository | None = None,
    guard: Callable[[], None] = lambda: None,
    scope_id: str | None = None,
) -> None:
    """Rebuild disposable revision facts without changing history or invoking models.

    The maintenance caller owns schema admission, writer exclusion and the transaction.
    """
    if isinstance(batch_size, bool) or not 1 <= batch_size <= 1000:
        raise AtomicMemoryIndexError("batch-size", "Projection rebuild batch size must be between 1 and 1000")
    artifacts = ArtifactRepository((AtomicMemory,))
    async for batch in _evidence_history(connection, artifacts, batch_size, sources, selected_scope=scope_id):
        for annotation in batch:
            guard()
            await index.project_evidence(connection, annotation)
    table = ATOMIC_MEMORY_EVIDENCE_PROJECTION_TABLE
    statement = table.delete().where(_obsolete_evidence())
    if scope_id is not None:
        statement = statement.where(table.c.scope_id == scope_id)
    await connection.execute(statement)


async def _verify_history(
    connection: AsyncConnection,
    index: AtomicMemoryIndex,
    artifacts: ArtifactRepository,
    batch_size: int,
    sources: SourceRepository | None,
    require_projection: bool,
) -> dict[str, int]:
    revisions = neutral_sources = differing = 0
    async for batch in _evidence_history(connection, artifacts, batch_size, sources):
        revisions += len(batch)
        neutral_sources += sum(
            source.declaration.authority == "untrusted" and source.declaration.verification == "unknown"
            for annotation in batch
            for source in annotation.sources
        )
        if require_projection:
            projected = await index.read_evidence_projections(
                connection, batch[0].scope_id, tuple(item.artifact_ref for item in batch)
            )
            differing += sum(expected != actual for expected, actual in zip(batch, projected, strict=True))
    counts = {"historical_revisions": revisions, "neutral_sources": neutral_sources}
    if require_projection:
        counts["evidence_projection_differences"] = differing + int(
            await connection.scalar(
                select(func.count()).select_from(ATOMIC_MEMORY_EVIDENCE_PROJECTION_TABLE).where(_obsolete_evidence())
            )
            or 0
        )
    return counts


def _current_records():
    # Historical migration checkpoints may predate lineage and revision metadata.
    heads, bodies = ARTIFACT_HEADS_TABLE, ARTIFACTS_TABLE
    return (
        select(
            heads.c.scope_id,
            heads.c.family,
            heads.c.artifact_id,
            heads.c.revision,
            heads.c.lifecycle_state,
            heads.c.replacement_artifact_id,
            heads.c.merged_into_id,
            heads.c.governance_generation,
            bodies.c.content,
        )
        .select_from(
            heads.outerjoin(
                bodies,
                and_(*(heads.c[name] == bodies.c[name] for name in ("scope_id", "family", "artifact_id", "revision"))),
            )
        )
        .where(heads.c.family == AtomicMemory.family)
    )


def _decode_record(artifacts: ArtifactRepository, row: RowMapping, state: AtomicMemoryState) -> AtomicMemoryRecord:
    if row["content"] is None:
        raise AtomicMemoryIndexError("authority-content", "Atomic Memory head has no authoritative content")
    artifact = AtomicMemory(
        artifact_id=str(row["artifact_id"]),
        revision=int(row["revision"]),
        content=AtomicMemoryContent.model_validate(artifacts.decode_content(row)),
    )
    return AtomicMemoryRecord(artifact=artifact, state=state)


async def _locked_record(
    connection: AsyncConnection, artifacts: ArtifactRepository, scope_id: str, artifact_id: str
) -> AtomicMemoryRecord:
    state_repository = AtomicMemoryStateRepository()
    state = await state_repository.get(connection, scope_id, artifact_id)
    await state_repository.require_summary(connection, scope_id, artifact_id, state)
    heads = ARTIFACT_HEADS_TABLE.c
    statement = _current_records().where(heads.scope_id == scope_id, heads.artifact_id == artifact_id).with_for_update()
    row = (await connection.execute(statement)).mappings().one_or_none()
    if row is None:
        raise AtomicMemoryIndexError("authority-content", "Atomic Memory head has no authoritative content")
    return _decode_record(artifacts, row, state)


def _obsolete_current(index: AtomicMemoryIndex):
    current = index.table
    heads = ARTIFACT_HEADS_TABLE
    return ~exists(
        select(heads.c.artifact_id).where(
            heads.c.scope_id == current.c.scope_id,
            heads.c.artifact_id == current.c.artifact_id,
            heads.c.family == AtomicMemory.family,
            heads.c.lifecycle_state == "active",
            heads.c.merged_into_id.is_(None),
        )
    )


def _projection_differences(
    connection: AsyncConnection,
    index: AtomicMemoryIndex,
    record: AtomicMemoryRecord,
    row: RowMapping,
    *,
    tags: tuple[str, ...],
) -> list[str]:
    content = record.artifact.content
    profile = index.capabilities.embedding_profile
    fingerprint = None if profile is None else atomic_memory_profile_fingerprint(profile)
    expected = {
        "revision": record.artifact.revision,
        "state_version": record.state.state_version,
        "content_hash": sha256(canonical_json(content.model_dump(mode="json", by_alias=True))).hexdigest(),
        "projection_format": ATOMIC_MEMORY_PROJECTION_FORMAT,
        "kind": content.kind,
        "text": content.text,
        "description": content.description,
        "searchable_text": analyze_text(atomic_memory_embedding_input(content.kind, content.text)),
        "profile_fingerprint": fingerprint,
        "embedding_input_hash": None
        if profile is None
        else atomic_memory_embedding_input_hash(content.kind, content.text),
    }
    differing = [name for name, value in expected.items() if row[name] != value]
    if tuple(json.loads(row["tag_keys"])) != tags:
        differing.append("tag_keys")
    if (row["embedding"] is None) != (profile is None):
        differing.append("embedding")
    elif profile is not None and connection.dialect.name == "sqlite" and len(row["embedding"]) != profile.dimension * 4:
        differing.append("embedding_dimension")
    from powercontext.builtin.persistence.vector_backfill_admission import permits_missing_vectors

    if (
        permits_missing_vectors("atomic-memory")
        and profile is not None
        and all(row[name] is None for name in ("embedding", "embedding_input_hash", "profile_fingerprint"))
    ):
        differing = [
            name for name in differing if name not in {"embedding", "embedding_input_hash", "profile_fingerprint"}
        ]
    return differing


async def verify_atomic_memory_evidence(
    connection: AsyncConnection,
    index: AtomicMemoryIndex,
    *,
    batch_size: int = 100,
    sources: SourceRepository | None = None,
) -> AtomicMemoryProjectionRebuildReport:
    """Validate exact revision facts independently of the deployed vector profile."""
    if isinstance(batch_size, bool) or not 1 <= batch_size <= 1000:
        raise AtomicMemoryIndexError("batch-size", "Projection rebuild batch size must be between 1 and 1000")
    await _require_authority(connection)
    counts = await _verify_history(connection, index, ArtifactRepository((AtomicMemory,)), batch_size, sources, True)
    differences = counts["evidence_projection_differences"]
    return AtomicMemoryProjectionRebuildReport(
        ready=not differences,
        counts=counts,
        errors=(f"{differences} evidence projections differ from retained history",) if differences else (),
    )


def _verification_columns(index: AtomicMemoryIndex, available: set[str], dialect: str):
    projection_columns = []
    for column in index.table.c:
        if column.name == "description" and column.name not in available:
            projection_columns.append(literal(None).label("description"))
        elif column.name == "embedding" and dialect == "mysql":
            # OceanBase enforces the registered vector dimension. This audit uses
            # only presence; avoid transferring and decoding every vector value.
            projection_columns.append(case((column.is_(None), None), else_=True).label("embedding"))
        else:
            projection_columns.append(column)
    return projection_columns


async def _verification_pages(
    connection: AsyncConnection, artifacts: ArtifactRepository, batch_size: int
) -> AsyncIterator[dict[tuple[str, str], AtomicMemoryRecord]]:
    """Scan authoritative records in the caller's snapshot, including inactive heads."""
    after = None
    # Two bound values per identity must fit older SQLite parameter limits.
    page_size = min(batch_size, 400) if connection.dialect.name == "sqlite" else batch_size
    heads = ARTIFACT_HEADS_TABLE.c
    page = _current_records().order_by(heads.scope_id, heads.artifact_id).limit(page_size)
    while True:
        statement = page
        if after is not None:
            statement = statement.where(tuple_(heads.scope_id, heads.artifact_id) > after)
        rows = (await connection.execute(statement)).mappings().all()
        if not rows:
            break
        after = (str(rows[-1]["scope_id"]), str(rows[-1]["artifact_id"]))
        active_records = {}
        for row in rows:
            state = _atomic_state(decode_artifact_governance(row))
            # Decode inactive bodies too: corrupt history must still fail verification.
            record = _decode_record(artifacts, row, state)
            if state.state is AtomicMemoryStateValue.ACTIVE:
                active_records[str(row["scope_id"]), str(row["artifact_id"])] = record
        if active_records:
            yield active_records


async def verify_atomic_memory_current(
    connection: AsyncConnection,
    index: AtomicMemoryIndex,
    /,
    *,
    batch_size: int = 100,
    sources: SourceRepository | None = None,
    require_evidence: bool = False,
    require_evidence_projection: bool = False,
) -> AtomicMemoryProjectionRebuildReport:
    """Check current projections and optionally each exact revision's retained evidence without business row locks.

    The caller owns a consistent read snapshot or an exclusive maintenance
    transaction, including for identities created after migration. Frozen
    pre-evidence migrations retain projection-only validation; current maintenance
    and rebuild operations explicitly require evidence verification.
    """

    if isinstance(batch_size, bool) or not 1 <= batch_size <= 1000:
        raise AtomicMemoryIndexError("batch-size", "Projection rebuild batch size must be between 1 and 1000")
    await _require_authority(connection, require_evidence=require_evidence or require_evidence_projection)
    artifacts = ArtifactRepository((AtomicMemory,))
    history_counts = (
        await _verify_history(connection, index, artifacts, batch_size, sources, require_evidence_projection)
        if require_evidence or require_evidence_projection
        else {}
    )
    profile = index.capabilities.embedding_profile
    fingerprint = None if profile is None else atomic_memory_profile_fingerprint(profile)
    columns = await connection.run_sync(
        lambda sync: {column["name"] for column in inspect(sync).get_columns(index.table.name)}
    )
    # Intermediate registered revisions predate the nullable description column.
    # Compare absent metadata as null without selecting a column not yet added.
    projection_columns = _verification_columns(index, columns, connection.dialect.name)
    errors: list[str] = []
    if history_counts.get("evidence_projection_differences"):
        errors.append(
            f"{history_counts['evidence_projection_differences']} evidence projections differ from retained history"
        )
    active = 0
    async for active_records in _verification_pages(connection, artifacts, batch_size):
        projected = {
            (str(row["scope_id"]), str(row["artifact_id"])): row
            for row in (
                await connection.execute(
                    select(*projection_columns).where(
                        tuple_(index.table.c.scope_id, index.table.c.artifact_id).in_(tuple(active_records))
                    )
                )
            ).mappings()
        }
        tags = await load_verification_tags(connection, tuple(key for key in active_records if key in projected))
        active += len(active_records)
        for (scope_id, artifact_id), record in active_records.items():
            row = projected.get((scope_id, artifact_id))
            if row is None:
                errors.append(f"{scope_id}/{artifact_id}: active projection is missing")
                continue
            differing = _projection_differences(connection, index, record, row, tags=tags[scope_id, artifact_id])
            if differing:
                errors.append(f"{scope_id}/{artifact_id}: projection differs: {', '.join(differing)}")
    obsolete = int(
        await connection.scalar(select(func.count()).select_from(index.table).where(_obsolete_current(index))) or 0
    )
    if obsolete:
        errors.append(f"{obsolete} nonactive or orphan rows remain in the current projection")
    return AtomicMemoryProjectionRebuildReport(
        ready=not errors,
        profile_fingerprint=fingerprint,
        counts={"active_rows": active, "obsolete_rows": obsolete, **history_counts},
        errors=tuple(errors),
    )


async def _initialize_rebuild(connection: AsyncConnection, index: AtomicMemoryIndex) -> None:
    await _require_authority(connection)
    await ensure_artifact_revision_metadata_schema(connection)
    await drop_obsolete_atomic_memory_projection(connection, index.table)
    try:
        await index.initialize(connection)
    except AtomicMemoryIndexError as error:
        if error.code != "vector-schema" or not isinstance(index, OceanBaseAtomicMemoryIndex):
            raise
        await index.reconfigure_vector_column(connection)


async def rebuild_atomic_memory_current(
    connection: AsyncConnection,
    index: AtomicMemoryIndex,
    *,
    batch_size: int = 100,
    sources: SourceRepository | None = None,
    guard: Callable[[], None] = lambda: None,
) -> AtomicMemoryProjectionRebuildReport:
    """Repair registered no-vector rows inside the maintenance owner's transaction.

    The caller validates the existing schema, owns backup/recovery and commits
    only after full Server validation. No initialization or external I/O occurs.
    ``sources`` is the deployment's Source registry: passing it keeps this repair's
    evidence verdict identical to the runtime read path. A maintenance bundle has no
    host registry, so it omits this and admission uses ``BUILTIN_SOURCE_REGISTRY``.
    """
    if index.capabilities.embedding_profile is not None:
        raise AtomicMemoryIndexError("embedding-profile", "Registered repair requires a no-vector profile")
    await _require_authority(connection)
    artifacts = ArtifactRepository((AtomicMemory,))
    publisher = AtomicMemoryProjectionPublisher(index)
    after = None
    while batch := await _identity_batch(connection, after, batch_size):
        guard()
        for scope_id, artifact_id in batch:
            record = await _locked_record(connection, artifacts, scope_id, artifact_id)
            if record.state.state is AtomicMemoryStateValue.ACTIVE:
                await publisher.publish(connection, scope_id, record, await publisher.prepare(record.artifact.content))
            else:
                await publisher.remove(connection, scope_id, artifact_id)
            after = scope_id, artifact_id
    await connection.execute(index.table.delete().where(_obsolete_current(index)))
    await rebuild_atomic_memory_evidence(connection, index, batch_size=batch_size, sources=sources, guard=guard)
    return await verify_atomic_memory_current(
        connection,
        index,
        batch_size=batch_size,
        sources=sources,
        require_evidence=True,
        require_evidence_projection=True,
    )


async def rebuild_atomic_memory_projection(
    database: AsyncDatabase,
    index: AtomicMemoryIndex,
    *,
    maintenance_confirmed: bool,
    embedding_model: EmbeddingModel | None = None,
    batch_size: int = 100,
    sources: SourceRepository | None = None,
) -> AtomicMemoryProjectionRebuildReport:
    """Repair current without changing revisions, Family state or retained history.

    Each row commits after its prepared content/state/profile are rechecked.
    A failed run may leave partial derived repair; repeat it while maintenance
    remains in force. No candidate, vector-history cache or progress table exists.
    """

    if not maintenance_confirmed:
        raise AtomicMemoryIndexError(
            "maintenance-required", "Projection rebuild requires stopped writers and --maintenance-confirmed"
        )
    if isinstance(batch_size, bool) or not 1 <= batch_size <= 1000:
        raise AtomicMemoryIndexError("batch-size", "Projection rebuild batch size must be between 1 and 1000")
    profile = index.capabilities.embedding_profile
    if profile is not None and (embedding_model is None or embedding_model.profile != profile):
        raise AtomicMemoryIndexError(
            "embedding-profile", "Projection rebuild model does not match the configured profile"
        )
    started = perf_counter()
    async with database.transaction() as connection:
        await _initialize_rebuild(connection, index)
    artifacts = ArtifactRepository((AtomicMemory,))
    publisher = AtomicMemoryProjectionPublisher(
        index,
        embedding_model=embedding_model,
    )
    after = None
    rebuilt = removed = 0
    while True:
        async with database.transaction() as connection:
            batch = await _identity_batch(connection, after, batch_size)
        if not batch:
            break
        for scope_id, artifact_id in batch:
            async with database.transaction() as connection:
                before = await _locked_record(connection, artifacts, scope_id, artifact_id)
            prepared = (
                await publisher.prepare(before.artifact.content)
                if before.state.state is AtomicMemoryStateValue.ACTIVE
                else None
            )
            async with database.transaction() as connection:
                await artifacts.lock_heads(connection, scope_id, (before.ref,))
                current = await _locked_record(connection, artifacts, scope_id, artifact_id)
                if current.as_read() != before.as_read():
                    raise AtomicMemoryIndexError(
                        "rebuild-conflict", "Atomic Memory authority changed during projection preparation"
                    )
                if prepared is not None:
                    publisher.validate_prepared(prepared)
                    await publisher.publish(connection, scope_id, current, prepared)
                    rebuilt += 1
                else:
                    present = await connection.scalar(
                        select(index.table.c.artifact_id).where(
                            index.table.c.scope_id == scope_id, index.table.c.artifact_id == artifact_id
                        )
                    )
                    await publisher.remove(connection, scope_id, artifact_id)
                    removed += present is not None
            after = scope_id, artifact_id
    async with database.transaction() as connection:
        obsolete = int(
            await connection.scalar(select(func.count()).select_from(index.table).where(_obsolete_current(index))) or 0
        )
        await connection.execute(index.table.delete().where(_obsolete_current(index)))
        removed += obsolete
        await rebuild_atomic_memory_evidence(connection, index, batch_size=batch_size, sources=sources)
        report = await verify_atomic_memory_current(
            connection,
            index,
            batch_size=batch_size,
            sources=sources,
            require_evidence=True,
            require_evidence_projection=True,
        )
    return report.model_copy(
        update={
            "counts": {
                **report.counts,
                "rebuilt_rows": rebuilt,
                "removed_rows": removed,
                "embedding_calls": rebuilt if index.capabilities.vector else 0,
                "elapsed_ms": int((perf_counter() - started) * 1000),
            }
        }
    )


__all__ = [
    "AtomicMemoryProjectionRebuildReport",
    "rebuild_atomic_memory_current",
    "rebuild_atomic_memory_evidence",
    "rebuild_atomic_memory_projection",
    "verify_atomic_memory_current",
    "verify_atomic_memory_evidence",
]
