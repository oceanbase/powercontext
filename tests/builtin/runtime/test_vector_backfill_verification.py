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

"""Backfill verification preserves the single-head verdict while reading authority in pages."""

import asyncio
import sqlite3
import struct
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from shutil import copyfile
from typing import cast

import pytest
import sqlite_vec
from pydantic import ValidationError
from sqlalchemy import event, insert
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.atomic_memory.models import (
    AtomicMemory,
    AtomicMemoryContent,
    AtomicMemoryDraft,
    AtomicMemoryRecord,
    AtomicMemoryState,
)
from powercontext.builtin.artifacts.topic_memory import TopicMemoryChunk, TopicMemoryContent, TopicMemoryDraft
from powercontext.builtin.artifacts.topic_memory.chunking import prepare_topic_memory_projection
from powercontext.builtin.inference.models import EmbeddingResult
from powercontext.builtin.persistence.atomic_memory_index import AtomicMemoryIndexError, AtomicMemoryProjectionPublisher
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import (
    InvalidPublicationLineageError,
    InvalidStoredPayloadError,
    RepositoryNotFoundError,
)
from powercontext.builtin.persistence.oceanbase.atomic_memory_index import OceanBaseAtomicMemoryIndex
from powercontext.builtin.persistence.oceanbase.topic_memory_index import OceanBaseTopicMemoryVectorIndex
from powercontext.builtin.persistence.sqlite import SQLiteTopicMemoryFTSIndex, SQLiteTopicMemoryVectorIndex
from powercontext.builtin.persistence.sqlite.atomic_memory_index import SQLiteAtomicMemoryIndex
from powercontext.builtin.persistence.tables import ARTIFACT_TAGS_TABLE
from powercontext.builtin.persistence.topic_memory import TopicMemoryRepository
from powercontext.builtin.persistence.topic_memory_index import CompositeTopicMemoryIndex
from powercontext.builtin.persistence.vector_backfill import BackfillState, VectorBackfillError
from powercontext.builtin.runtime.vector_backfill import VectorBackfillManager
from powercontext.builtin.runtime.vector_backfill_config import VectorBackfillConfig
from powercontext.builtin.runtime.vector_backfill_projection import BackfillProjections
from powercontext.builtin.runtime.vector_readiness import VectorReadiness
from powercontext.sources import SourceSequenceLocator
from tests.builtin.runtime.test_vector_online_backfill import PROFILE, migrate

_VECTOR = (1.0, 0.0, 0.0)
_BLOB = struct.pack("<3f", *_VECTOR)
_ATOMIC = "atomic-memory"
_TOPIC = "topic-memory"
_A = "scope-a"
_B = "scope-b"
# SQLite's Atomic vec0 primary key encodes both parts of the persisted identity.
_ATOMIC_ID = "i" + _A.encode().hex() + "x" + b"a".hex()
_CLEAR_VECTOR = "embedding=NULL, embedding_input_hash=NULL, profile_fingerprint=NULL"


class _Embedding:
    profile = PROFILE

    async def embed(self, texts, /):
        return EmbeddingResult(vectors=(_VECTOR,) * len(texts))


@asynccontextmanager
async def _open(path, *, batch_size=20):
    # Don't rerun startup admission on corrupt copies. These tests exercise
    # the reader's verdict after startup has already admitted the database.
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")

    async def configure(driver):
        await driver.enable_load_extension(True)
        await driver.load_extension(sqlite_vec.loadable_path())
        await driver.enable_load_extension(False)
        await driver.execute("PRAGMA foreign_keys=ON")

    @event.listens_for(engine.sync_engine, "connect")
    def connect(adapter, _record):
        adapter.run_async(configure)

    database = AsyncDatabase.own(engine)
    try:
        projections = BackfillProjections(SQLiteAtomicMemoryIndex(PROFILE), SQLiteTopicMemoryVectorIndex(PROFILE))
        yield VectorBackfillManager(
            database,
            projections,
            _Embedding,
            VectorReadiness(enabled=True),
            config=VectorBackfillConfig(batch_size=batch_size),
        )
    finally:
        await database.close()


@contextmanager
def _edit(path):
    # Corruption is injected outside the supported writer (including broken FKs).
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.enable_load_extension(True)
        sqlite_vec.load(connection)
        connection.enable_load_extension(False)
        yield connection


async def _seed_atomic(connection, projections, scope, ids):
    publisher = AtomicMemoryProjectionPublisher(projections.atomic, embedding_model=_Embedding())
    content = AtomicMemoryContent(kind="fact", text=f"Historical fact in {scope}", description="Original description")
    draft = AtomicMemoryDraft(content=content)
    prepared = await publisher.prepare(content)
    artifacts = await projections.artifacts.create_many(connection, scope, [(key, draft, None) for key in ids])
    records = []
    for artifact in artifacts:
        assert isinstance(artifact, AtomicMemory)
        records.append((AtomicMemoryRecord(artifact=artifact, state=AtomicMemoryState()), prepared))
    # Use different tag values on equal Artifact IDs to verify Scope isolation.
    await connection.execute(
        insert(ARTIFACT_TAGS_TABLE),
        [
            {
                "scope_id": scope,
                "family": _ATOMIC,
                "artifact_id": ids[0],
                "target_type": "artifact",
                "target_id": ids[0],
                "tag_key_hash": sha256(tag.encode()).digest(),
                "tag_key": tag,
                "tag": tag,
                "assigned_at": datetime.now(UTC),
            }
            for tag in (scope, "first-tag")
        ],
    )
    await publisher.publish_many(connection, scope, records)
    return publisher, records


