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

"""Read exact current inputs and publish historical vectors under Artifact head locks."""

from __future__ import annotations

import math
import struct
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal

from sqlalchemy import and_, column, select, table, text, tuple_, type_coerce
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import FromClause
from sqlalchemy.sql.selectable import TableClause
from sqlalchemy.types import NullType

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.atomic_memory import AtomicMemory
from powercontext.builtin.artifacts.memory.canonical import canonical_json
from powercontext.builtin.artifacts.search import analyze_text
from powercontext.builtin.artifacts.topic_memory import (
    TopicMemory,
    TopicMemoryChunk,
    TopicMemoryContent,
    TopicMemoryProjection,
)
from powercontext.builtin.artifacts.topic_memory.chunking import chunks_cover_detail
from powercontext.builtin.persistence.artifact_governance import decode_artifact_governance
from powercontext.builtin.persistence.atomic_memory import _atomic_state
from powercontext.builtin.persistence.atomic_memory_index import (
    AtomicMemoryIndex,
    RelationalAtomicMemoryIndex,
    atomic_memory_embedding_input,
    atomic_memory_embedding_input_hash,
    atomic_memory_profile_fingerprint,
    load_atomic_memory_tags_many,
    load_verification_tags,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_HEADS_TABLE as HEADS,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACTS_TABLE as BODIES,
)
from powercontext.builtin.persistence.tables import (
    TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE as CHUNKS,
)
from powercontext.builtin.persistence.tables import (
    TOPIC_MEMORY_ACTIVE_TOPICS_TABLE as TOPICS,
)
from powercontext.builtin.persistence.topic_memory_index import (
    TopicMemoryIndex,
    topic_memory_embedding_profile_fingerprint,
)
from powercontext.builtin.persistence.vector_backfill import (
    BackfillCursor,
    SkipReason,
    VectorBackfillError,
    VectorFamily,
)
from powercontext.builtin.persistence.vector_backfill_lineage import BackfillArtifactRepository
from powercontext.builtin.runtime.atomic_memory_rebuild import _decode_record, _projection_differences


@dataclass(frozen=True)
class BackfillInput:
    scope_id: str
    ref: ArtifactRef
    generation: int
    input_hash: str
    texts: tuple[str, ...]
    complete: bool
    topic_projection: TopicMemoryProjection | None = None

    @property
    def cursor(self) -> BackfillCursor:
        return self.scope_id, self.ref.artifact_id


@dataclass(frozen=True)
class BackfillPage:
    identities: tuple[BackfillCursor, ...]
    pending: tuple[BackfillInput, ...]
    ineligible: frozenset[BackfillCursor]


_SQL_WINDOW = 400  # At most 800 binds for Scope/Artifact keys, plus a continuation.
_ATOMIC_VECTOR_FIELDS = ("embedding", "embedding_input_hash", "profile_fingerprint")
_ATOMIC_MIRROR_FIELDS = ("scope_id", "artifact_id", "revision", "state_version", "kind", "text")
_ATOMIC_HELPER = table(
    "pc_atomic_memory_current_vec", *(column(name) for name in ("identity", *_ATOMIC_MIRROR_FIELDS, "embedding"))
)
_TOPIC_HELPERS = (
    table("pc_topic_memory_topic_vec", column("rowid"), column("scope_id"), column("embedding")),
    table("pc_topic_memory_chunk_vec", column("rowid"), column("scope_id"), column("embedding")),
)


def _atomic_vector_identity(scope_id: str, artifact_id: str) -> str:
    return "i" + scope_id.encode().hex() + "x" + artifact_id.encode().hex()


def _head_ref(head: RowMapping) -> ArtifactRef:
    return ArtifactRef(family=head["family"], artifact_id=head["artifact_id"], revision=head["revision"])


