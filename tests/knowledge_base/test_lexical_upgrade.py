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

"""Regression tests for upgrading persisted document-identifier postings."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select, text

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base import store as store_module
from pc_knowledge_base.content import build_index_text, identifier_token
from pc_knowledge_base.store import chunks, doc_index

from powercontext.builtin.plugins.storage import SQLitePluginStorage
from tests.knowledge_base.test_retrieval_optimization import indexed_library


def test_persisted_lexical_upgrade_is_resumable_and_searchable(tmp_path, monkeypatch):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            folder = "very_long_directory_prefix_for_truncation_test"
            idents = ["db.orders_daily_metric_v2", "db.refunds_daily_metric_v2"]
            for i, ident in enumerate(idents):
                await ingest(f"doc{i}", "c", f"{folder}/{ident}.md", "# Overview\n\nPlain body.\n")

            # Recreate the former schema and postings, including the missing
            # hashes in both copies of the lexical text. Preserve the vectors.
            async with store.engine.begin() as conn:
                original = (await conn.execute(select(chunks).order_by(chunks.c.row_id))).mappings().all()
                for row in original:
                    ident = idents[int(row["document_id"][-1])]
                    text_for_index = build_index_text(
                        f"{folder}/{ident}.md", "Overview", row["details"]["heading_path"], row["text"]
                    )
                    old = store_module.tokens(text_for_index)
                    assert identifier_token(ident) not in old.split()
                    for table in ("pc_knowledge_base_chunks", "kb_fts"):
                        await conn.execute(
                            text(f"UPDATE {table} SET tokens=:tokens WHERE row_id=:id"),  # noqa: S608
                            {"tokens": old, "id": row["row_id"]},
                        )
                await conn.execute(text("DROP INDEX kb_doc_index_lexical"))
                await conn.execute(text("ALTER TABLE pc_knowledge_base_doc_index DROP COLUMN lexical_version"))

            for ident in idents:
                assert not await store.fts_rows_for_token(["s1"], identifier_token(ident), limit=10)

            monkeypatch.setattr(store_module, "_LEXICAL_UPGRADE_BATCH", 1)
            updates = 0

            def interrupt_second_batch(connection, cursor, statement, parameters, context, executemany):
                nonlocal updates
                if statement.startswith("UPDATE kb_fts "):
                    updates += 1
                    if updates == 2:
                        raise RuntimeError("simulated interruption")  # noqa: TRY003

            engine = store.engine.sync_engine
            event.listen(engine, "before_cursor_execute", interrupt_second_batch)
            try:
                with pytest.raises(RuntimeError, match="simulated interruption"):
                    await store.initialize()
            finally:
                event.remove(engine, "before_cursor_execute", interrupt_second_batch)

            tree_request = SimpleNamespace(scope_id="s1", query={})
            assert (await kb.kb_list_tree(tree_request))["index_coverage"] == "partial"
            signals = await kb._probe_identifier_signals(["s1"], idents[1], "fts", {})
            assert signals[0]["status"] == "unverified"
            assert await store.fts_rows_for_token(["s1"], identifier_token(idents[0]), limit=10)
            assert not await store.fts_rows_for_token(["s1"], identifier_token(idents[1]), limit=10)

            await asyncio.gather(store.initialize(), store.initialize())
            assert (await kb.kb_list_tree(tree_request))["index_coverage"] == "complete"
            for i, ident in enumerate(idents):
                _, signals = await kb.search_with_signals(["s1"], ident, "fts", 5, include_identifier_signals=True)
                assert signals[0]["status"] == "resolved_object"
                assert [item["document_id"] for item in signals[0]["candidates"]] == [f"doc{i}"]
            async with store.engine.connect() as conn:
                restored = (await conn.execute(select(chunks).order_by(chunks.c.row_id))).mappings().all()
                assert restored == original
                fts = dict((await conn.execute(text("SELECT row_id,tokens FROM kb_fts"))).tuples().all())
                assert fts == {row["row_id"]: row["tokens"] for row in original}
                versions = (await conn.execute(select(doc_index.c.lexical_version))).scalars().all()
                assert versions == [store_module._LEXICAL_VERSION] * len(idents)

    asyncio.run(scenario())


def test_two_sqlite_instances_upgrade_the_same_legacy_database(tmp_path):
    async def scenario():
        path = tmp_path / "legacy.db"
        first, second = SQLitePluginStorage(path), SQLitePluginStorage(path)
        try:
            a, b = (store_module.Store(storage, 2) for storage in (first, second))
            await a.initialize()
            await a.prepare(
                "s",
                "old",
                "r",
                [{"chunk_id": "c", "text": "evidence", "heading_path": [], "locator": {}}],
                [[1.0, 0.0]],
            )
            async with a.engine.begin() as c:
                for stmt in (
                    "DROP TABLE pc_knowledge_base_doc_index",
                    "DROP TABLE pc_knowledge_base_links",
                    "DROP INDEX kb_chunk_row_scope",
                ):
                    await c.execute(text(stmt))
            await asyncio.gather(a.initialize(), b.initialize())
            assert (await b.blocks("s", "old", "r"))[0]["text"] == "evidence"
            async with a.engine.connect() as c:
                assert (
                    await c.scalar(
                        text(
                            "SELECT count(*) FROM sqlite_master WHERE name IN ('pc_knowledge_base_doc_index','pc_knowledge_base_links','kb_chunk_row_scope')"
                        )
                    )
                    == 3
                )
        finally:
            await first.aclose()
            await second.aclose()

    asyncio.run(scenario())


def test_current_sqlite_database_initializes_while_another_instance_holds_writer(tmp_path):
    async def scenario():
        path = tmp_path / "current.db"
        first, second = SQLitePluginStorage(path), SQLitePluginStorage(path)
        try:
            a, b = (store_module.Store(storage, 2) for storage in (first, second))
            await a.initialize()
            async with a.engine.begin() as writer:
                await writer.execute(text("BEGIN IMMEDIATE"))
                async with b.engine.connect() as reader:
                    await reader.execute(text("PRAGMA busy_timeout=50"))
                await b.initialize()
        finally:
            await first.aclose()
            await second.aclose()

    asyncio.run(scenario())