async def _seed_topics(connection, projections, scope, ids):
    repository = TopicMemoryRepository(
        artifacts=projections.artifacts,
        index=CompositeTopicMemoryIndex(SQLiteTopicMemoryFTSIndex(), projections.topic),
    )
    content = TopicMemoryContent(title="A Topic", summary=scope, detail="Saved topic details." * 30)
    draft = TopicMemoryDraft(content=content)
    projection = prepare_topic_memory_projection(content)
    vectors = projection.model_copy(
        update={
            "topic_embedding": _VECTOR,
            "chunk_embeddings": (_VECTOR,) * len(projection.chunks),
            "embedding_profile": PROFILE,
        }
    )
    await repository.publish_creates(connection, scope, [(key, draft, vectors) for key in ids])


@pytest.fixture(scope="module")
def baseline(tmp_path_factory):
    path = tmp_path_factory.mktemp("verification") / "baseline.db"
    migrate(path, PROFILE)
    with _edit(path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executemany(
            "INSERT INTO pc_scopes (scope_id,title,summary,scope_id_search,title_search,summary_search,version)"
            " VALUES (?, 'title', 'summary', ?, 'title', 'summary', 1)",
            [(_A, _A), (_B, _B)],
        )

    async def seed():
        async with _open(path) as manager, manager.database.transaction() as connection:
            for scope in (_A, _B):
                await _seed_atomic(connection, manager.projections, scope, ("a", "b", "c"))
                await _seed_topics(connection, manager.projections, scope, ("a", "b", "c"))

    asyncio.run(seed())
    return path


@pytest.fixture
def db(tmp_path, baseline):
    return copyfile(baseline, tmp_path / "verification.db")


async def _assert_error_parity(manager, family, expected_type, verdict):
    async with manager.database.transaction() as connection:
        # Take SQLite's writer lock directly. The normal no-op UPDATE would
        # reject deliberately broken foreign keys before the reader runs.
        await connection.exec_driver_sql("BEGIN IMMEDIATE")
        with pytest.raises(expected_type) as single:
            await manager.projections.read_locked(connection, family, _A, ("a",))
    async with manager.database.transaction(consistent_snapshot=True) as connection:
        with pytest.raises(expected_type) as page:
            await manager.projections.read_page(connection, family, None, 20)
    if isinstance(single.value, AtomicMemoryIndexError | VectorBackfillError):
        assert single.value.code == page.value.code == verdict
    else:
        assert verdict in str(single.value)
        assert verdict in str(page.value)


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("revision", 2),
        ("state_version", 12),
        ("kind", "different"),
        ("text", "different"),
        ("description", None),
        ("content_hash", "different"),
        ("projection_format", "different"),
        ("searchable_text", "different"),
        ("tag_keys", '["wrong-tag"]'),
        ("embedding_input_hash", "different"),
        ("profile_fingerprint", "different"),
        ("embedding", None),
        ("embedding_input_hash", None),
        ("profile_fingerprint", None),
        ("embedding", b"short"),
    ],
)
def test_atomic_projection_field_parity(db, column, value):
    with _edit(db) as connection:
        if value is None and column != "description":
            connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute(
            f"UPDATE pc_atomic_memory_current SET {column}=? WHERE scope_id=? AND artifact_id='a'",  # noqa: S608
            (value, _A),
        )

    async def verify():
        async with _open(db) as manager:
            await _assert_error_parity(manager, _ATOMIC, VectorBackfillError, "atomic_projection_mismatch")

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("sql", "error", "verdict"),
    [
        (
            "DELETE FROM pc_artifacts WHERE family='atomic-memory' AND scope_id=? AND artifact_id='a'",
            AtomicMemoryIndexError,
            "authority-content",
        ),
        (
            "UPDATE pc_artifacts SET content=x'7b7d' WHERE family='atomic-memory' AND scope_id=? AND artifact_id='a'",
            InvalidStoredPayloadError,
            "payload does not match the model",
        ),
        (
            "DELETE FROM pc_atomic_memory_current WHERE scope_id=? AND artifact_id='a'",
            VectorBackfillError,
            "missing_atomic_projection",
        ),
        (
            "DELETE FROM pc_atomic_memory_current_vec WHERE identity=?",
            VectorBackfillError,
            "atomic_vector_helper_mismatch",
        ),
    ],
)
def test_atomic_authority_and_missing_projection_parity(db, sql, error, verdict):
    with _edit(db) as connection:
        connection.execute(sql, (_ATOMIC_ID if "current_vec" in sql else _A,))

    async def verify():
        async with _open(db) as manager:
            await _assert_error_parity(manager, _ATOMIC, error, verdict)

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("target", "value", "verdict"),
    [
        ("current", (float("nan"), 0.0, 0.0), "invalid_vector_values"),
        ("current", (0.0, 0.0, 0.0), "invalid_vector_normalization"),
        ("helper", (0.0, 1.0, 0.0), "atomic_vector_helper_mismatch"),
        ("helper", (0.0, 0.0, 0.0), "invalid_vector_normalization"),
        ("helper", (1.0, 0.0), "vector_dimension_mismatch"),
    ],
)
def test_atomic_vector_parity(db, target, value, verdict):
    blob = struct.pack(f"<{len(value)}f", *value)
    with _edit(db) as connection:
        if target == "current":
            connection.execute(
                "UPDATE pc_atomic_memory_current SET embedding=? WHERE scope_id=? AND artifact_id='a'", (blob, _A)
            )
        elif len(value) != PROFILE.dimension:
            # vec0 rejects a wrong-size write. Simulate a helper with a wrong physical dimension.
            connection.execute("DROP TABLE pc_atomic_memory_current_vec")
            connection.execute(
                "CREATE VIRTUAL TABLE pc_atomic_memory_current_vec USING vec0(identity TEXT PRIMARY KEY,"
                "scope_id TEXT PARTITION KEY, kind TEXT, embedding float[2], +artifact_id TEXT,"
                "+revision INTEGER, +state_version INTEGER, +text TEXT)"
            )
            connection.execute(
                "INSERT INTO pc_atomic_memory_current_vec (identity,scope_id,artifact_id,revision,"
                "state_version,kind,text,embedding) SELECT ?,scope_id,artifact_id,revision,state_version,kind,text,?"
                " FROM pc_atomic_memory_current WHERE scope_id=? AND artifact_id='a'",
                (_ATOMIC_ID, blob, _A),
            )
        else:
            connection.execute(
                "UPDATE pc_atomic_memory_current_vec SET embedding=? WHERE identity=?", (blob, _ATOMIC_ID)
            )

    async def verify():
        async with _open(db) as manager:
            await _assert_error_parity(manager, _ATOMIC, VectorBackfillError, verdict)

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("sql", "error", "verdict"),
    [
        (
            "DELETE FROM pc_artifacts WHERE family='topic-memory' AND scope_id=? AND artifact_id='a'",
            RepositoryNotFoundError,
            "was not found",
        ),
        (
            "UPDATE pc_artifacts SET content=x'7b7d' WHERE family='topic-memory' AND scope_id=? AND artifact_id='a'",
            InvalidStoredPayloadError,
            "payload does not match the model",
        ),
        (
            "DELETE FROM pc_topic_memory_active_topics WHERE scope_id=? AND artifact_id='a'",
            VectorBackfillError,
            "topic_projection_mismatch",
        ),
        (
            "UPDATE pc_topic_memory_active_topics SET revision=2 WHERE scope_id=? AND artifact_id='a'",
            VectorBackfillError,
            "topic_projection_mismatch",
        ),
        (
            "UPDATE pc_topic_memory_active_topics SET title='wrong' WHERE scope_id=? AND artifact_id='a'",
            VectorBackfillError,
            "topic_projection_mismatch",
        ),
        (
            "UPDATE pc_topic_memory_active_topics SET summary='wrong' WHERE scope_id=? AND artifact_id='a'",
            VectorBackfillError,
            "topic_projection_mismatch",
        ),
        (
            "UPDATE pc_topic_memory_active_chunks SET revision=2 WHERE scope_id=? AND artifact_id='a'",
            VectorBackfillError,
            "topic_projection_mismatch",
        ),
        (
            "UPDATE pc_topic_memory_active_chunks SET chunk_text='wrong' WHERE scope_id=? AND artifact_id='a'",
            ValidationError,
            "must match its detail offsets",
        ),
        (
            "UPDATE pc_topic_memory_active_chunks SET chunk_text=substr(chunk_text,1,10), end_offset=10"
            " WHERE scope_id=? AND artifact_id='a'",
            VectorBackfillError,
            "incomplete_topic_chunks",
        ),
        (
            "UPDATE pc_topic_memory_vector_topics SET revision=2 WHERE scope_id=? AND artifact_id='a'",
            VectorBackfillError,
            "topic_vector_revision_mismatch",
        ),
        (
            "UPDATE pc_topic_memory_vector_chunks SET profile_fingerprint='wrong' WHERE scope_id=? AND artifact_id='a'",
            VectorBackfillError,
            "topic_vector_revision_mismatch",
        ),
        (
            "UPDATE pc_topic_memory_vector_chunks SET chunk_ordinal=999, revision=2 WHERE scope_id=? AND artifact_id='a'",
            VectorBackfillError,
            "extra_topic_vector",
        ),
    ],
)
def test_topic_projection_parity(db, sql, error, verdict):
    with _edit(db) as connection:
        connection.execute(sql, (_A,))

    async def verify():
        async with _open(db) as manager:
            await _assert_error_parity(manager, _TOPIC, error, verdict)

    asyncio.run(verify())