async def _sqlite_vectors(
    connection: AsyncConnection,
    helper: TableClause,
    ids: Sequence[str | int],
) -> dict[Any, RowMapping]:
    """Batch vec0 point lookups. An IN predicate cannot use this virtual-table index."""
    key = next(iter(helper.c)).name
    fields = ", ".join(f"v.{field.name}" for field in helper.c)
    results = {}
    for offset in range(0, len(ids), _SQL_WINDOW):
        batch = ids[offset : offset + _SQL_WINDOW]
        params = {f"id{i}": value for i, value in enumerate(batch)}
        placeholders = ", ".join(f"(:{name})" for name in params)
        # Table/column identifiers are internal constants and all values are bound.
        statement = text(
            f"WITH wanted(id) AS (VALUES {placeholders}) SELECT {fields} "  # noqa: S608
            f"FROM wanted CROSS JOIN {helper.name} AS v WHERE v.{key} = wanted.id"
        )
        for row in (await connection.execute(statement, params)).mappings():
            results[row[key]] = row
    return results


async def _projection_rows(
    connection: AsyncConnection,
    projection: FromClause,
    keys: Sequence[BackfillCursor],
    *,
    for_update: bool,
    children: bool = False,
) -> dict[BackfillCursor, list[RowMapping]]:
    """Fetch projection rows by exact key, keyset-paging the unbounded child tables."""
    c = projection.c
    # Native VECTOR's result processor can throw while materializing a page.
    # Keep raw values until the owning head reaches vector validation.
    fields = [type_coerce(field, NullType()).label("embedding") if field.name == "embedding" else field for field in c]
    identity = (c.scope_id, c.artifact_id)
    rows: dict[BackfillCursor, list[RowMapping]] = {}
    for offset in range(0, len(keys), _SQL_WINDOW):
        window_keys = keys[offset : offset + _SQL_WINDOW]
        if for_update:
            # A locked slice belongs to one Scope. Use its exact index keys,
            # including when completed or deleted heads leave holes in the slice.
            statement = (
                select(*fields)
                .where(c.scope_id == window_keys[0][0], c.artifact_id.in_([key[1] for key in window_keys]))
                .with_for_update()
            )
        else:
            statement = select(*fields).where(tuple_(*identity).in_(window_keys))
        if not children:
            for row in (await connection.execute(statement)).mappings():
                rows.setdefault((row["scope_id"], row["artifact_id"]), []).append(row)
            continue
        order = (*identity, c.chunk_ordinal)
        statement = statement.order_by(*order).limit(_SQL_WINDOW)
        window = statement
        while True:
            batch = (await connection.execute(window)).mappings().all()
            for row in batch:
                rows.setdefault((row["scope_id"], row["artifact_id"]), []).append(row)
            if len(batch) < _SQL_WINDOW:
                break
            last = batch[-1]
            window = statement.where(tuple_(*order) > (last["scope_id"], last["artifact_id"], last["chunk_ordinal"]))
    return rows


def _vector_decoder(connection: AsyncConnection, projection: FromClause) -> Callable[[Any], Any] | None:
    if connection.dialect.name == "sqlite":
        return None
    return projection.c.embedding.type.dialect_impl(connection.dialect).result_processor(connection.dialect, None)


def validate_stored_vector(value, profile) -> tuple[float, ...]:
    """Validate stored values without silently normalizing corrupted projections."""
    if isinstance(value, bytes):
        if len(value) != profile.dimension * 4:
            raise VectorBackfillError("vector_dimension_mismatch")
        values = struct.unpack(f"<{profile.dimension}f", value)
    else:
        values = tuple(value)
    if len(values) != profile.dimension or any(not math.isfinite(x) for x in values):
        raise VectorBackfillError("invalid_vector_values")
    if profile.normalization == "unit" and not math.isclose(sum(x * x for x in values), 1.0, abs_tol=1e-4):
        raise VectorBackfillError("invalid_vector_normalization")
    return values


