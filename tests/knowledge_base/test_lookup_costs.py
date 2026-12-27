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

"""Query budgets for common empty-document names and historical incoming links."""

import asyncio
import hashlib
import sys
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import event, insert

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.store import doc_index, links

from tests.knowledge_base import test_retrieval_optimization as fixtures


def capture_queries(store, fragment):
    queries = []

    @event.listens_for(store.engine.sync_engine, "before_cursor_execute")
    def observe(conn, cursor, statement, params, context, many):
        if fragment in statement and statement.startswith("SELECT"):
            queries.append((statement, params))

    return queries


async def assert_ordered_lookup(store, query, index):
    sql, params = query
    async with store.engine.connect() as conn:
        plan = await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)
        details = [row[-1] for row in plan]
    assert any(index in detail for detail in details), details
    assert not any("TEMP B-TREE" in detail for detail in details), details


def test_common_empty_name_stops_at_limit_and_multiple_names_share_one_scan(tmp_path):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (_, store, ingest):
            await ingest("sample", "c", "release_notes.md", "")
            sample = (await store.list_doc_index("s1"))[0]
            async with store.engine.begin() as conn:
                await conn.execute(
                    insert(doc_index),
                    [
                        {
                            **sample,
                            "document_id": f"d{i:04}",
                            "relative_path": f"docs/{i}/release_notes.md",
                            "identifiers_json": ["release_notes", "second_name"] if i >= 1900 else ["release_notes"],
                        }
                        for i in reversed(range(2000))
                    ],
                )
            queries = capture_queries(store, "json_array_length")
            filters = {"collection_id": "c", "path_prefix": "docs/", "limit": 100}
            single = await store.empty_identifier_docs(["s1"], ["release_notes"], **filters)
            assert [row["document_id"] for row in single["release_notes"]] == [f"d{i:04}" for i in range(100)]
            assert len(queries) == 1
            assert "LIMIT" in queries[0][0]
            await assert_ordered_lookup(store, queries[0], "kb_empty_docs")

            batch = await store.empty_identifier_docs(["s1"], ["release_notes", "second_name", "missing"], **filters)
            assert len(queries) == 2
            assert [row["document_id"] for row in batch["release_notes"]] == [f"d{i:04}" for i in range(100)]
            assert [row["document_id"] for row in batch["second_name"]] == [f"d{i}" for i in range(1900, 2000)]
            assert not batch["missing"]

    asyncio.run(scenario())


def test_incoming_links_skip_history_but_keep_current_and_unseen_sources(tmp_path):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("target", "c", "target.md", "# RareQuery")
            await ingest("src", "c", "src.md", "[current](target.md)")
            link = (await store.links_in("s1", "c", hashlib.sha256(b"target.md").hexdigest()))[0]
            async with store.engine.begin() as conn:
                # Simulate upgrading a previous installation with the unordered target index.
                await conn.exec_driver_sql("DROP INDEX IF EXISTS kb_links_target_order")
                await conn.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS kb_links_target ON pc_knowledge_base_links"
                    "(scope_id, collection_id, target_path_hash)"
                )
                await conn.execute(
                    insert(links),
                    [
                        {
                            **link,
                            "link_id": f"{i:064x}",
                            "result_id": f"old-{i}",
                            "source_document_id": "deleted" if i % 2 else "src",
                        }
                        for i in range(2000)
                    ],
                )
            await store.initialize()
            queries = capture_queries(store, "pc_knowledge_base_links.target_path_hash =")

            async def expand():
                queries.clear()
                hits, _ = await kb.search_with_signals(["s1"], "RareQuery", "fts", 1, expand_links=1)
                assert len(queries) <= 2
                return hits[0]

            hit = await expand()
            assert [row["anchor_text"] for row in hit["related_links"]] == ["current"]
            assert not hit["links_truncated"]
            for query in queries:
                await assert_ordered_lookup(store, query, "kb_links_target_order")

            await ingest("src", "c", "src.md", "no longer links")
            hit = await expand()
            assert not hit["related_links"] and not hit["links_truncated"]

            await ingest("other", "c", "other.md", "\n\n".join(f"[l{i}](target.md#{i})" for i in range(11)))
            hit = await expand()
            assert len(hit["related_links"]) == 10 and hit["links_truncated"]
            assert {row["source_document_id"] for row in hit["related_links"]} == {"other"}

            request = SimpleNamespace(
                scope_id="s1",
                path_params={"document_id": "target", "revision": "1"},
                query={"direction": ["in"], "limit": ["10"]},
            )
            queries.clear()
            first = await kb.kb_list_links(request)
            assert len(queries) <= 2
            request.query["cursor"] = [first["next_cursor"]]
            last = await kb.kb_list_links(request)
            assert len(last["items"]) == 1 and not last["truncated"]
            assert len({row["link_id"] for row in first["items"] + last["items"]}) == 11

    asyncio.run(scenario())