@pytest.mark.parametrize("kind", ["topic", "chunk"])
@pytest.mark.parametrize(
    ("corruption", "verdict"),
    [
        ("missing", "topic_vector_helper_mismatch"),
        ("scope", "topic_vector_helper_mismatch"),
        ("nonfinite", "invalid_vector_values"),
        ("nonunit", "invalid_vector_normalization"),
        ("dimension", "vector_dimension_mismatch"),
    ],
)
def test_topic_vec0_helper_parity(db, kind, corruption, verdict):
    table = f"pc_topic_memory_{kind}_vec"
    with _edit(db) as connection:
        vector_id = connection.execute(
            f"SELECT vector_id FROM pc_topic_memory_vector_{kind}s "  # noqa: S608
            "WHERE scope_id=? AND artifact_id='a'",
            (_A,),
        ).fetchone()[0]
        if corruption == "dimension":
            connection.execute(f"DROP TABLE {table}")
            connection.execute(
                f"CREATE VIRTUAL TABLE {table} USING vec0(scope_id TEXT PARTITION KEY, embedding float[2])"
            )
            connection.execute(
                f"INSERT INTO {table} (rowid,scope_id,embedding) VALUES (?,?,?)",  # noqa: S608
                (vector_id, _A, struct.pack("<2f", 1, 0)),
            )
        elif corruption in {"missing", "scope"}:
            connection.execute(f"DELETE FROM {table} WHERE rowid=?", (vector_id,))  # noqa: S608
            if corruption == "scope":
                connection.execute(
                    f"INSERT INTO {table} (rowid,scope_id,embedding) VALUES (?,?,?)",  # noqa: S608
                    (vector_id, _B, _BLOB),
                )
        else:
            blob = struct.pack("<3f", float("inf") if corruption == "nonfinite" else 0, 0, 0)
            connection.execute(f"UPDATE {table} SET embedding=? WHERE rowid=?", (blob, vector_id))  # noqa: S608

    async def verify():
        async with _open(db) as manager:
            await _assert_error_parity(manager, _TOPIC, VectorBackfillError, verdict)

    asyncio.run(verify())