class BackfillProjections:
    def __init__(self, atomic: AtomicMemoryIndex, topic_vector: TopicMemoryIndex) -> None:
        if not isinstance(atomic, RelationalAtomicMemoryIndex):
            raise VectorBackfillError("unsupported_atomic_index")
        self.atomic = atomic
        self.topic = topic_vector
        self.artifacts = BackfillArtifactRepository((AtomicMemory, TopicMemory))
        profile = atomic.capabilities.embedding_profile
        if profile is None or topic_vector.capabilities.embedding_profile != profile:
            raise VectorBackfillError("embedding_profile_mismatch")
        self.profile = profile
        self.fingerprints = {
            "atomic-memory": atomic_memory_profile_fingerprint(self.profile),
            "topic-memory": topic_memory_embedding_profile_fingerprint(self.profile),
        }

    @property
    def _topic_vector_tables(self) -> tuple[FromClause, FromClause]:
        return (
            next(t for t in self.topic.tables if t.name == "pc_topic_memory_vector_topics"),
            next(t for t in self.topic.tables if t.name == "pc_topic_memory_vector_chunks"),
        )

    @staticmethod
    def _head_query(family: VectorFamily, *, for_update: bool):
        eligible = and_(HEADS.c.lifecycle_state == "active", HEADS.c.merged_into_id.is_(None))
        body_fields = (BODIES.c.content,)
        if family == "topic-memory":
            body_fields += (
                BODIES.c.created_at if for_update else type_coerce(BODIES.c.created_at, NullType()).label("created_at"),
                BODIES.c.created_by,
                BODIES.c.restored_from_revision,
                BODIES.c.rollback_reason,
            )
        statement = (
            select(
                HEADS.c.scope_id,
                HEADS.c.family,
                HEADS.c.artifact_id,
                HEADS.c.revision,
                HEADS.c.lifecycle_state,
                HEADS.c.replacement_artifact_id,
                HEADS.c.merged_into_id,
                HEADS.c.governance_generation,
                *body_fields,
            )
            .outerjoin(
                BODIES,
                and_(
                    eligible,
                    *(HEADS.c[name] == BODIES.c[name] for name in ("scope_id", "family", "artifact_id", "revision")),
                ),
            )
            .where(HEADS.c.family == family)
        )
        return statement.with_for_update() if for_update else statement

    async def read_page(
        self,
        connection: AsyncConnection,
        family: VectorFamily,
        after: BackfillCursor | None,
        limit: int,
        *,
        phase: Literal["startup", "scan", "verify"] = "verify",
    ) -> BackfillPage:
        """Read one authority page and return its scan keys and incomplete inputs in head order."""
        statement = self._head_query(family, for_update=False)
        if after is not None:
            statement = statement.where(tuple_(HEADS.c.scope_id, HEADS.c.artifact_id) > after)
        heads = (
            (await connection.execute(statement.order_by(HEADS.c.scope_id, HEADS.c.artifact_id).limit(limit)))
            .mappings()
            .all()
        )
        identities = tuple((head["scope_id"], head["artifact_id"]) for head in heads)
        active, keys = self._active(heads)
        if not active:
            return BackfillPage(identities, (), frozenset(identities))
        items = (
            self._atomic_page(connection, active, keys, for_update=False)
            if family == "atomic-memory"
            else self._topic_page(connection, active, keys, for_update=False, verify_lineage=phase != "scan")
        )
        pending = []
        async with aclosing(items) as inputs:
            async for item in inputs:
                if not item.complete:
                    pending.append(item)
                    if phase == "startup":
                        break
        return BackfillPage(identities, tuple(pending), frozenset(identities).difference(keys))

    @staticmethod
    def _active(heads: Sequence[RowMapping]):
        active = tuple(head for head in heads if head["lifecycle_state"] == "active" and head["merged_into_id"] is None)
        return active, tuple((head["scope_id"], head["artifact_id"]) for head in active)

    async def read_locked(
        self, connection: AsyncConnection, family: VectorFamily, scope_id: str, artifact_ids: Sequence[str]
    ) -> dict[BackfillCursor, BackfillInput]:
        """Revalidate only the locked slice using current reads, never the scan snapshot."""
        query = self._head_query(family, for_update=True).where(HEADS.c.scope_id == scope_id)
        items = self._atomic_page if family == "atomic-memory" else self._topic_page
        current = {}
        for offset in range(0, len(artifact_ids), _SQL_WINDOW):
            statement = query.where(HEADS.c.artifact_id.in_(artifact_ids[offset : offset + _SQL_WINDOW]))
            heads = (await connection.execute(statement.order_by(HEADS.c.artifact_id))).mappings().all()
            active, keys = self._active(heads)
            if active:
                async for item in items(connection, active, keys, for_update=True):
                    current[item.cursor] = item
        return current

    async def _atomic_page(
        self,
        connection: AsyncConnection,
        heads: Sequence[RowMapping],
        keys: Sequence[BackfillCursor],
        *,
        for_update: bool,
    ) -> AsyncGenerator[BackfillInput, None]:
        projections = await _projection_rows(connection, self.atomic.table, keys, for_update=for_update)
        if for_update:
            scope_id = keys[0][0]
            by_id = await load_atomic_memory_tags_many(connection, scope_id, [key[1] for key in keys], for_update=True)
            tags = {(scope_id, artifact_id): values for artifact_id, values in by_id.items()}
        else:
            # A scan page can contain 1,000 distinct Scopes.
            tags = {}
            for offset in range(0, len(keys), _SQL_WINDOW):
                tags.update(await load_verification_tags(connection, keys[offset : offset + _SQL_WINDOW]))
        mirrors = None
        if connection.dialect.name == "sqlite":
            mirrors = await _sqlite_vectors(
                connection,
                _ATOMIC_HELPER,
                tuple(
                    _atomic_vector_identity(*key)
                    for key, (row,) in projections.items()
                    if all(row[name] is not None for name in _ATOMIC_VECTOR_FIELDS)
                ),
            )
        decode = _vector_decoder(connection, self.atomic.table)
        for head, key in zip(heads, keys, strict=True):
            ref = _head_ref(head)
            record = _decode_record(self.artifacts, head, _atomic_state(decode_artifact_governance(head)))
            rows = projections.pop(key, ())
            yield self._atomic_input(
                connection,
                key[0],
                ref,
                head["governance_generation"],
                record,
                rows[0] if rows else None,
                tags=tags[key],
                mirrors=mirrors,
                decode=decode,
            )

    async def _topic_page(
        self,
        connection: AsyncConnection,
        heads: Sequence[RowMapping],
        keys: Sequence[BackfillCursor],
        *,
        for_update: bool,
        verify_lineage: bool = False,
    ) -> AsyncGenerator[BackfillInput, None]:
        # Only readiness checks need the full Artifact returned by public search.
        # Model input and its locked recheck depend on the body and saved chunks.
        artifacts = await self.artifacts.decode_head_page(connection, heads) if verify_lineage else None
        topics = await _projection_rows(connection, TOPICS, keys, for_update=for_update)
        chunks = await _projection_rows(connection, CHUNKS, keys, children=True, for_update=for_update)
        vector_tables = self._topic_vector_tables
        vectors = (
            await _projection_rows(connection, vector_tables[0], keys, for_update=for_update),
            await _projection_rows(connection, vector_tables[1], keys, children=True, for_update=for_update),
        )
        mirrors: list[dict[Any, RowMapping] | None] = [None, None]
        if connection.dialect.name == "sqlite":
            mirrors = [
                await _sqlite_vectors(
                    connection, helper, tuple(row["vector_id"] for group in groups.values() for row in group)
                )
                for helper, groups in zip(_TOPIC_HELPERS, vectors, strict=True)
            ]
        decoders = tuple(_vector_decoder(connection, vector_table) for vector_table in vector_tables)
        for head, key in zip(heads, keys, strict=True):
            ref = _head_ref(head)
            content = next(artifacts).content if artifacts is not None else self.artifacts.decode_input_content(head)
            active = topics.pop(key, ())
            projection = self._topic_projection(content, ref, active[0] if active else None, chunks.pop(key, ()))
            complete = True
            for groups, mirror, decode, expected in zip(
                vectors,
                mirrors,
                decoders,
                ({None}, {c.ordinal for c in projection.chunks}),
                strict=True,
            ):
                present = self._check_topic_vectors(
                    connection,
                    key[0],
                    ref,
                    groups.pop(key, ()),
                    expected,
                    mirrors=mirror,
                    decode=decode,
                )
                complete = complete and present
            yield self._topic_input(key[0], ref, head["governance_generation"], projection, complete)

    def _atomic_input(
        self,
        connection,
        scope_id,
        ref,
        generation,
        record,
        row,
        *,
        tags,
        mirrors,
        decode,
    ):
        if row is None:
            raise VectorBackfillError("missing_atomic_projection")
        differences = set(_projection_differences(connection, self.atomic, record, row, tags=tags))
        missing = all(row[name] is None for name in _ATOMIC_VECTOR_FIELDS)
        if missing:
            differences.difference_update(_ATOMIC_VECTOR_FIELDS)
        if differences:
            raise VectorBackfillError("atomic_projection_mismatch")
        if not missing:
            raw = row["embedding"]
            values = validate_stored_vector(raw if decode is None else decode(raw), self.profile)
            if connection.dialect.name == "sqlite":
                identity = _atomic_vector_identity(scope_id, ref.artifact_id)
                mirrored = mirrors.pop(identity, None)
                if (
                    mirrored is None
                    or any(mirrored[name] != row[name] for name in _ATOMIC_MIRROR_FIELDS)
                    or validate_stored_vector(mirrored["embedding"], self.profile) != values
                ):
                    raise VectorBackfillError("atomic_vector_helper_mismatch")
        content = record.artifact.content
        return BackfillInput(
            scope_id,
            ref,
            generation,
            atomic_memory_embedding_input_hash(content.kind, content.text),
            (atomic_memory_embedding_input(content.kind, content.text),),
            not missing,
        )

    @staticmethod
    def _topic_projection(content, ref, active, rows) -> TopicMemoryProjection:
        if not isinstance(content, TopicMemoryContent):
            raise VectorBackfillError("invalid_topic_content")
        if active is None or active["revision"] != ref.revision or any(row["revision"] != ref.revision for row in rows):
            raise VectorBackfillError("topic_projection_mismatch")
        if active["title"] != content.title or active["summary"] != content.summary:
            raise VectorBackfillError("topic_projection_mismatch")
        projection = TopicMemoryProjection(
            content=content,
            chunks=tuple(
                TopicMemoryChunk(
                    ordinal=row["chunk_ordinal"],
                    start_offset=row["start_offset"],
                    end_offset=row["end_offset"],
                    text=row["chunk_text"],
                    policy_version=row["policy_version"],
                )
                for row in rows
            ),
            topic_searchable_text=analyze_text(f"{content.title}\n{content.summary}"),
        )
        if not chunks_cover_detail(content.detail, ((c.start_offset, c.end_offset) for c in projection.chunks)):
            raise VectorBackfillError("incomplete_topic_chunks")
        return projection

    @staticmethod
    def _topic_input(scope_id, ref, generation, projection, complete) -> BackfillInput:
        content = projection.content
        texts = (f"{content.title}\n{content.summary}", *(chunk.text for chunk in projection.chunks))
        return BackfillInput(
            scope_id,
            ref,
            generation,
            sha256(canonical_json(projection.model_dump(mode="json"))).hexdigest(),
            texts,
            complete,
            projection,
        )

    def _check_topic_vectors(self, connection, scope_id, ref, rows, expected, *, mirrors, decode) -> bool:
        actual = {row.get("chunk_ordinal") for row in rows}
        if not actual <= expected:
            raise VectorBackfillError("extra_topic_vector")
        for row in rows:
            if row["revision"] != ref.revision or row["profile_fingerprint"] != self.fingerprints["topic-memory"]:
                raise VectorBackfillError("topic_vector_revision_mismatch")
            if connection.dialect.name == "sqlite":
                vector_id = row["vector_id"]
                value = mirrors.pop(vector_id, None)
                if value is None or value["scope_id"] != scope_id:
                    raise VectorBackfillError("topic_vector_helper_mismatch")
                validate_stored_vector(value["embedding"], self.profile)
            else:
                raw = row["embedding"]
                validate_stored_vector(raw if decode is None else decode(raw), self.profile)
        return actual == expected

    async def verify_membership(self, connection, family: VectorFamily) -> None:
        """Reject extra helper/mapping rows instead of declaring a partial index complete."""
        from sqlalchemy import exists

        if family == "atomic-memory":
            await self._verify_atomic_membership(connection)
            return
        for mapping in self.topic.tables:
            if mapping.name not in {"pc_topic_memory_vector_topics", "pc_topic_memory_vector_chunks"}:
                continue
            expected = CHUNKS if "chunk_ordinal" in mapping.c else TOPICS
            predicate = [mapping.c[name] == expected.c[name] for name in ("scope_id", "artifact_id", "revision")]
            if expected is CHUNKS:
                predicate.append(mapping.c.chunk_ordinal == CHUNKS.c.chunk_ordinal)
            orphan = ~exists(select(expected.c.artifact_id).where(*predicate))
            if await connection.scalar(select(mapping.c.vector_id).where(orphan).limit(1)) is not None:
                raise VectorBackfillError("orphan_topic_vector")
            if connection.dialect.name == "sqlite":
                name = "pc_topic_memory_chunk_vec" if expected is CHUNKS else "pc_topic_memory_topic_vec"
                helper = table(name, column("rowid"), column("scope_id"))
                extra = select(helper.c.rowid, helper.c.scope_id).except_(
                    select(mapping.c.vector_id, mapping.c.scope_id)
                )
                if (await connection.execute(extra.limit(1))).first() is not None:
                    raise VectorBackfillError("orphan_topic_vector_helper")

    async def _verify_atomic_membership(self, connection) -> None:
        from sqlalchemy import text

        from .atomic_memory_rebuild import _obsolete_current

        if (
            await connection.scalar(
                select(self.atomic.table.c.artifact_id).where(_obsolete_current(self.atomic)).limit(1)
            )
            is not None
        ):
            raise VectorBackfillError("orphan_atomic_projection")
        if connection.dialect.name == "sqlite":
            extra = await connection.execute(
                text(
                    "SELECT identity,scope_id,artifact_id,revision,state_version,kind,text,embedding "
                    "FROM pc_atomic_memory_current_vec EXCEPT "
                    "SELECT 'i'||lower(hex(scope_id))||'x'||lower(hex(artifact_id)),"
                    "scope_id,artifact_id,revision,state_version,kind,text,embedding "
                    "FROM pc_atomic_memory_current WHERE embedding IS NOT NULL LIMIT 1"
                )
            )
            if extra.first() is not None:
                raise VectorBackfillError("orphan_atomic_vector")

    async def publish_locked(
        self,
        connection: AsyncConnection,
        family: VectorFamily,
        scope_id: str,
        results: Sequence[tuple[BackfillInput, tuple[tuple[float, ...], ...]]],
    ) -> dict[BackfillCursor, SkipReason]:
        """Validate the entire slice before writing any vectors. The caller owns the head locks."""
        current = await self.read_locked(connection, family, scope_id, [item.ref.artifact_id for item, _ in results])
        skipped: dict[BackfillCursor, SkipReason] = {}
        atomic = []
        topics = []
        for original, vectors in results:
            item = current.get(original.cursor)
            if item is None:
                skipped[original.cursor] = "ineligible"
            elif item.ref != original.ref or item.generation != original.generation:
                skipped[original.cursor] = "changed"
            elif item.input_hash != original.input_hash:
                raise VectorBackfillError("backfill_input_changed")
            elif item.complete:
                skipped[original.cursor] = "complete"
            elif family == "atomic-memory":
                atomic.append((item.ref, vectors[0], item.input_hash))
            else:
                if item.topic_projection is None:
                    raise VectorBackfillError("missing_topic_projection")
                projection = item.topic_projection.model_copy(
                    update={
                        "topic_embedding": vectors[0],
                        "chunk_embeddings": vectors[1:],
                        "embedding_profile": self.profile,
                    }
                )
                topics.append((item.ref, projection))
        if atomic:
            await self.atomic.backfill_vectors(connection, scope_id, atomic)
        if topics:
            await self.topic.replace_many(connection, scope_id, topics)
        return skipped
