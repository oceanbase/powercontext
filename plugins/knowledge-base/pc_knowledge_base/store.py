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

"""Domain tables, immutable search projections, doc/link indexes, and portable CAS operations."""
# ruff: noqa: S608

from __future__ import annotations

import asyncio
import re
import struct
import time
from typing import Any

import jieba
from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    and_,
    bindparam,
    case,
    cast,
    event,
    func,
    insert,
    inspect,
    literal,
    literal_column,
    or_,
    select,
    text,
    tuple_,
    union_all,
    update,
)
from sqlalchemy.dialects.mysql import BINARY, LONGTEXT
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.schema import CreateIndex, CreateTable

from pc_knowledge_base.content import build_index_text, extract_identifiers, identifier_token
from pc_knowledge_base.models import canonical, identity

_LEXICAL_VERSION = 1
_LEXICAL_UPGRADE_BATCH = 128

metadata = MetaData()
embedding_config = Table(
    "pc_knowledge_base_embedding_config",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("profile", String(128), nullable=False),
    Column("dimension", Integer, nullable=False),
)
body_type = Text().with_variant(LONGTEXT(), "mysql").with_variant(LONGTEXT(), "oceanbase")
spaces = Table(
    "pc_knowledge_base_spaces",
    metadata,
    Column("space_scope_id", String(64), primary_key=True),
    Column("title", String(200), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("personal_owner_id", String(263, collation="utf8mb4_bin").with_variant(String(263), "sqlite"), unique=True),
    Column("created_by", String(263), nullable=False),
    Column("request_digest", String(64), nullable=False),
    Column("version", Integer, nullable=False),
)
defaults = Table(
    "pc_knowledge_base_space_defaults",
    metadata,
    Column("principal_id", String(263, collation="utf8mb4_bin").with_variant(String(263), "sqlite"), primary_key=True),
    Column("space_scope_id", String(64), nullable=False),
    Column("version", Integer, nullable=False),
)
resources = Table(
    "pc_knowledge_base_resources",
    metadata,
    Column("scope_id", String(128), primary_key=True),
    Column("resource_kind", String(16), primary_key=True),
    Column("resource_key", String(64), primary_key=True),
    Column("created_at_ms", BigInteger, nullable=False),
    Column("space_scope_id", String(64), index=True),
    Column("version", Integer, nullable=False),
    Column("value", JSON, nullable=False),
    Index("kb_resources_recent", "scope_id", "resource_kind", "created_at_ms"),
)
chunks = Table(
    "pc_knowledge_base_chunks",
    metadata,
    Column("row_id", String(64), primary_key=True),
    Column("scope_id", String(128), nullable=False, index=True),
    Column("document_id", String(64), nullable=False),
    Column("result_id", String(64), nullable=False),
    Column("chunk_id", String(64), nullable=False),
    Column("ordinal", Integer, nullable=False),
    Column("text", body_type, nullable=False),
    Column("tokens", body_type, nullable=False),
    Column("details", JSON, nullable=False),
    Column("embedding", LargeBinary, nullable=False),
    UniqueConstraint("scope_id", "document_id", "result_id", "chunk_id"),
    UniqueConstraint("scope_id", "document_id", "result_id", "ordinal"),
)
doc_index = Table(
    "pc_knowledge_base_doc_index",
    metadata,
    Column("scope_id", String(128), primary_key=True),
    Column("document_id", String(64), primary_key=True),
    Column("result_id", String(64), primary_key=True),
    Column("collection_id", String(64), nullable=False),
    Column("relative_path", String(1024), nullable=False),
    Column("doc_title", String(512), nullable=False),
    Column("embedding_profile", String(128), nullable=False),
    Column("identifiers_json", JSON, nullable=False),
    Column("outline_json", JSON, nullable=False),
    Column("abstract_text", Text, nullable=True),
    Column("lexical_version", Integer, nullable=False, server_default="0"),
)
links = Table(
    "pc_knowledge_base_links",
    metadata,
    Column("link_id", String(64), primary_key=True),
    Column("scope_id", String(128), nullable=False),
    Column("collection_id", String(64), nullable=False),
    Column("source_document_id", String(64), nullable=False),
    Column("result_id", String(64), nullable=False),
    Column("source_section_key", String(256), nullable=False),
    Column("source_chunk_id", String(64), nullable=False),
    Column("anchor_text", String(512), nullable=False),
    Column("anchor_identifier", String(256), nullable=False),
    Column("target_path", String(1024), nullable=False),
    Column("target_path_hash", String(64), nullable=False),
    Column("target_fragment", body_type, nullable=False),
    Index("kb_links_target_order", "scope_id", "collection_id", "target_path_hash", "link_id"),
    Index("kb_links_anchor", "scope_id", "anchor_identifier", "collection_id"),
    Index("kb_links_source", "scope_id", "source_document_id", "result_id"),
)

_PUBLIC_CHUNK_DETAILS = {
    "length",
    "heading_path",
    "section_key",
    "locator",
    "source_locator",
    "manually_modified",
    "table_id",
    "table_row_mode",
    "row_id",
    "part_index",
    "part_total",
    "synthetic_prefix",
    "index_text_hash",
}


def _escape_like(value: str) -> str:
    return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _sqlite_ranked_fts(scope_sql, filter_join, filter_where, *, pinned):
    scope_filter = f"c.scope_id IN ({scope_sql}){filter_where}"
    if pinned:
        # Materialize the small pinned revision's keys once. Probing the chunk
        # table for every corpus-wide FTS match is expensive for common terms.
        return (
            "SELECT row_id FROM kb_fts WHERE kb_fts MATCH :query AND row_id IN ("
            f"SELECT c.row_id FROM pc_knowledge_base_chunks c{filter_join} WHERE {scope_filter}) "
            "ORDER BY bm25(kb_fts),row_id LIMIT :limit"
        )
    return (
        f"SELECT c.row_id FROM kb_fts JOIN pc_knowledge_base_chunks c ON c.row_id=kb_fts.row_id{filter_join} "
        f"WHERE kb_fts MATCH :query AND {scope_filter} ORDER BY bm25(kb_fts),c.row_id LIMIT :limit"
    )


def _with_document_identifiers(lexical: str, identifiers) -> str:
    existing = set(lexical.split())
    missing = [token for token in dict.fromkeys(map(identifier_token, identifiers)) if token not in existing]
    return " ".join([lexical, *missing]).strip() if missing else lexical


def _build_prepare_rows(
    backend,
    scope,
    document,
    result,
    blocks,
    vectors,
    index_texts,
    doc_index_entry,
    link_entries,
):
    chunk_rows = []
    search_rows = []
    for ordinal, (block, vector) in enumerate(zip(blocks, vectors, strict=True)):
        row_id = identity(scope, document, result, block["chunk_id"])
        lexical = tokens(
            block["text"],
            index_text=index_texts[ordinal] if index_texts is not None else None,
            heading_path=block.get("heading_path"),
        )
        if ordinal == 0 and doc_index_entry:
            lexical = _with_document_identifiers(lexical, doc_index_entry.get("identifiers_json") or ())
        chunk_rows.append({
            "row_id": row_id,
            "scope_id": scope,
            "document_id": document,
            "result_id": result,
            "chunk_id": block["chunk_id"],
            "ordinal": ordinal,
            "text": block["text"],
            "tokens": lexical,
            "details": {k: v for k, v in block.items() if k != "text"},
            "embedding": struct.pack(f"<{len(vector)}f", *vector),
        })
        if backend == "sqlite":
            search_rows.append({"id": row_id, "tokens": lexical})
        else:
            search_rows.append({"id": row_id, "scope": scope, "tokens": lexical, "vector": canonical(vector)})
    link_rows = [
        {
            "link_id": identity(scope, document, result, link_ord),
            "scope_id": scope,
            "collection_id": entry["collection_id"],
            "source_document_id": document,
            "result_id": result,
            "source_section_key": entry["source_section_key"],
            "source_chunk_id": entry["source_chunk_id"],
            "anchor_text": entry["anchor_text"],
            "anchor_identifier": entry["anchor_identifier"],
            "target_path": entry["target_path"],
            "target_path_hash": entry["target_path_hash"],
            "target_fragment": entry["target_fragment"],
        }
        for link_ord, entry in enumerate(link_entries or ())
    ]
    return chunk_rows, search_rows, link_rows


def tokens(value, *, index_text=None, heading_path=None):
    """Only natural language segmentation can use the clipped index prefix."""
    natural_text = index_text if index_text is not None else value
    words = [word.lower() for word in jieba.cut(natural_text) if any(c.isalnum() for c in word)]
    source = "\n".join([*heading_path, value]) if heading_path else value
    id_tokens = [identifier_token(ident) for ident in extract_identifiers(source)]
    return " ".join((*words, *id_tokens))


class Store:
    def __init__(self, storage, dimension):
        self.engine = storage.engine()
        self.backend = storage.backend
        self.dimension = dimension
        self.embedding_profile = None
        if self.backend == "sqlite":
            import sqlite_vec

            @event.listens_for(self.engine.sync_engine, "connect")
            def load_vector(connection, record):
                connection.run_async(lambda c: c.enable_load_extension(True))
                connection.run_async(lambda c: c.load_extension(sqlite_vec.loadable_path()))
                connection.run_async(lambda c: c.enable_load_extension(False))
                cursor = connection.cursor()
                cursor.execute("PRAGMA busy_timeout=30000")
                cursor.close()

    @staticmethod
    async def _ensure_tables(c):
        # Checking first races concurrent Server/Worker upgrades. Conditional
        # DDL also installs missing indexes on previously created tables.
        for table in metadata.sorted_tables:
            await c.execute(CreateTable(table, if_not_exists=True))
            for index in table.indexes:
                await c.execute(CreateIndex(index, if_not_exists=True))

    @staticmethod
    async def _ensure_sqlite_schema(c):
        await c.execute(text("CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(row_id UNINDEXED, tokens)"))
        # Global FTS joins check the scope of every match before LIMIT. Keep
        # that lookup in the index, away from chunk bodies and embeddings.
        await c.execute(
            text("CREATE INDEX IF NOT EXISTS kb_chunk_row_scope ON pc_knowledge_base_chunks(row_id,scope_id)")
        )
        await c.execute(
            text(
                "CREATE INDEX IF NOT EXISTS kb_doc_index_path "
                "ON pc_knowledge_base_doc_index(scope_id, relative_path, collection_id)"
            )
        )

        # The zero-chunk lookup must not decode every outline in the library.
        await c.execute(
            text(
                "CREATE INDEX IF NOT EXISTS kb_empty_docs ON pc_knowledge_base_doc_index"
                "(scope_id,document_id,result_id) WHERE json_array_length(outline_json)=0"
            )
        )

    async def _bind_embedding(self, c, profile):
        # 所有知识库共用向量投影。首次绑定前检查旧版索引和空知识库的设置。
        key = embedding_config.c.id == 1
        current = (await c.execute(select(embedding_config).where(key))).first()
        mismatch = "Embedding profile mismatch. Restore the original POWERCONTEXT_KB_MODEL and FastEmbed version or use fresh plugin storage."
        if current is None:
            settings = await c.scalars(
                select(resources.c.value).filter_by(resource_kind="scope", resource_key="settings")
            )
            if any(value.get("embedding_profile") != profile for value in settings):
                raise RuntimeError(mismatch)
            incompatible = select(doc_index.c.document_id).where(doc_index.c.embedding_profile != profile).limit(1)
            wrong_size = select(chunks.c.row_id).where(func.length(chunks.c.embedding) != 4 * self.dimension).limit(1)
            if await c.scalar(incompatible) is not None or await c.scalar(wrong_size) is not None:
                raise RuntimeError(mismatch)
            if self.backend != "sqlite":
                # 即便旧表尚未写入向量也不能更改原生 VECTOR 列的维度。
                column = await c.scalar(
                    text(
                        "SELECT COLUMN_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                        "AND TABLE_NAME = 'kb_search' AND COLUMN_NAME = 'embedding'"
                    )
                )
                if column is not None and not re.fullmatch(rf"vector\(\s*{self.dimension}\s*\)", column, re.IGNORECASE):
                    raise RuntimeError(mismatch)
            # Server 和 Worker 可并发启动。唯一键决定首个成功的配置。冲突方只复核。
            statement = insert(embedding_config).prefix_with("OR IGNORE" if self.backend == "sqlite" else "IGNORE")
            await c.execute(statement.values(id=1, profile=profile, dimension=self.dimension))
            current = (await c.execute(select(embedding_config).where(key).with_for_update())).one()
        if (current.profile, current.dimension) != (profile, self.dimension):
            raise RuntimeError(mismatch)

    async def initialize(self, *, embedding_profile=None):
        async with self.engine.begin() as c:
            await self._ensure_tables(c)
            if embedding_profile is not None:
                await self._bind_embedding(c, embedding_profile)
                self.embedding_profile = embedding_profile
            if self.backend == "sqlite":
                await self._ensure_sqlite_schema(c)
            else:
                # Caller IDs include the principal kind: "service:" plus up to 255 characters.
                # Conditional DDL does not widen existing tables. Each additive DDL can be repeated
                # after interruption or concurrent Server/Worker startup without rewriting identities.
                for table, column, definition in (
                    (spaces.name, "personal_owner_id", "VARCHAR(263) COLLATE utf8mb4_bin NULL"),
                    (spaces.name, "created_by", "VARCHAR(263) NOT NULL"),
                    (defaults.name, "principal_id", "VARCHAR(263) COLLATE utf8mb4_bin NOT NULL"),
                ):
                    length = await c.scalar(
                        text(
                            "SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table AND COLUMN_NAME = :column"
                        ),
                        {"table": table, "column": column},
                    )
                    if length is not None and length < 263:
                        await c.execute(text(f"ALTER TABLE {table} MODIFY COLUMN {column} {definition}"))
                # Prefix index stays within utf8mb4 3072-byte limit: (128 + 512 + 64) * 4 = 2816 bytes.
                await c.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS kb_doc_index_path "
                        "ON pc_knowledge_base_doc_index(scope_id, relative_path(512), collection_id)"
                    )
                )
                # Derived native projections; they never replace the authoritative chunk rows.
                await c.execute(
                    text(f"""CREATE TABLE IF NOT EXISTS kb_search (
                    row_id VARCHAR(64) PRIMARY KEY, scope_id VARCHAR(128) NOT NULL,
                    tokens LONGTEXT NOT NULL, embedding VECTOR({self.dimension}),
                    FULLTEXT INDEX kb_tokens_v2(tokens) WITH PARSER SPACE PARSER_PROPERTIES=(min_token_size=1),
                    KEY kb_scope(scope_id))""")
                )
                await c.execute(
                    text(
                        "CREATE FULLTEXT INDEX IF NOT EXISTS kb_tokens_v2 ON kb_search(tokens) "
                        "WITH PARSER SPACE PARSER_PROPERTIES=(min_token_size=1)"
                    )
                )
                indexes = (await c.execute(text("SHOW INDEX FROM kb_search"))).mappings()
                if any(row["Key_name"] == "kb_tokens" for row in indexes):
                    try:
                        await c.execute(text("DROP INDEX kb_tokens ON kb_search"))
                    except DBAPIError as error:
                        if not error.orig or error.orig.args[0] != 1091:
                            raise

            await self._ensure_lexical_version_column(c)
        if self.backend == "sqlite":
            # A current database can start under an existing writer. Recheck
            # pending rows inside the repair transaction if any work is visible.
            async with self.engine.connect() as c:
                pending = select(doc_index.c.result_id).where(doc_index.c.lexical_version < _LEXICAL_VERSION).limit(1)
                if await c.scalar(pending) is None:
                    return
        await self._upgrade_lexical_index()

    async def _ensure_lexical_version_column(self, c):
        def has_version(connection):
            return any(col["name"] == "lexical_version" for col in inspect(connection).get_columns(doc_index.name))

        if not await c.run_sync(has_version):
            try:
                await c.execute(
                    text("ALTER TABLE pc_knowledge_base_doc_index ADD COLUMN lexical_version INT NOT NULL DEFAULT 0")
                )
            except DBAPIError:
                # A second Server/Worker may have added the same column concurrently.
                if not await c.run_sync(has_version):
                    raise
        await c.execute(
            text("CREATE INDEX IF NOT EXISTS kb_doc_index_lexical ON pc_knowledge_base_doc_index(lexical_version)")
        )

    async def _upgrade_lexical_index(self):  # noqa: C901
        # Rebuild the first posting from stored inputs. Appending to legacy tokens
        # would retain hashes of clipped prefixes.
        key = (doc_index.c.scope_id, doc_index.c.document_id, doc_index.c.result_id)
        pending = (
            select(
                *key,
                doc_index.c.identifiers_json,
                doc_index.c.relative_path,
                doc_index.c.doc_title,
                chunks.c.row_id,
                chunks.c.tokens,
                chunks.c.text,
                chunks.c.details,
            )
            .select_from(
                doc_index.outerjoin(
                    chunks,
                    and_(
                        chunks.c.scope_id == key[0],
                        chunks.c.document_id == key[1],
                        chunks.c.result_id == key[2],
                        chunks.c.ordinal == 0,
                    ),
                )
            )
            .where(doc_index.c.lexical_version < _LEXICAL_VERSION)
            .order_by(*key)
            .limit(_LEXICAL_UPGRADE_BATCH)
        )
        fts_ids: dict[str, int] | None = None
        if self.backend == "sqlite":
            # FTS5's logical row_id is UNINDEXED; a per-batch lookup scans the
            # whole virtual table. Resolve it once for this upgrade instead.
            async with self.engine.connect() as lookup_connection:
                fts_ids = dict(
                    (await lookup_connection.execute(text("SELECT row_id, rowid FROM kb_fts"))).tuples().all()
                )
        while True:
            async with self.engine.begin() as c:
                # Serialize concurrent startup repairs and keep the projection and
                # its version in a single transaction, including across restarts.
                if self.backend == "sqlite":
                    await c.execute(text("BEGIN IMMEDIATE"))
                rows = (
                    (await c.execute(pending if self.backend == "sqlite" else pending.with_for_update()))
                    .mappings()
                    .all()
                )
                if not rows:
                    return
                updates = []
                for row in rows:
                    if row["row_id"] is not None:
                        headings = row["details"].get("heading_path") or []
                        index_text = row["text"]
                        if row["details"].get("index_text_hash"):
                            index_text = build_index_text(row["relative_path"], row["doc_title"], headings, row["text"])
                        lexical = await asyncio.to_thread(
                            tokens, row["text"], index_text=index_text, heading_path=headings
                        )
                        lexical = _with_document_identifiers(lexical, row["identifiers_json"])
                        if lexical != row["tokens"]:
                            updates.append({"id": row["row_id"], "tokens": lexical})
                if updates:
                    await c.execute(
                        text("UPDATE pc_knowledge_base_chunks SET tokens=:tokens WHERE row_id=:id"), updates
                    )
                    if self.backend == "sqlite" and fts_ids is not None:
                        # A rolling upgrade can insert a legacy posting after the
                        # initial map was built. Fill only the missing rowids from
                        # the same transaction before issuing the updates.
                        missing = [u["id"] for u in updates if u["id"] not in fts_ids]
                        if missing:
                            lookup = text("SELECT row_id, rowid FROM kb_fts WHERE row_id IN :ids").bindparams(
                                bindparam("ids", expanding=True)
                            )
                            fts_ids.update(dict((await c.execute(lookup, {"ids": missing})).tuples().all()))
                        await c.execute(
                            text("UPDATE kb_fts SET tokens=:tokens WHERE rowid=:fts_id"),
                            [
                                {"fts_id": fts_ids[u["id"]], "tokens": u["tokens"]}
                                for u in updates
                                if u["id"] in fts_ids
                            ],
                        )
                    else:
                        await c.execute(text("UPDATE kb_search SET tokens=:tokens WHERE row_id=:id"), updates)
                batch_keys = [(row["scope_id"], row["document_id"], row["result_id"]) for row in rows]
                await c.execute(
                    update(doc_index).where(tuple_(*key).in_(batch_keys)).values(lexical_version=_LEXICAL_VERSION)
                )

    async def one(self, table, **keys):
        async with self.engine.connect() as c:
            row = (await c.execute(select(table).filter_by(**keys))).mappings().first()
            return None if row is None else dict(row)

    async def rows(self, table, **keys):
        async with self.engine.connect() as c:
            return [dict(row) for row in (await c.execute(select(table).filter_by(**keys))).mappings()]

    async def add(self, table, values, keys):
        try:
            async with self.engine.begin() as c:
                await c.execute(insert(table).values(**values))
            return values  # noqa: TRY300
        except IntegrityError:
            existing = await self.one(table, **keys)
            if existing is None:
                raise
            return existing

    async def cas(self, table, keys, version, values):
        async with self.engine.begin() as c:
            changed = await c.execute(
                update(table).filter_by(**keys, version=version).values(**values, version=version + 1)
            )
            return changed.rowcount == 1

    async def resource(self, scope, kind, key):
        return await self.one(resources, scope_id=scope, resource_kind=kind, resource_key=key)

    async def add_resource(self, scope, kind, key, value, space=None):
        keys = {"scope_id": scope, "resource_kind": kind, "resource_key": key}
        return await self.add(
            resources,
            dict(**keys, space_scope_id=space, version=1, value=value, created_at_ms=time.time_ns() // 1_000_000),
            keys,
        )

    async def recent_requests(self, scope, limit=50):
        statement = (
            select(resources)
            .where(resources.c.scope_id == scope, resources.c.resource_kind == "request")
            .order_by(resources.c.created_at_ms.desc(), resources.c.resource_key.desc())
            .limit(limit)
        )
        async with self.engine.connect() as connection:
            return [dict(row) for row in (await connection.execute(statement)).mappings()]

    async def observation(self, scope, key, **fields):
        for _ in range(10):
            row = await self.resource(scope, "request", key)
            if await self.cas(
                resources,
                {k: row[k] for k in ("scope_id", "resource_kind", "resource_key")},
                row["version"],
                {"value": {**row["value"], **fields}},
            ):
                return
        raise RuntimeError("processing observation changed too often")  # noqa: TRY003

    async def cached_vectors(self, scope, document, result_id, *, embedding_profile):
        """Return {index_text_hash: list[float]} from a prior result_id for incremental vector reuse."""
        if self.embedding_profile is not None and embedding_profile != self.embedding_profile:
            return {}
        prior = await self.doc_index_row(scope, document, result_id) if result_id else None
        if not prior or prior["embedding_profile"] != embedding_profile:
            return {}
        rows = await self.rows(chunks, scope_id=scope, document_id=document, result_id=result_id)
        cache = {}
        for row in rows:
            h = (row.get("details") or {}).get("index_text_hash")
            blob = row.get("embedding")
            if h and blob and len(blob) == self.dimension * 4:
                cache[h] = list(struct.unpack(f"<{self.dimension}f", blob))
        return cache

    async def _result_exists(self, scope, document, result, count):
        if not count:
            return await self.doc_index_row(scope, document, result) is not None
        existing = await self.rows(chunks, scope_id=scope, document_id=document, result_id=result)
        if existing and len(existing) != count:
            raise RuntimeError("incomplete immutable result")  # noqa: TRY003
        return bool(existing)

    async def prepare(
        self,
        scope,
        document,
        result,
        blocks,
        vectors,
        *,
        index_texts=None,
        doc_index_entry=None,
        link_entries=None,
    ):
        if (
            self.embedding_profile is not None
            and doc_index_entry is not None
            and doc_index_entry["embedding_profile"] != self.embedding_profile
        ):
            raise RuntimeError("Cannot publish a document with a different embedding profile")  # noqa: TRY003
        if len(vectors) != len(blocks) or any(len(vector) != self.dimension for vector in vectors):
            raise RuntimeError("Vector count or dimension differs from the storage profile")  # noqa: TRY003
        # A result is either entirely durable (including indexes & metadata), or entirely absent.
        if await self._result_exists(scope, document, result, len(blocks)):
            return
        try:
            batch_size = 500
            chunk_rows, search_rows, link_rows = await asyncio.to_thread(
                _build_prepare_rows,
                self.backend,
                scope,
                document,
                result,
                blocks,
                vectors,
                index_texts,
                doc_index_entry,
                link_entries,
            )
            async with self.engine.begin() as c:
                for start in range(0, len(chunk_rows), batch_size):
                    await c.execute(insert(chunks), chunk_rows[start : start + batch_size])
                    search_batch = search_rows[start : start + batch_size]
                    if self.backend == "sqlite":
                        await c.execute(text("INSERT INTO kb_fts(row_id,tokens) VALUES(:id,:tokens)"), search_batch)
                    else:
                        await c.execute(
                            text(
                                "INSERT INTO kb_search(row_id,scope_id,tokens,embedding) "
                                "VALUES(:id,:scope,:tokens,:vector)"
                            ),
                            search_batch,
                        )
                if doc_index_entry is not None:
                    await c.execute(
                        insert(doc_index).values(
                            scope_id=scope,
                            document_id=document,
                            result_id=result,
                            collection_id=doc_index_entry["collection_id"],
                            relative_path=doc_index_entry["relative_path"],
                            doc_title=doc_index_entry["doc_title"],
                            embedding_profile=doc_index_entry["embedding_profile"],
                            identifiers_json=doc_index_entry["identifiers_json"],
                            lexical_version=_LEXICAL_VERSION,
                            outline_json=doc_index_entry["outline_json"],
                            abstract_text=doc_index_entry.get("abstract_text"),
                        )
                    )
                for start in range(0, len(link_rows), batch_size):
                    await c.execute(insert(links), link_rows[start : start + batch_size])
        except IntegrityError:
            # Concurrent deterministic preparations have identical content-addressed identities.
            if not await self._result_exists(scope, document, result, len(blocks)):
                raise

    async def blocks(self, scope, document, result):
        values = await self.rows(chunks, scope_id=scope, document_id=document, result_id=result)
        return [{**row["details"], "text": row["text"]} for row in sorted(values, key=lambda r: r["ordinal"])]

    async def chunk_page(self, scope, document, result, *, offset=0, limit=50, ids=None):
        columns = (chunks.c.chunk_id, chunks.c.ordinal, chunks.c.details)
        if ids is not None:
            columns = (*columns, chunks.c.text)
        statement = (
            select(*columns)
            .where(chunks.c.scope_id == scope, chunks.c.document_id == document, chunks.c.result_id == result)
            .order_by(chunks.c.ordinal)
        )
        if ids is None:
            statement = statement.offset(offset).limit(limit)
        else:
            statement = statement.where(chunks.c.chunk_id.in_(ids))
        async with self.engine.connect() as connection:
            rows = (await connection.execute(statement)).mappings()
            return [
                {
                    "chunk_id": row["chunk_id"],
                    "ordinal": row["ordinal"],
                    **{k: v for k, v in row["details"].items() if k in _PUBLIC_CHUNK_DETAILS},
                    **({"text": row["text"]} if ids is not None else {}),
                }
                for row in rows
            ]

    async def section_chunks(self, scope, document, result, section_key, *, offset=0, limit=50):
        """Return chunks belonging to a specific section_key ordered by ordinal using SQL-level filtering."""
        if self.backend == "sqlite":
            sec_expr = "json_extract(details, '$.section_key') = :section_key"
        else:
            sec_expr = "JSON_UNQUOTE(JSON_EXTRACT(details, '$.section_key')) = :section_key"
        params = {
            "scope": scope,
            "doc": document,
            "res": result,
            "section_key": section_key,
            "limit": limit,
            "offset": offset,
        }
        async with self.engine.connect() as c:
            total = int(
                await c.scalar(
                    text(
                        f"SELECT COUNT(*) FROM pc_knowledge_base_chunks "
                        f"WHERE scope_id = :scope AND document_id = :doc AND result_id = :res AND {sec_expr}"
                    ),
                    params,
                )
                or 0
            )
            if total == 0:
                return [], 0
            rows = (
                await c.execute(
                    text(
                        f"SELECT ordinal, text, details FROM pc_knowledge_base_chunks "
                        f"WHERE scope_id = :scope AND document_id = :doc AND result_id = :res AND {sec_expr} "
                        f"ORDER BY ordinal LIMIT :limit OFFSET :offset"
                    ),
                    params,
                )
            ).mappings()
            import json

            items = []
            for row in rows:
                details = row["details"]
                if isinstance(details, str):
                    details = json.loads(details)
                items.append({
                    **{k: v for k, v in details.items() if k in _PUBLIC_CHUNK_DETAILS or k == "chunk_id"},
                    "ordinal": row["ordinal"],
                    "text": row["text"],
                })
            return items, total

    @staticmethod
    async def _coverage_cache(c):
        # data_version only compares commits by other connections. total_changes
        # covers local DML (including rollbacks). Never memoize an uncommitted view.
        driver = (await c.get_raw_connection()).driver_connection
        if driver.in_transaction:
            return None
        epoch = (
            await c.exec_driver_sql(
                "SELECT data_version, schema_version, total_changes() FROM pragma_data_version, pragma_schema_version"
            )
        ).one()
        prior, scopes = c.info.get("kb_complete_scopes", (None, set()))
        if prior != epoch:
            scopes = set()
            c.info["kb_complete_scopes"] = (epoch, scopes)
        return scopes

    async def unindexed_result(self, scopes, *, only_result=None):
        indexed = (
            select(doc_index.c.result_id)
            .where(
                doc_index.c.scope_id == chunks.c.scope_id,
                doc_index.c.document_id == chunks.c.document_id,
                doc_index.c.result_id == chunks.c.result_id,
            )
            .exists()
        )
        # Return an exact witness. On subsequent reads both union branches can probe
        # that result's index key or chunk-key prefix until repair or deletion.
        incomplete = select(doc_index.c.scope_id, doc_index.c.document_id, doc_index.c.result_id).where(
            doc_index.c.lexical_version < _LEXICAL_VERSION, doc_index.c.scope_id.in_(scopes)
        )
        missing = select(chunks.c.scope_id, chunks.c.document_id, chunks.c.result_id).where(
            chunks.c.scope_id.in_(scopes), ~indexed
        )
        if only_result is not None:
            document, result = only_result
            incomplete = incomplete.where(doc_index.c.document_id == document, doc_index.c.result_id == result)
            missing = missing.where(chunks.c.document_id == document, chunks.c.result_id == result)
        async with self.engine.connect() as c:
            complete = await self._coverage_cache(c) if self.backend == "sqlite" and only_result is None else None
            if complete is not None and complete.issuperset(scopes):
                return None
            row = (await c.execute(incomplete.union_all(missing).limit(1))).first()
            if row is None and complete is not None:
                if len(complete) + len(scopes) > 256:
                    complete.clear()
                complete.update(scopes)
            return tuple(row) if row is not None else None

    async def indexed_results(self, scope, results):
        if not results:
            return set()
        identity = (doc_index.c.document_id, doc_index.c.result_id)
        if len(results) == 1:
            # Some SQLite versions scan a scope for a row-value IN predicate.
            # A known gap must always use a single full-primary-key lookup.
            document, result = results[0]
            match = and_(doc_index.c.document_id == document, doc_index.c.result_id == result)
        else:
            match = tuple_(*identity).in_(results)
        stmt = select(*identity).where(doc_index.c.scope_id == scope, match)
        async with self.engine.connect() as c:
            return {tuple(row) for row in await c.execute(stmt)}

    async def doc_index_row(self, scope, document, result):
        return await self.one(doc_index, scope_id=scope, document_id=document, result_id=result)

    async def doc_index_rows(self, keys: list[tuple[str, str, str]]) -> dict[tuple[str, str, str], dict[str, Any]]:
        unique = list(dict.fromkeys(keys))
        if not unique:
            return {}
        stmt = select(doc_index).where(
            tuple_(doc_index.c.scope_id, doc_index.c.document_id, doc_index.c.result_id).in_(unique)
        )
        async with self.engine.connect() as c:
            rows = (await c.execute(stmt)).mappings()
            return {(row["scope_id"], row["document_id"], row["result_id"]): dict(row) for row in rows}

    def _path_prefix_filter(self, column, prefix):
        # LIKE can use a path index. The second predicate enforces Python's
        # startswith semantics on SQLite and on case-insensitive SQL tenants.
        leading = func.substr(column, 1, len(prefix))
        if self.backend != "sqlite":
            leading = cast(leading, BINARY)
        return and_(column.like(f"{_escape_like(prefix)}%", escape="!"), leading == literal(prefix, String))

    async def list_doc_index(
        self,
        scope,
        *,
        prefix=None,
        collection_id=None,
        after_path=None,
        after_doc_id=None,
        after_result_id=None,
        limit=200,
    ):
        stmt = select(doc_index).where(doc_index.c.scope_id == scope)
        if prefix:
            stmt = stmt.where(self._path_prefix_filter(doc_index.c.relative_path, prefix))
        if collection_id:
            stmt = stmt.where(doc_index.c.collection_id == collection_id)
        if after_path is not None:
            if after_doc_id is not None:
                later_doc = doc_index.c.document_id > after_doc_id
                if after_result_id is not None:
                    later_doc = or_(
                        later_doc,
                        and_(doc_index.c.document_id == after_doc_id, doc_index.c.result_id > after_result_id),
                    )
                stmt = stmt.where(
                    or_(
                        doc_index.c.relative_path > after_path, and_(doc_index.c.relative_path == after_path, later_doc)
                    )
                )
            else:
                stmt = stmt.where(doc_index.c.relative_path > after_path)
        stmt = stmt.order_by(doc_index.c.relative_path, doc_index.c.document_id, doc_index.c.result_id).limit(limit)
        async with self.engine.connect() as c:
            return [dict(row) for row in (await c.execute(stmt)).mappings()]

    async def doc_index_by_path(self, scope, collection_id, target_path):
        stmt = select(doc_index).where(
            doc_index.c.scope_id == scope,
            doc_index.c.collection_id == collection_id,
            doc_index.c.relative_path == target_path,
        )
        if self.backend != "sqlite":
            stmt = stmt.where(cast(doc_index.c.relative_path, BINARY) == literal(target_path, String))
        async with self.engine.connect() as c:
            return [dict(row) for row in (await c.execute(stmt)).mappings()]

    async def outline_link_counts(self, scope, document, result, collection, target_hash):
        out_count = (
            select(func.count())
            .select_from(links)
            .where(links.c.scope_id == scope, links.c.source_document_id == document, links.c.result_id == result)
        )
        sources = (
            select(links.c.source_document_id, links.c.result_id, func.count())
            .where(
                links.c.scope_id == scope, links.c.collection_id == collection, links.c.target_path_hash == target_hash
            )
            .group_by(links.c.source_document_id, links.c.result_id)
        )
        async with self.engine.connect() as c:
            return (await c.execute(out_count)).scalar_one(), (await c.execute(sources)).all()

    async def links_out(
        self, scope, document, result, *, path_prefix=None, after_link_id=None, section_keys=None, limit=50
    ):
        stmt = select(links).where(
            links.c.scope_id == scope,
            links.c.source_document_id == document,
            links.c.result_id == result,
        )
        if section_keys is not None:
            # Section identities are exact even on accent-insensitive native collations.
            section = links.c.source_section_key
            if self.backend != "sqlite":
                section = section.collate("utf8mb4_bin")
            stmt = stmt.where(section.in_(section_keys))
        if path_prefix:
            stmt = stmt.where(self._path_prefix_filter(links.c.target_path, path_prefix))
        if after_link_id:
            stmt = stmt.where(links.c.link_id > after_link_id)
        stmt = stmt.order_by(links.c.link_id).limit(limit)
        async with self.engine.connect() as c:
            return [dict(row) for row in (await c.execute(stmt)).mappings()]

    async def links_in(
        self,
        scope,
        collection_id,
        target_path_hash,
        *,
        path_prefix=None,
        after_link_id=None,
        limit=50,
        current_results=None,
    ):
        stmt = select(links).where(
            links.c.scope_id == scope,
            links.c.collection_id == collection_id,
            links.c.target_path_hash == target_path_hash,
        )
        if path_prefix:
            stmt = stmt.join(
                doc_index,
                and_(
                    doc_index.c.scope_id == links.c.scope_id,
                    doc_index.c.document_id == links.c.source_document_id,
                    doc_index.c.result_id == links.c.result_id,
                ),
            ).where(self._path_prefix_filter(doc_index.c.relative_path, path_prefix))
        if after_link_id:
            stmt = stmt.where(links.c.link_id > after_link_id)
        if current_results:
            # Skip stale revisions of known sources. Leave unseen sources for the host's active-head check.
            current = case(current_results, value=links.c.source_document_id, else_=links.c.result_id)
            stmt = stmt.where(links.c.result_id == current)
        stmt = stmt.order_by(links.c.link_id).limit(limit)
        async with self.engine.connect() as c:
            return [dict(row) for row in (await c.execute(stmt)).mappings()]

    async def links_by_anchor(self, scopes, anchor_identifier, *, collection_id=None, path_prefix=None, limit=50):
        if not scopes or not anchor_identifier:
            return []
        stmt = select(links).where(
            links.c.scope_id.in_(scopes),
            links.c.anchor_identifier == anchor_identifier.lower(),
        )
        if collection_id:
            stmt = stmt.where(links.c.collection_id == collection_id)
        if path_prefix:
            stmt = stmt.join(
                doc_index,
                and_(
                    doc_index.c.scope_id == links.c.scope_id,
                    doc_index.c.document_id == links.c.source_document_id,
                    doc_index.c.result_id == links.c.result_id,
                ),
            ).where(
                self._path_prefix_filter(doc_index.c.relative_path, path_prefix),
                self._path_prefix_filter(links.c.target_path, path_prefix),
            )
        stmt = stmt.order_by(links.c.link_id).limit(limit)
        async with self.engine.connect() as c:
            return [dict(row) for row in (await c.execute(stmt)).mappings()]

    async def empty_identifier_docs(self, scopes, identifiers, *, collection_id, path_prefix, limit):
        """Scan empty documents once and keep independent budgets for each identifier."""
        di = doc_index.c
        if self.backend == "sqlite":
            values = func.json_each(di.identifiers_json).table_valued("value")
            identifier = values.c.value
            source = doc_index.join(values, identifier.in_(identifiers))
            empty = func.json_array_length(di.outline_json) == literal_column("0")
        else:
            values = union_all(*(select(literal(ident).label("value")) for ident in identifiers)).subquery()
            identifier = values.c.value
            source = doc_index.join(values, func.json_contains(di.identifiers_json, func.json_quote(identifier)) == 1)
            empty = func.json_length(di.outline_json) == 0
        order = (di.scope_id, di.document_id, di.result_id)
        stmt = (
            select(*order, di.relative_path, identifier.label("identifier"))
            .select_from(source)
            .where(di.scope_id.in_(scopes), empty)
        )
        if collection_id:
            stmt = stmt.where(di.collection_id == collection_id)
        if path_prefix:
            stmt = stmt.where(self._path_prefix_filter(di.relative_path, path_prefix))
        if len(identifiers) == 1:
            # A window would rank all matches before applying the single budget.
            stmt = stmt.order_by(*order).limit(limit)
        else:
            rank = func.row_number().over(partition_by=identifier, order_by=order).label("position")
            ranked = stmt.add_columns(rank).subquery()
            stmt = select(ranked).where(ranked.c.position <= limit).order_by(ranked.c.position)
        result = {ident: [] for ident in identifiers}
        async with self.engine.connect() as c:
            for row in (await c.execute(stmt)).mappings():
                result[row["identifier"]].append(dict(row))
        return result

    async def fts_rows_for_token(self, scopes, exact_token, *, collection_id=None, path_prefix=None, limit=100):
        """Batched exact-token probe in FTS index for per-identifier signal verification."""
        if not scopes or not exact_token:
            return []
        params = {f"s{i}": value for i, value in enumerate(scopes)}
        scope_sql = ",".join(":" + key for key in params)
        params["limit"] = limit
        filter_join = ""
        filter_where = ""
        if path_prefix or collection_id:
            filter_join = (
                " JOIN pc_knowledge_base_doc_index di "
                "ON di.scope_id=c.scope_id AND di.document_id=c.document_id AND di.result_id=c.result_id"
            )
            if path_prefix:
                params["path_prefix"] = f"{_escape_like(path_prefix)}%"
                filter_where += " AND di.relative_path LIKE :path_prefix ESCAPE '!'"
                params["path_prefix_raw"] = path_prefix
                params["path_prefix_len"] = len(path_prefix)
                leading = "substr(di.relative_path, 1, :path_prefix_len)"
                if self.backend != "sqlite":
                    leading = f"CAST({leading} AS BINARY)"
                filter_where += f" AND {leading} = :path_prefix_raw"
            if collection_id:
                params["collection_id"] = collection_id
                filter_where += " AND di.collection_id = :collection_id"
        async with self.engine.connect() as c:
            if self.backend == "sqlite":
                params["query"] = '"' + exact_token.replace('"', '""') + '"'
                sql = (
                    f"SELECT c.scope_id, c.document_id, c.result_id, c.chunk_id, c.text "
                    f"FROM kb_fts JOIN pc_knowledge_base_chunks c ON c.row_id=kb_fts.row_id{filter_join} "
                    f"WHERE kb_fts MATCH :query AND c.scope_id IN ({scope_sql}){filter_where} "
                    f"ORDER BY c.row_id LIMIT :limit"
                )
            else:
                params["query"] = exact_token
                sql = (
                    f"SELECT c.scope_id, c.document_id, c.result_id, c.chunk_id, c.text "
                    f"FROM kb_search s JOIN pc_knowledge_base_chunks c ON c.row_id=s.row_id{filter_join} "
                    f"WHERE s.scope_id IN ({scope_sql}){filter_where} "
                    f"AND MATCH(s.tokens) AGAINST(:query IN NATURAL LANGUAGE MODE) > 0 "
                    f"ORDER BY s.row_id LIMIT :limit"
                )
            return [dict(row) for row in (await c.execute(text(sql), params)).mappings()]

    async def candidates(  # noqa: C901
        self, scopes, query, vector, mode, limit, *, path_prefix=None, collection_id=None, document_revision=None
    ):
        if not scopes:
            return []
        params = {f"s{i}": value for i, value in enumerate(scopes)}
        scope_sql = ",".join(":" + key for key in params)
        params["limit"] = limit

        filter_join = ""
        filter_where = ""
        if path_prefix or collection_id:
            filter_join = (
                " JOIN pc_knowledge_base_doc_index di "
                "ON di.scope_id=c.scope_id AND di.document_id=c.document_id AND di.result_id=c.result_id"
            )
            if path_prefix:
                params["path_prefix"] = f"{_escape_like(path_prefix)}%"
                filter_where += " AND di.relative_path LIKE :path_prefix ESCAPE '!'"
                params["path_prefix_raw"] = path_prefix
                params["path_prefix_len"] = len(path_prefix)
                leading = "substr(di.relative_path, 1, :path_prefix_len)"
                if self.backend != "sqlite":
                    leading = f"CAST({leading} AS BINARY)"
                filter_where += f" AND {leading} = :path_prefix_raw"
            if collection_id:
                params["collection_id"] = collection_id
                filter_where += " AND di.collection_id = :collection_id"

        if document_revision is not None:
            params["document"], params["result"] = document_revision
            filter_where += " AND c.document_id = :document AND c.result_id = :result"

        ranks: dict[str, float] = {}

        query_tokens = tokens(query) if mode != "vector" else ""

        async with self.engine.connect() as c:
            if query_tokens:
                if self.backend == "sqlite":
                    params["query"] = " OR ".join('"' + term.replace('"', '""') + '"' for term in query_tokens.split())
                    sql = _sqlite_ranked_fts(scope_sql, filter_join, filter_where, pinned=document_revision is not None)
                else:
                    params["query"] = query_tokens
                    if filter_where:
                        sql = (
                            f"SELECT c.row_id FROM kb_search s "
                            f"JOIN pc_knowledge_base_chunks c ON c.row_id=s.row_id{filter_join} "
                            f"WHERE s.scope_id IN ({scope_sql}){filter_where} "
                            f"AND MATCH(s.tokens) AGAINST(:query IN NATURAL LANGUAGE MODE) > 0 "
                            f"ORDER BY MATCH(s.tokens) AGAINST(:query IN NATURAL LANGUAGE MODE) DESC,c.row_id LIMIT :limit"
                        )
                    else:
                        sql = (
                            f"SELECT row_id FROM kb_search WHERE scope_id IN ({scope_sql}) "
                            f"AND MATCH(tokens) AGAINST(:query IN NATURAL LANGUAGE MODE) > 0 "
                            f"ORDER BY MATCH(tokens) AGAINST(:query IN NATURAL LANGUAGE MODE) DESC,row_id LIMIT :limit"
                        )
                for rank, row in enumerate(await c.execute(text(sql), params), 1):
                    ranks[row[0]] = ranks.get(row[0], 0.0) + 1 / (60 + rank)

                # Dedicated exact-identifier short-hash channel with fixed selectivity threshold (<50)
                # decoupled from refill candidate_limit so selectivity never drifts across refill rounds.
                query_ids = [
                    ident
                    for ident in extract_identifiers(query)
                    if not (ident.isdigit() and 1990 <= int(ident) <= 2099)
                ]
                if query_ids:
                    id_tokens = [identifier_token(ident) for ident in query_ids]
                    if self.backend == "sqlite":
                        id_params = {**params, "query": " OR ".join(f'"{t}"' for t in id_tokens), "limit": 51}
                        id_sql = sql
                    else:
                        id_params = {**params, "id_limit": 51, "id_query": " ".join(id_tokens)}
                        if filter_where:
                            id_sql = (
                                f"SELECT c.row_id FROM kb_search s "
                                f"JOIN pc_knowledge_base_chunks c ON c.row_id=s.row_id{filter_join} "
                                f"WHERE s.scope_id IN ({scope_sql}){filter_where} "
                                f"AND MATCH(s.tokens) AGAINST(:id_query IN NATURAL LANGUAGE MODE) > 0 "
                                f"ORDER BY MATCH(s.tokens) AGAINST(:id_query IN NATURAL LANGUAGE MODE) DESC,c.row_id LIMIT :id_limit"
                            )
                        else:
                            id_sql = (
                                f"SELECT row_id FROM kb_search WHERE scope_id IN ({scope_sql}) "
                                f"AND MATCH(tokens) AGAINST(:id_query IN NATURAL LANGUAGE MODE) > 0 "
                                f"ORDER BY MATCH(tokens) AGAINST(:id_query IN NATURAL LANGUAGE MODE) DESC,row_id LIMIT :id_limit"
                            )
                    id_rows = list(await c.execute(text(id_sql), id_params))
                    if len(id_rows) < 50:
                        for rank, row in enumerate(id_rows, 1):
                            ranks[row[0]] = ranks.get(row[0], 0.0) + 1 / (60 + rank)

            if mode != "fts":
                if self.backend == "sqlite":
                    params["vector"] = struct.pack(f"<{len(vector)}f", *vector)
                    sql = (
                        f"SELECT c.row_id FROM pc_knowledge_base_chunks c{filter_join} "
                        f"WHERE c.scope_id IN ({scope_sql}){filter_where} "
                        f"ORDER BY vec_distance_cosine(c.embedding,:vector),c.row_id LIMIT :limit"
                    )
                else:
                    params["vector"] = canonical(vector)
                    if filter_where:
                        sql = (
                            f"SELECT c.row_id FROM kb_search s "
                            f"JOIN pc_knowledge_base_chunks c ON c.row_id=s.row_id{filter_join} "
                            f"WHERE s.scope_id IN ({scope_sql}){filter_where} "
                            f"AND cosine_distance(s.embedding,:vector) IS NOT NULL "
                            f"ORDER BY cosine_distance(s.embedding,:vector),c.row_id LIMIT :limit"
                        )
                    else:
                        sql = (
                            f"SELECT row_id FROM kb_search WHERE scope_id IN ({scope_sql}) "
                            f"ORDER BY cosine_distance(embedding,:vector),row_id LIMIT :limit"
                        )
                for rank, row in enumerate(await c.execute(text(sql), params), 1):
                    ranks[row[0]] = ranks.get(row[0], 0.0) + 1 / (60 + rank)

            if not ranks:
                return []
            found = (await c.execute(select(chunks).where(chunks.c.row_id.in_(ranks)))).mappings()
            return sorted(
                [{**dict(row), "score": ranks[row["row_id"]]} for row in found],
                key=lambda r: (-r["score"], r["row_id"]),
            )