def _publication(connection, target_scope, target_id, source_scope, source_id, digest="f" * 64):
    connection.execute(
        "INSERT INTO pc_artifact_publications VALUES (?,'topic-memory',?,1,?,'topic-memory',?,1,?,?)",
        (target_scope, target_id, source_scope, source_id, digest, target_id),
    )


def _source_locator(connection, artifact_id, payload):
    connection.execute(
        "INSERT INTO pc_artifact_lineage_sources VALUES (?,'topic-memory',?,1,0,'fixture','source-a')",
        (_A, artifact_id),
    )
    connection.execute(
        "INSERT INTO pc_artifact_source_locators VALUES (?,'topic-memory',?,1,0,?)",
        (_A, artifact_id, payload),
    )


@pytest.mark.parametrize(
    ("case", "error", "verdict"),
    [
        ("locator", InvalidStoredPayloadError, "payload does not match the model"),
        ("cycle", InvalidPublicationLineageError, "cycle"),
        ("digest", InvalidPublicationLineageError, "digest"),
    ],
)
def test_topic_lineage_errors_match_single_artifact_get(db, case, error, verdict):
    with _edit(db) as connection:
        if case == "locator":
            _source_locator(connection, "a", b'{"kind":"sequence","sequence":-1}')
        else:
            _publication(connection, _A, "a", "archive", "middle")
            if case == "cycle":
                _publication(connection, "archive", "middle", _A, "a")
            else:
                _publication(connection, "archive", "middle", "archive", "origin", "d" * 64)

    async def verify():
        async with _open(db) as manager:
            with pytest.raises(error) as startup:
                await manager.prepare()
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                with pytest.raises(error) as final:
                    await manager._verify(connection, _TOPIC)
                with pytest.raises(error) as single:
                    await manager.projections.artifacts.get(
                        connection, _A, ArtifactRef(family=_TOPIC, artifact_id="a", revision=1)
                    )
            for caught in (startup, final, single):
                if isinstance(caught.value, InvalidPublicationLineageError):
                    assert caught.value.issue == verdict
                else:
                    assert verdict in str(caught.value)

    asyncio.run(verify())


def test_topic_lineage_page_preserves_order_and_exact_provenance(db):
    with _edit(db) as connection:
        _source_locator(connection, "a", b'{"kind":"sequence","sequence":5}')
        connection.execute(
            "INSERT INTO pc_artifact_lineage_artifacts VALUES (?,'topic-memory','a',1,0,'atomic-memory','b',1,0)", (_A,)
        )
        _publication(connection, _A, "a", _B, "a")
        _publication(connection, _B, "a", "archive", "origin")
        connection.execute(
            "UPDATE pc_artifacts SET created_at='2026-01-02 03:04:05' WHERE scope_id=? AND family='topic-memory'", (_A,)
        )

    async def verify():
        async with _open(db) as manager, manager.database.transaction(consistent_snapshot=True) as connection:
            repository = manager.projections.artifacts
            heads = await connection.exec_driver_sql(
                "SELECT * FROM pc_artifacts WHERE family=? AND scope_id=? AND artifact_id='a'", (_TOPIC, _A)
            )
            (single,) = await repository.decode_head_page(connection, heads.mappings().all())
            locator = single.lineage.sources[0].locator
            assert isinstance(locator, SourceSequenceLocator) and locator.sequence == 5
            assert single.lineage.artifacts == (ArtifactRef(family=_ATOMIC, artifact_id="b", revision=1),)
            source = single.lineage.publication_source
            assert source is not None and source.scope_id == "archive" and source.artifact.artifact_id == "origin"

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("family", "sql", "code"),
    [
        (
            _ATOMIC,
            "DELETE FROM pc_artifact_heads WHERE scope_id='scope-a' AND family='atomic-memory' AND artifact_id='a'",
            "orphan_atomic_projection",
        ),
        (
            _ATOMIC,
            "INSERT INTO pc_atomic_memory_current_vec (identity,scope_id,artifact_id,revision,state_version,kind,text,embedding)"
            " SELECT 'orphan',scope_id,'orphan',revision,state_version,kind,text,embedding"
            " FROM pc_atomic_memory_current WHERE scope_id='scope-a' AND artifact_id='a'",
            "orphan_atomic_vector",
        ),
        (
            _TOPIC,
            "INSERT INTO pc_topic_memory_vector_topics (scope_id,artifact_id,revision,profile_fingerprint)"
            " SELECT scope_id,'orphan',revision,profile_fingerprint FROM pc_topic_memory_vector_topics LIMIT 1",
            "orphan_topic_vector",
        ),
        (
            _TOPIC,
            "INSERT INTO pc_topic_memory_chunk_vec (rowid,scope_id,embedding)"
            " SELECT 9000,scope_id,embedding FROM pc_topic_memory_chunk_vec LIMIT 1",
            "orphan_topic_vector_helper",
        ),
    ],
)
def test_final_verification_checks_membership(db, family, sql, code):
    with _edit(db) as connection:
        connection.execute(sql)

    async def verify():
        async with _open(db) as manager, manager.database.transaction(consistent_snapshot=True) as connection:
            page = await manager.projections.read_page(connection, family, None, 20)
            assert page.identities and not page.pending
            with pytest.raises(VectorBackfillError, match=code):
                await manager._verify(connection, family)

    asyncio.run(verify())


def _clear_vector(connection, family, scope, key):
    if family == _ATOMIC:
        connection.execute(
            f"UPDATE pc_atomic_memory_current SET {_CLEAR_VECTOR} WHERE scope_id=? AND artifact_id=?",  # noqa: S608
            (scope, key),
        )
    else:
        connection.execute(
            "DELETE FROM pc_topic_memory_topic_vec WHERE rowid=("
            "SELECT vector_id FROM pc_topic_memory_vector_topics WHERE scope_id=? AND artifact_id=?)",
            (scope, key),
        )
        connection.execute("DELETE FROM pc_topic_memory_vector_topics WHERE scope_id=? AND artifact_id=?", (scope, key))


def test_read_batch_advances_across_scopes_inactive_merged_and_complete_heads(db):
    with _edit(db) as connection:
        _clear_vector(connection, _ATOMIC, _A, "a")
        _clear_vector(connection, _ATOMIC, _B, "a")
        connection.execute(
            "UPDATE pc_artifact_heads SET lifecycle_state='deprecated' WHERE scope_id=? AND family=? AND artifact_id='b'",
            (_A, _ATOMIC),
        )
        connection.execute(
            "UPDATE pc_artifact_heads SET lifecycle_state='deprecated', merged_into_id='a'"
            " WHERE scope_id=? AND family=? AND artifact_id='b'",
            (_B, _ATOMIC),
        )
        # Split across the Scope border even though the next complete ID sorts
        # before the prior Scope's final ID.
        connection.execute("DELETE FROM pc_artifacts WHERE family=? AND artifact_id='b'", (_ATOMIC,))

    async def verify():
        async with _open(db, batch_size=4) as manager:
            state = BackfillState(
                family=_ATOMIC, profile_fingerprint=manager.projections.fingerprints[_ATOMIC], status="running"
            )
            batches = [batch async for batch in manager._scan(state)]
            assert [key for batch in batches for key in batch.identities] == [
                (scope, key) for scope in (_A, _B) for key in ("a", "b", "c")
            ]
            assert all(len({scope for scope, _ in batch.identities}) == 1 for batch in batches)
            assert [item.cursor for batch in batches for item in batch.inputs] == [(_A, "a"), (_B, "a")]
            async with manager.database.transaction() as connection:
                for batch in batches:
                    scope = batch.identities[0][0]
                    refs = [item.ref for item in batch.inputs]
                    await manager.projections.artifacts.lock_heads(connection, scope, refs)
                    locked = await manager.projections.read_locked(
                        connection, _ATOMIC, scope, [ref.artifact_id for ref in refs]
                    )
                    assert locked == {item.cursor: item for item in batch.inputs}
                terminal = await manager.projections.read_page(connection, _ATOMIC, (_B, "c"), 4)
                assert terminal.identities == terminal.pending == ()

    asyncio.run(verify())


@pytest.mark.parametrize("family", [_ATOMIC, _TOPIC])
@pytest.mark.parametrize("first_missing", ["a", "b"])
def test_prepare_stops_at_missing_head_but_final_verify_checks_later_corruption(db, family, first_missing):
    with _edit(db) as connection:
        _clear_vector(connection, family, _A, first_missing)
        # Later on the same *batched* page as b; bad lineage must not be decoded eagerly.
        if family == _TOPIC:
            _publication(connection, _A, "c", "archive", "middle")
            _publication(connection, "archive", "middle", _A, "c")
        else:
            connection.execute(
                "UPDATE pc_artifacts SET content=x'7b7d' WHERE family=? AND scope_id=? AND artifact_id='c'",
                (family, _A),
            )

    async def verify():
        async with _open(db, batch_size=1) as manager:
            await manager.prepare()
            assert manager._states[family].status == "running"
            assert manager._states[_TOPIC if family == _ATOMIC else _ATOMIC].status == "completed"
            expected = InvalidPublicationLineageError if family == _TOPIC else InvalidStoredPayloadError
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                with pytest.raises(expected):
                    await manager._verify(connection, family)

    asyncio.run(verify())


def test_topic_backfill_defers_lineage_to_verification_and_keeps_recall_closed(db):
    with _edit(db) as connection:
        # Startup stops at a. The invalid publication on b must not affect its vector inputs.
        for key in ("a", "b"):
            _clear_vector(connection, _TOPIC, _A, key)
        _publication(connection, _A, "b", _B, "b")
        _publication(connection, _B, "b", _A, "b")

    async def verify():
        async with _open(db) as manager:
            await manager.prepare()
            await manager._run(manager._states[_TOPIC])
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                state = await manager.repository.get(connection, _TOPIC)
                assert state.status == "failed" and state.progress.written == 2
                assert manager.readiness.snapshot.topic_memory.status == "failed"
                with pytest.raises(InvalidPublicationLineageError) as caught:
                    await manager._verify(connection, _TOPIC)
                assert caught.value.issue == "cycle"

    asyncio.run(verify())


def test_topic_children_cross_windows_without_losing_whole_topic_verdict(db):
    async def seed_and_verify():
        async with _open(db) as manager:
            ref = ArtifactRef(family=_TOPIC, artifact_id="a", revision=1)
            async with manager.database.transaction() as connection:
                artifact = await manager.projections.artifacts.get(connection, _A, ref)
                # A historical saved chunk layout may differ from today's chunker.
                # 405 valid chunks force both child tables and vec0 over a window.
                chunks = tuple(
                    TopicMemoryChunk(ordinal=i, start_offset=i * 19, end_offset=i * 19 + 19, text="Saved topic detail.")
                    for i in range(405)
                )
                content = TopicMemoryContent(
                    title=artifact.content.title, summary=_A, detail="".join(c.text for c in chunks)
                )
                projection = prepare_topic_memory_projection(content).model_copy(
                    update={
                        "chunks": chunks,
                        "topic_embedding": _VECTOR,
                        "chunk_embeddings": (_VECTOR,) * len(chunks),
                        "embedding_profile": PROFILE,
                    }
                )
                await connection.exec_driver_sql(
                    "UPDATE pc_artifacts SET content=? WHERE scope_id=? AND family=? AND artifact_id='a'",
                    (content.model_dump_json(by_alias=True).encode(), _A, _TOPIC),
                )
                await connection.exec_driver_sql(
                    "DELETE FROM pc_topic_memory_active_chunks WHERE scope_id=? AND artifact_id='a'", (_A,)
                )
                await connection.exec_driver_sql(
                    "INSERT INTO pc_topic_memory_active_chunks"
                    " (scope_id,family,artifact_id,revision,chunk_ordinal,start_offset,end_offset,"
                    "chunk_text,searchable_text,policy_version) VALUES (?,'topic-memory','a',1,?,?,?,?,?,?)",
                    [(_A, c.ordinal, c.start_offset, c.end_offset, c.text, c.text, c.policy_version) for c in chunks],
                )
                await manager.projections.topic.replace(connection, _A, ref, projection)

            async with manager.database.transaction(consistent_snapshot=True) as connection:
                assert not (await manager.projections.read_page(connection, _TOPIC, None, 20)).pending
            with _edit(db) as connection:
                # Extra ordinal is in the second SQL window, while the stale row is in the first.
                connection.execute(
                    "UPDATE pc_topic_memory_vector_chunks SET revision=2 WHERE scope_id=? AND artifact_id='a'"
                    " AND chunk_ordinal=0",
                    (_A,),
                )
                connection.execute(
                    "UPDATE pc_topic_memory_vector_chunks SET chunk_ordinal=999 WHERE scope_id=? AND artifact_id='a'"
                    " AND chunk_ordinal=404",
                    (_A,),
                )
            await _assert_error_parity(manager, _TOPIC, VectorBackfillError, "extra_topic_vector")

    asyncio.run(seed_and_verify())


@pytest.fixture
def many_heads(db):
    async def seed():
        async with _open(db) as manager, manager.database.transaction() as connection:
            await _seed_atomic(connection, manager.projections, _A, tuple(f"m{i:03}" for i in range(405)))
            await _seed_topics(connection, manager.projections, _A, tuple(f"m{i:03}" for i in range(37)))

    asyncio.run(seed())
    return db


def test_verification_batches_queries_without_locking_heads(baseline, many_heads):
    async def measure(path):
        async with _open(path, batch_size=1) as manager:
            engine = manager.database.engine.sync_engine
            dialect = mysql.dialect()
            queries = 0

            @event.listens_for(engine, "before_execute")
            def check_read(_conn, statement, _multi, _params, _options):
                if statement.is_select:
                    assert "FOR UPDATE" not in str(statement.compile(dialect=dialect))

            @event.listens_for(engine, "before_cursor_execute")
            def count(_conn, _cursor, _sql, params, _context, _many):
                nonlocal queries
                queries += 1
                assert len(params) <= 999  # SQLite's portable bind limit.

            await manager.prepare()
            assert {state.status for state in manager._states.values()} == {"completed"}
            counts = [queries]
            for family in (_ATOMIC, _TOPIC):
                queries = 0
                async with manager.database.transaction(consistent_snapshot=True) as connection:
                    assert not await manager._verify(connection, family)
                    page = await manager.projections.read_page(connection, family, None, 1000)
                    assert page.identities and not page.pending
                counts.append(queries)
            return counts

    # The larger store has over 7x as many Topics and 68x as many Atomic
    # records. A query per head would exceed these budgets by a wide margin.
    small = asyncio.run(measure(copyfile(baseline, many_heads.with_name("small.db"))))
    large = asyncio.run(measure(many_heads))
    for before, after in zip(small, large, strict=True):
        assert 0 < after <= 4 * before


def test_maximum_scan_page_spans_distinct_sqlite_scopes(db):
    scopes = [f"many-{i:04}" for i in range(1000)]
    with _edit(db) as connection:
        connection.executemany(
            "INSERT INTO pc_scopes (scope_id,title,summary,scope_id_search,title_search,summary_search,version)"
            " VALUES (?, 'title', 'summary', ?, 'title', 'summary', 1)",
            [(scope, scope) for scope in scopes],
        )

    async def verify():
        async with _open(db, batch_size=1000) as manager:
            async with manager.database.transaction() as connection:
                for scope in scopes:
                    await _seed_atomic(connection, manager.projections, scope, ("a",))
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                page = await manager.projections.read_page(connection, _ATOMIC, None, 1000)
                assert page.identities == tuple((scope, "a") for scope in scopes)
                assert not page.pending

    asyncio.run(verify())


@asynccontextmanager
async def _busy_writer(manager, db, *, release_on_busy=True):
    async with manager.database.transaction() as connection:
        await connection.exec_driver_sql("PRAGMA busy_timeout=0")
    with _edit(db) as writer:
        writer.execute("BEGIN IMMEDIATE")

        def release(context):
            if release_on_busy and getattr(context.original_exception, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY:
                writer.rollback()

        engine = manager.database.engine.sync_engine
        event.listen(engine, "handle_error", release)
        try:
            yield
            assert writer.in_transaction != release_on_busy
        finally:
            event.remove(engine, "handle_error", release)


def test_sqlite_busy_before_head_lock_reuses_computed_vectors(db):
    with _edit(db) as connection:
        _clear_vector(connection, _ATOMIC, _A, "a")

    async def verify():
        async with _open(db) as manager:
            await manager.prepare()
            initial = manager._states[_ATOMIC]
            async with manager.database.transaction() as connection:
                page = await manager.projections.read_page(connection, _ATOMIC, None, 1)
            (item,) = page.pending
            async with _busy_writer(manager, db):
                state = await manager._commit_slice(
                    initial, page.identities, {item.cursor: (item, (_VECTOR,))}, frozenset()
                )
            assert state.cursor == item.cursor
            assert state.progress.processed == state.progress.written == 1
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                assert await manager.repository.get(connection, _ATOMIC) == state
                assert not await manager._verify(connection, _ATOMIC)

    asyncio.run(verify())


@pytest.mark.parametrize("release_writer", [True, False])
def test_sqlite_failure_record_under_write_contention(db, caplog, release_writer):
    with _edit(db) as connection:
        _clear_vector(connection, _ATOMIC, _A, "b")

    async def verify():
        async with _open(db) as manager:
            await manager.prepare()
            prefix = await manager._commit_slice(manager._states[_ATOMIC], [(_A, "a")], {}, frozenset())
            async with _busy_writer(manager, db, release_on_busy=release_writer):
                await manager._fail(_ATOMIC, VectorBackfillError("invalid_embedding_result"))
                status = manager.readiness.snapshot.atomic_memory
                assert status.status == "failed" and status.last_error_code == "invalid_embedding_result"
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                state = await manager.repository.get(connection, _ATOMIC)
            assert state.cursor == prefix.cursor
            assert state.progress.processed == prefix.progress.processed
            if release_writer:
                assert state.status == "failed" and state.last_error_code == status.last_error_code
                assert state.progress.failed == 1
            else:
                assert state == prefix
                assert "could not confirm persistence of the failure state" in caplog.text

        async with _open(db) as restarted:
            await restarted.prepare()
            resumed = restarted._states[_ATOMIC]
            assert resumed.status == "running" and resumed.cursor == prefix.cursor
            assert resumed.progress == state.progress
            await restarted._run(resumed)
            assert restarted.readiness.snapshot.atomic_memory.status == "ready"

    asyncio.run(verify())


def test_locked_slice_batches_reads_and_rolls_back_short_vector_updates(db):
    async def verify():
        async with _open(db) as manager:
            ids = tuple(f"item-{i:02}" for i in range(20))
            async with manager.database.transaction() as connection:
                await _seed_atomic(connection, manager.projections, _A, ids)
            with _edit(db) as connection:
                for key in ids:
                    _clear_vector(connection, _ATOMIC, _A, key)
                # Simulate a guarded update matching zero rows late in a batch.
                connection.execute(
                    "CREATE TRIGGER reject_vector BEFORE UPDATE OF embedding ON pc_atomic_memory_current "
                    "WHEN NEW.artifact_id = 'item-19' BEGIN SELECT RAISE(IGNORE); END"
                )
            await manager.prepare()
            initial = manager._states[_ATOMIC]
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                page = await manager.projections.read_page(connection, _ATOMIC, None, 50)
            results = {item.cursor: (item, (_VECTOR,)) for item in page.pending}
            assert tuple(results) == tuple((_A, key) for key in ids)
            queries = 0

            @event.listens_for(manager.database.engine.sync_engine, "before_execute")
            def count(_connection, statement, _multi, _params, _options):
                nonlocal queries
                if statement.is_select:
                    queries += 1
                    assert "FOR UPDATE" in str(statement.compile(dialect=mysql.dialect()))

            with pytest.raises(AtomicMemoryIndexError) as failed:
                await manager._commit_slice(initial, tuple(results), results, frozenset())
            assert failed.value.code == "backfill-conflict"
            event.remove(manager.database.engine.sync_engine, "before_execute", count)
            assert 0 < queries < len(ids)  # Even a single lookup per head would exceed the read budget.
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                assert await manager.repository.get(connection, _ATOMIC) == initial
                assert await manager.projections.read_page(connection, _ATOMIC, None, 50) == page
                await manager.projections.verify_membership(connection, _ATOMIC)
            with _edit(db) as connection:
                connection.execute("DROP TRIGGER reject_vector")
            committed = await manager._commit_slice(initial, tuple(results), results, frozenset())
            assert committed.cursor == (_A, ids[-1])
            assert committed.progress.written == len(ids)
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                assert not await manager._verify(connection, _ATOMIC)

    asyncio.run(verify())


def test_locked_publications_still_compile_mysql_tag_locks(db):
    async def verify():
        async with _open(db) as manager:
            engine = manager.database.engine.sync_engine
            tags = []

            def capture(_conn, statement, _multi, _params, _options):
                if statement.is_select:
                    sql = str(statement.compile(dialect=mysql.dialect()))
                    if "FROM pc_artifact_tags" in sql:
                        tags.append(sql)

            event.listen(engine, "before_execute", capture)
            with _edit(db) as connection:
                _clear_vector(connection, _ATOMIC, _A, "a")
            async with manager.database.transaction() as connection:
                page = await manager.projections.read_page(connection, _ATOMIC, None, 4)
                assert len(page.pending) == 1
                assert tags and all("FOR UPDATE" not in sql for sql in tags)
                tags.clear()
                item = page.pending[0]
                await manager.projections.artifacts.lock_heads(connection, _A, (item.ref,))
                assert await manager.projections.publish_locked(connection, _ATOMIC, _A, [(item, (_VECTOR,))]) == {}
                assert any("FOR UPDATE" in sql for sql in tags)
                tags.clear()
                await _seed_atomic(connection, manager.projections, _A, ("new-a", "new-b"))
                assert any("FOR UPDATE" in sql for sql in tags)

    asyncio.run(verify())


def test_verification_reads_later_pages_and_membership_in_same_snapshot(many_heads, monkeypatch):
    async def verify():
        async with _open(many_heads) as manager:
            read_page = manager.projections.read_page
            wrote = False

            async def interleave(reader, family, after, limit, **options):
                nonlocal wrote
                page = await read_page(reader, family, after, limit, **options)
                if not wrote:
                    assert page.identities and (_A, "m404") not in page.identities
                    async with manager.database.transaction() as writer:
                        assert writer is not reader
                        await writer.exec_driver_sql(
                            "INSERT INTO pc_atomic_memory_current_vec"
                            " (identity,scope_id,artifact_id,revision,state_version,kind,text,embedding)"
                            " VALUES ('orphan',?,'orphan',1,0,'fact','orphan',?)",
                            (_A, _BLOB),
                        )
                        await writer.exec_driver_sql(
                            "UPDATE pc_atomic_memory_current SET description='changed'"
                            " WHERE scope_id=? AND artifact_id='m404'",
                            (_A,),
                        )
                    wrote = True
                return page

            monkeypatch.setattr(manager.projections, "read_page", interleave)
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                assert not await manager._verify(connection, _ATOMIC)
            assert wrote
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                with pytest.raises(VectorBackfillError, match="atomic_projection_mismatch"):
                    await manager._verify(connection, _ATOMIC)
            with _edit(many_heads) as connection:
                connection.execute(
                    "UPDATE pc_atomic_memory_current SET description='Original description'"
                    " WHERE scope_id=? AND artifact_id='m404'",
                    (_A,),
                )
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                with pytest.raises(VectorBackfillError, match="orphan_atomic_vector"):
                    await manager._verify(connection, _ATOMIC)

    asyncio.run(verify())


class _NativeVectorResults:
    """Use real SQLAlchemy VECTOR decoders on native-style driver values in SQLite."""

    dialect = mysql.dialect()

    def __init__(self, connection):
        self.execute = connection.execute


@pytest.mark.parametrize("family", [_ATOMIC, _TOPIC])
def test_native_vector_materialization_does_not_preempt_head_order(db, family):
    with _edit(db) as connection:
        if family == _ATOMIC:
            _clear_vector(connection, family, _A, "a")
            connection.execute("DROP TRIGGER pc_atomic_memory_vec_update")
            connection.execute("UPDATE pc_atomic_memory_current SET embedding='[1,0,0]' WHERE embedding IS NOT NULL")
            connection.execute(
                "UPDATE pc_atomic_memory_current SET embedding='[bad]' WHERE scope_id=? AND artifact_id='b'", (_A,)
            )
        else:
            _clear_vector(connection, family, _A, "a")
            connection.execute("ALTER TABLE pc_topic_memory_vector_topics ADD COLUMN embedding TEXT")
            connection.execute("ALTER TABLE pc_topic_memory_vector_chunks ADD COLUMN embedding TEXT")
            connection.execute("UPDATE pc_topic_memory_vector_topics SET embedding='[1,0,0]'")
            connection.execute("UPDATE pc_topic_memory_vector_chunks SET embedding='[1,0,0]'")
            connection.execute(
                "UPDATE pc_topic_memory_vector_chunks SET embedding='[bad]' WHERE scope_id=? AND artifact_id='b'", (_A,)
            )

    async def verify():
        projections = BackfillProjections(OceanBaseAtomicMemoryIndex(PROFILE), OceanBaseTopicMemoryVectorIndex(PROFILE))
        async with _open(db) as manager, manager.database.transaction(consistent_snapshot=True) as sqlite:
            native = cast(AsyncConnection, _NativeVectorResults(sqlite))
            page = await projections.read_page(native, family, None, 20, phase="startup")
            assert [item.cursor for item in page.pending] == [(_A, "a")]
            with pytest.raises(ValueError, match="could not convert string to float"):
                await projections.read_page(native, family, None, 20)

    asyncio.run(verify())


def test_bad_publication_frontier_key_does_not_preempt_earlier_head(db):
    with _edit(db) as connection:
        _clear_vector(connection, _TOPIC, _A, "a")
        _publication(connection, _A, "b", "archive", "origin")
        connection.execute("UPDATE pc_artifact_publications SET source_revision=1e999")

    async def verify():
        async with _open(db) as manager, manager.database.transaction(consistent_snapshot=True) as connection:
            page = await manager.projections.read_page(connection, _TOPIC, None, 20, phase="startup")
            assert [item.cursor for item in page.pending] == [(_A, "a")]
            with pytest.raises(OverflowError):
                await manager.projections.artifacts.get(
                    connection, _A, ArtifactRef(family=_TOPIC, artifact_id="b", revision=1)
                )
            with pytest.raises(OverflowError):
                await manager.projections.read_page(connection, _TOPIC, None, 20)

    asyncio.run(verify())
