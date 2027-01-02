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

"""Tests for RFC knowledge_base_retrieval_optimization: TableBlock, doc_index, links, dual-track FTS, and signals."""
# ruff: noqa: C901, RUF001, TRY003

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from markdown_it import MarkdownIt
from sqlalchemy import insert, text

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.content import (
    assign_section_keys,
    extract_high_confidence_identifiers,
    extract_markdown_links,
    identifier_token,
    parse,
)
from pc_knowledge_base.models import identity
from pc_knowledge_base.service import KnowledgeBase
from pc_knowledge_base.store import Store, _sqlite_ranked_fts, doc_index

from powercontext.builtin.persistence.oceanbase.profile import OceanBaseConfig
from powercontext.builtin.plugins.storage import SQLitePluginStorage, sql_plugin_storage


def test_empty_heading_eliminated_and_table_rows_inherit_headers():
    body = (
        "# 任务 41010\n\n"
        "## 输入表\n\n"
        "| 表 | 用途 | 过滤/分区 |\n"
        "| :--- | :--- | :--- |\n"
        "| [llm_dwb.dwb_experiment_assign_1d_tm](../tables/dwb.dwb_experiment_assign_1d_tm.md) | 主表（实验分流明细，提供实验版本与用户名单） | dt = '${date}'，且 status = 1 |\n"
        "| [llm_dws.dws_user_action_summary_1d](../tables/dws.dws_user_action_summary_1d.md) | 关联表（用户行为汇总，提供 gmv / order_cnt / pv_cnt 等指标原始值） | dt = '${date}'，按 user_id 左关联 |\n"
    )
    chunks = parse(body.encode(), "tasks/41010.md", {"max_chars": 260, "overlap": 40})
    # No standalone empty heading chunk "## 输入表"
    assert not any(c["text"].strip() == "## 输入表" for c in chunks)
    # Every table chunk inherits headers
    table_chunks = [c for c in chunks if c.get("table_id")]
    assert len(table_chunks) >= 2
    for tc in table_chunks:
        assert "| 表 | 用途 | 过滤/分区 |" in tc["text"] or "表:" in tc["text"]
    assert any(tc.get("synthetic_prefix") for tc in table_chunks[1:])


def test_oversized_single_table_row_splits_with_key_anchor_and_provenance():
    long_row = (
        "| llm_dm_ds.dm_experiment_metric_1d | metric_value | decimal(18,4) | 指标值 | "
        "llm_dws.dws_user_action_summary_1d.gmv<br/>"
        "llm_dws.dws_user_action_summary_1d.order_cnt<br/>"
        "llm_dws.dws_user_action_summary_1d.pv_cnt<br/>"
        "llm_dws.dws_user_action_summary_1d.user_id | "
        "按 experiment_id + version_id 聚合：gmv 取 sum，order_cnt 取 sum，pv_cnt 取 sum，uv 取 count(distinct user_id)；关联不上记 0 |"
    )
    body = (
        "## 字段血缘\n\n"
        "| 输出表 | 字段 | 类型 | 含义 | 来源字段 | 加工逻辑 |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
        f"{long_row}\n"
    )
    chunks = parse(body.encode(), "tasks/41010.md", {"max_chars": 220, "overlap": 40})
    assert len(chunks) >= 2
    assert all(len(c["text"]) <= 220 for c in chunks)
    assert all(c["row_id"] == "t0:r0" for c in chunks)
    assert all(c["part_total"] == len(chunks) for c in chunks)
    assert [c["part_index"] for c in chunks] == list(range(len(chunks)))
    assert all(c["synthetic_prefix"] is True for c in chunks)
    # Key column anchor preserved across parts
    assert all("metric_value" in c["text"] for c in chunks)


def test_per_row_complaint_table_chunks_each_row_independently():
    rows = "\n".join(
        f"| C{i:03d} | 高速费漏算场景{i} | 核对ETC票据并外呼乘客 | 平台先行垫付核销 | 规范§3.{i} |" for i in range(1, 6)
    )
    body = (
        "# 用户投诉处理记录\n\n"
        "## 投诉明细\n\n"
        "| 编号 | 投诉原因 | 处理过程 | 处理结果 | 参考依据 |\n"
        "| :--- | :--- | :--- | :--- | :--- |\n"
        f"{rows}\n"
    )
    chunks = parse(
        body.encode(),
        "complaints/2026-11.md",
        {"max_chars": 360, "overlap": 0, "table_row_mode": "per_row"},
    )
    table_chunks = [c for c in chunks if c.get("table_id")]
    assert len(table_chunks) == 5
    assert all(c["table_row_mode"] == "per_row" for c in table_chunks)
    assert all("| 编号 | 投诉原因 |" in c["text"] for c in table_chunks)


def test_short_hash_token_prevents_fts5_underscore_prefix_collision(tmp_path):
    async def scenario():
        storage = SQLitePluginStorage(tmp_path / "fts.db")
        store = Store(storage, 2)
        await store.initialize()
        try:
            target_id = "dm_ds.dm_experiment_metric_1d"
            distractor_id = "dm_ds.dm_experiment_metric_1d_exp0101"
            assert identifier_token(target_id) != identifier_token(distractor_id)
            assert "_" not in identifier_token(target_id)
            assert len(identifier_token(target_id)) == 14

            b_dist = {
                "chunk_id": "c1",
                "text": f"表 {distractor_id} 字段 metric_value bigint",
                "heading_path": [],
                "locator": {},
                "manually_modified": False,
            }
            b_tgt = {
                "chunk_id": "c2",
                "text": f"表 {target_id} 字段 metric_value decimal(18,4)",
                "heading_path": [],
                "locator": {},
                "manually_modified": False,
            }
            await store.prepare("s1", "d_dist", "r1", [b_dist], [[1.0, 0.0]])
            await store.prepare("s1", "d_tgt", "r2", [b_tgt], [[1.0, 0.0]])

            exact_rows = await store.fts_rows_for_token(["s1"], identifier_token(target_id))
            assert [r["document_id"] for r in exact_rows] == ["d_tgt"]
        finally:
            await storage.aclose()

    asyncio.run(scenario())


def test_high_confidence_identifiers_exclude_plain_numbers():
    q = "2026年遇到404报错的100条用户投诉，涉及 dm_ds.dm_experiment_metric_1d_bak 和 order_status_code"
    high_conf = extract_high_confidence_identifiers(q)
    assert high_conf == ["dm_ds.dm_experiment_metric_1d_bak", "order_status_code"]
    assert "2026" not in high_conf
    assert "404" not in high_conf
    assert "100" not in high_conf


def test_links_and_collection_isolation_and_4state_signals_and_fts_offline(tmp_path):
    class FakeArtifact:
        def __init__(self, doc_id, rev, state, content):
            self.ref = SimpleNamespace(
                artifact_id=doc_id,
                revision=rev,
                model_dump=lambda mode="json": {"artifact_id": doc_id, "revision": rev},
            )
            self.lifecycle_state = state
            self.content = content

    class FakeReads:
        def __init__(self, store_map):
            self._map = store_map

        async def get(self, doc_id, revision=None):
            entry = self._map.get(doc_id)
            if entry is None:
                return None
            if revision is not None:
                return entry.get(revision)
            # Latest revision
            return entry[max(entry)]

        async def list(self, *, states, cursor, limit):
            docs = [versions[max(versions)] for versions in self._map.values()]
            return SimpleNamespace(items=docs, next_cursor=None)

    class FakeCtx:
        def __init__(self, artifacts):
            self._artifacts = artifacts

        def reads(self, scope):
            return FakeReads(self._artifacts.get(scope, {}))

    class FlakyEmbedding:
        profile = "test-emb-v1"
        dimension = 2
        fail = False

        def __init__(self):
            self.calls: list[int] = []

        async def embed(self, values, query=False):
            if self.fail:
                raise RuntimeError("embedding provider offline")
            self.calls.append(len(values))
            return [[1.0, 0.0] for _ in values]

    async def scenario():
        storage = SQLitePluginStorage(tmp_path / "kb.db")
        store = Store(storage, 2)
        await store.initialize()
        artifacts: dict[str, dict[str, dict[int, FakeArtifact]]] = {"s1": {}}
        emb = FlakyEmbedding()
        kb = KnowledgeBase(FakeCtx(artifacts), store, None, emb)
        try:

            async def ingest(doc_id, coll_id, rel_path, body, rev=1, prior_res=None):
                blocks = parse(body.encode(), rel_path, {"max_chars": 360, "overlap": 40})
                manifest = await kb.prepare(
                    "s1",
                    doc_id,
                    {
                        "relative_path": rel_path,
                        "collection_id": coll_id,
                        "original_source": {"kind": "local", "path": rel_path},
                    },
                    blocks,
                    prior_result_id=prior_res,
                )
                art = FakeArtifact(doc_id, rev, "active", manifest)
                artifacts["s1"].setdefault(doc_id, {})[rev] = art
                return manifest

            # Two collections with IDENTICAL relative_path "tables/orders.md"
            m_rel_tbl = await ingest(
                "doc_rel_tbl",
                "release",
                "tables/orders.md",
                "# 表 prod.orders\n\n## 字段\n\n| 字段 | 类型 |\n| :--- | :--- |\n| amount | decimal(18,2) |\n",
            )
            await ingest(
                "doc_drf_tbl",
                "draft",
                "tables/orders.md",
                "# 表 draft.orders\n\n## 字段\n\n| 字段 | 类型 |\n| :--- | :--- |\n| amount | bigint |\n",
            )
            await ingest(
                "doc_rel_task",
                "release",
                "tasks/t1.md",
                "# 任务 41010\n\n## 输出表\n\n- [llm_prod.orders](../tables/orders.md#字段)\n",
            )
            await ingest(
                "doc_notes", "release", "notes/warn.md", "# 发布说明\n\n请勿使用已下线的 legacy.orders_bak 表。\n"
            )

            # 1. Collection isolation: links_out from release task resolves ONLY to release tables/orders.md
            hits, signals = await kb.search_with_signals(
                ["s1"],
                "llm_prod.orders 属于哪个任务？",
                "hybrid",
                5,
                expand_links=1,
                include_identifier_signals=True,
            )
            assert any(h["document"]["artifact_id"] == "doc_rel_task" for h in hits)
            sig = next(s for s in signals if s["identifier"] == "llm_prod.orders")
            assert sig["status"] == "resolved_object"
            assert [c["document_id"] for c in sig["candidates"]] == ["doc_rel_tbl"]

            # Default hot path (include_identifier_signals=False) skips signal probing
            _, sig_default = await kb.search_with_signals(["s1"], "llm_prod.orders 属于哪个任务？", "fts", 5)
            assert sig_default == []

            # 2. 4-state signals: text_mention_only vs not_found vs unverified (vector mode)
            _, sig_mention = await kb.search_with_signals(
                ["s1"], "legacy.orders_bak 怎么用？", "fts", 5, include_identifier_signals=True
            )
            assert sig_mention[0]["status"] == "text_mention_only"

            _, sig_missing = await kb.search_with_signals(
                ["s1"], "prod.nonexistent_table_bak 的产出任务？", "fts", 5, include_identifier_signals=True
            )
            assert sig_missing[0]["status"] == "not_found"

            _, sig_vec = await kb.search_with_signals(
                ["s1"], "prod.nonexistent_table_bak 的产出任务？", "vector", 5, include_identifier_signals=True
            )
            assert sig_vec[0]["status"] == "unverified"

            # 3. FTS succeeds even when embedding provider is offline!
            emb.fail = True
            fts_hits, _ = await kb.search_with_signals(["s1"], "prod.orders amount", "fts", 5)
            assert any(h["document"]["artifact_id"] == "doc_rel_tbl" for h in fts_hits)
            with pytest.raises(RuntimeError, match="offline"):
                await kb.search_with_signals(["s1"], "prod.orders amount", "vector", 5)

            # 4. Incremental vector reuse when doc is re-prepared with unchanged chunks
            emb.fail = False
            emb.calls.clear()
            await ingest(
                "doc_rel_tbl",
                "release",
                "tables/orders.md",
                "# 表 prod.orders\n\n## 字段\n\n| 字段 | 类型 |\n| :--- | :--- |\n| amount | decimal(18,2) |\n",
                rev=2,
                prior_res=m_rel_tbl["result_id"],
            )
            # Zero new embeddings needed when content hash matches!
            assert emb.calls == []
        finally:
            await storage.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["per_row", "packed"])
def test_oversized_rows_keep_distinct_column_meanings(mode):
    before = "Payments to suppliers BEFORE taxes in reporting currency"
    after = "Payments to suppliers AFTER taxes in reporting currency"
    source = f"| {before} | {after} |\n| --- | --- |\n| {'adjustment ' * 40} | 80 |"
    chunks = parse(source.encode(), "audit.md", {"max_chars": 360, "overlap": 0, "table_row_mode": mode})
    assert all(len(chunk["text"]) <= 360 for chunk in chunks)
    assert any(f"{before}: adjustment" in chunk["text"] for chunk in chunks)
    assert any(f"{after}: 80" in chunk["text"] for chunk in chunks)


def test_ambiguous_headers_longer_than_a_chunk_keep_their_column_and_value():
    headers = [f"{'X' * 90} {word} {'Y' * 90}" for word in ("BEFORE", "AFTER")]
    source = f"| {headers[0]} | {headers[1]} |\n| --- | --- |\n| 25 | 80 |"
    chunks = parse(source.encode(), "audit.md", {"max_chars": 80, "overlap": 0})
    assert all(len(chunk["text"]) <= 80 for chunk in chunks)
    for number, (header, value) in enumerate(zip(headers, ("25", "80"), strict=True), start=1):
        prefix = f"Column {number}: "
        pieces = [
            part.removeprefix(prefix)
            for chunk in chunks
            for part in chunk["text"].split(" | ")
            if part.startswith(prefix)
        ]
        assert "".join(pieces) == f"{header}: {value}"


def test_oversized_table_header_terminates_cleanly():
    body = "| id | " + "h" * 400 + " |\n| --- | --- |\n| key | value |\n"
    chunks = parse(body.encode(), "wide.md", {"max_chars": 360, "overlap": 40})
    assert len(chunks) >= 1
    assert all(len(c["text"]) <= 360 for c in chunks)
    assert any("value" in c["text"] for c in chunks)


@asynccontextmanager
async def indexed_library(tmp_path, storage=None):
    class FakeArtifact:
        def __init__(self, doc_id, rev, content):
            self.ref = SimpleNamespace(
                artifact_id=doc_id,
                revision=rev,
                model_dump=lambda mode="json": {"artifact_id": doc_id, "revision": rev},
            )
            self.lifecycle_state = "active"
            self.content = content

    class FakeReads:
        def __init__(self, docs):
            self._docs = docs

        async def get(self, doc_id, revision=None):
            entry = self._docs.get(doc_id)
            if not entry:
                return None
            return entry.get(revision) if revision is not None else entry[max(entry)]

        async def list(self, *, states, cursor, limit):
            ids = sorted(doc_id for doc_id in self._docs if cursor is None or doc_id > cursor)
            active = [head for key in ids if (head := await self.get(key)).lifecycle_state in states]
            return SimpleNamespace(
                items=active[:limit], next_cursor=active[limit - 1].ref.artifact_id if len(active) > limit else None
            )

    class FakeCtx:
        def __init__(self, docs):
            self._docs = docs

        def reads(self, scope):
            return FakeReads(self._docs.get(scope, {}))

    class StubEmbed:
        profile = "stub-v1"
        dimension = 2

        async def embed(self, values, query=False):
            return [[1.0, 0.0] for _ in values]

    if storage is None:
        storage = SQLitePluginStorage(tmp_path / "pag.db")
    store = Store(storage, 2)
    await store.initialize()
    await store.add_resource(
        "s1",
        "scope",
        "settings",
        {"chunking": {"max_chars": 360, "overlap": 40}, "embedding_profile": "stub-v1"},
        "sp1",
    )
    docs: dict[str, dict[str, dict[int, FakeArtifact]]] = {"s1": {}}
    kb = KnowledgeBase(FakeCtx(docs), store, None, StubEmbed())
    try:

        async def ingest(doc_id, coll_id, rel_path, body, **chunking):
            blocks = parse(body.encode(), rel_path, {"max_chars": 360, "overlap": 40, **chunking})
            manifest = await kb.prepare(
                "s1",
                doc_id,
                {"relative_path": rel_path, "collection_id": coll_id, "original_source": {"kind": "local"}},
                blocks,
            )
            docs["s1"][doc_id] = {1: FakeArtifact(doc_id, 1, manifest)}

        yield kb, store, ingest
    finally:
        await storage.aclose()


def test_populated_library_rejects_an_incompatible_deployment_and_recovers(tmp_path):
    async def scenario():
        storage = SQLitePluginStorage(tmp_path / "library.db")
        async with indexed_library(tmp_path, storage) as (kb, store, ingest):
            await ingest("manual", "c", "guide.md", "Back up the database before deployment.")
            hits, _ = await kb.search_with_signals(["s1"], "database", "vector", 1)
            assert hits[0]["relative_path"] == "guide.md"
            result = (await store.rows(doc_index, scope_id="s1"))[0]["result_id"]
            original = await store.cached_vectors("s1", "manual", result, embedding_profile="stub-v1")
            assert list(original.values()) == [[1.0, 0.0]]

            # The legacy store only has per-scope and document profiles. A failed
            # upgrade must not bind the deployment to the wrong model.
            with pytest.raises(RuntimeError, match="POWERCONTEXT_KB_MODEL"):
                await Store(storage, 2).initialize(embedding_profile="stub-v2")
            await store.initialize(embedding_profile="stub-v1")
            for dimension, profile in ((2, "stub-v2"), (3, "stub-v1")):
                with pytest.raises(RuntimeError, match="POWERCONTEXT_KB_MODEL"):
                    await Store(storage, dimension).initialize(embedding_profile=profile)
            assert not await store.cached_vectors("s1", "manual", result, embedding_profile="stub-v2")
            await store.initialize(embedding_profile="stub-v1")
            assert await store.cached_vectors("s1", "manual", result, embedding_profile="stub-v1") == original
            restored, _ = await kb.search_with_signals(["s1"], "database", "vector", 1)
            assert restored == hits

    asyncio.run(scenario())


def test_chunk_directory_excludes_split_link_editing_data(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            await ingest("src", "c", "guide.md", "[example " + "z" * 400 + "](manual.md)")
            request = SimpleNamespace(
                scope_id="s1", path_params={"document_id": "src", "revision": "1"}, query={"limit": ["1"]}, body=None
            )
            page = await kb.chunks_list(request)
            (item,) = page["items"]
            assert item["ordinal"] == 0 and page["next_offset"] == 1
            assert {"text", "source_link_fragment", "source_links"}.isdisjoint(item)
            request.path_params["chunk_id"] = item["chunk_id"]
            detail = await kb.chunk_get(request)
            assert detail.pop("text").startswith("[example ")
            assert detail == item

    asyncio.run(scenario())


def test_long_fragments_remain_distinct_in_link_listing_and_expansion(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            fragments = ["x" * 256 + tail for tail in ("a", "b")]
            body = "\n\n".join(f"[details](manual.md#{fragment})" for fragment in fragments)
            await ingest("src", "c", "guide.md", body)
            request = SimpleNamespace(scope_id="s1", path_params={"document_id": "src", "revision": "1"}, query={})
            page = await kb.kb_list_links(request)
            assert sorted(link["target_fragment"] for link in page["items"]) == fragments
            hits, _ = await kb.search_with_signals(["s1"], "details", "fts", 10, expand_links=1)
            assert sorted(link["target_fragment"] for link in hits[0]["related_links"]) == fragments

    asyncio.run(scenario())


def test_tree_and_links_pagination_and_like_escape_and_rrf_contract(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            # 1. Tree pagination across same path in two collections: c1/a.md, c2/a.md, c1/b.md
            await ingest("doc_c1_a", "c1", "a.md", "# A1\n\nTarget doc [out](b.md)\n")
            await ingest("doc_c2_a", "c2", "a.md", "# A2\n\nSecond collection same path\n")
            await ingest("doc_c1_b", "c1", "b.md", "# B1\n\nReferenced target\n")

            collected_tree = []
            cursor = None
            for _ in range(10):
                req = SimpleNamespace(
                    scope_id="s1",
                    query={"limit": ["1"], **({"cursor": [cursor]} if cursor else {})},
                )
                page = await kb.kb_list_tree(req)
                collected_tree.extend(item["document_id"] for item in page["items"])
                cursor = page["next_cursor"]
                if not cursor:
                    break
            assert collected_tree == ["doc_c1_a", "doc_c2_a", "doc_c1_b"]

            # 2. Combined direction=both links pagination: 1 outgoing + 9 incoming links on doc_c1_a
            for i in range(9):
                await ingest(f"doc_in_{i:02d}", "c1", f"in_{i:02d}.md", f"# In {i}\n\nSee [a](a.md)\n")

            collected_links = []
            lcursor = None
            for _ in range(20):
                req = SimpleNamespace(
                    scope_id="s1",
                    path_params={"document_id": "doc_c1_a", "revision": "1"},
                    query={"direction": ["both"], "limit": ["1"], **({"cursor": [lcursor]} if lcursor else {})},
                )
                page = await kb.kb_list_links(req)
                collected_links.extend(item["link_id"] for item in page["items"])
                lcursor = page["next_cursor"]
                if not lcursor:
                    break
            assert len(collected_links) == 10
            assert len(set(collected_links)) == 10

            # Mismatched direction cursor must be rejected with 422
            for bad_dir, bad_cursor in [("in", "out:x"), ("out", "in:x")]:
                bad_req = SimpleNamespace(
                    scope_id="s1",
                    path_params={"document_id": "doc_c1_a", "revision": "1"},
                    query={"direction": [bad_dir], "cursor": [bad_cursor]},
                )
                with pytest.raises(Exception) as exc_info:
                    await kb.kb_list_links(bad_req)
                assert getattr(exc_info.value, "status", None) == 422

            # 3. LIKE wildcard & escape char escaping: api_v1/ must not match apixv1/, and api!_v1/ must not match api!xv1/
            await ingest("doc_api_u", "c1", "api_v1/guide.md", "# API\n\n备份规范\n")
            await ingest("doc_api_x", "c1", "apixv1/guide.md", "# APIX\n\n备份规范\n")
            await ingest("doc_api_bang", "c1", "api!_v1/guide.md", "# API!\n\n备份规范\n")
            await ingest("doc_api_bang_x", "c1", "api!xv1/guide.md", "# API!X\n\n备份规范\n")
            u_rows = await store.list_doc_index("s1", prefix="api_v1/")
            assert [r["document_id"] for r in u_rows] == ["doc_api_u"]
            bang_rows = await store.list_doc_index("s1", prefix="api!_v1/")
            assert [r["document_id"] for r in bang_rows] == ["doc_api_bang"]

            # 4. Standard RRF score contract (2/61) preserved for non-identifier hybrid queries
            hybrid = await store.candidates(["s1"], "备份规范", [1.0, 0.0], "hybrid", 10, path_prefix="api_v1/")
            assert hybrid[0]["document_id"] == "doc_api_u"
            assert hybrid[0]["score"] == pytest.approx(2 / 61)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize("extra_column", [False, True])
def test_oversized_first_cell_preserves_full_value(mode, extra_column):
    first = "a" * 140 + "; SECRET_TOKEN_XYZ。" + "z" * 150
    body = f"| first |\n| --- |\n| {first} |"
    if extra_column:
        body = f"| first | second |\n| --- | --- |\n| {first} | tail |"
    blocks = parse(body.encode(), "wide.md", {"max_chars": 100, "overlap": 0, "table_row_mode": mode})
    values = [v for b in blocks for v in b["text"].split(" | ")]
    assert "".join(v.removeprefix("first: ") for v in values if v.startswith("first: ")) == first
    if extra_column:
        assert "second: tail" in values


@pytest.mark.parametrize(
    "body",
    [
        "| ID | Detail |\n| --- | --- |\n| A | " + "x" * 334 + " db.orders_archive is active |",
        "x" * 350 + " db.orders_archive",
    ],
    ids=["table", "paragraph"],
)
def test_split_keeps_exact_identifier_signals(tmp_path, body):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            await ingest("src", "c", "guide.md", body)
            _, signals = await kb.search_with_signals(
                ["s1"], "db.orders_archive db.orders", "fts", 10, include_identifier_signals=True
            )
            assert {s["identifier"]: s["status"] for s in signals} == {
                "db.orders_archive": "text_mention_only",
                "db.orders": "not_found",
            }

    asyncio.run(scenario())


def test_fitting_reference_definitions_keeps_table_identifier_whole():
    target = "a" * 60 + ".md"
    cell = "[ref] " + "x" * 30 + " db.orders_archive " + "y" * 38
    body = f"| Cell |\n| --- |\n| {cell} |\n\n[ref]: {target}"
    chunks = parse(body.encode(), "guide.md", {"max_chars": 100, "overlap": 0})
    assert all(len(c["text"]) <= 100 for c in chunks)
    assert any("db.orders_archive" in c["text"] for c in chunks)
    assert [link["target_path"] for link in extract_markdown_links(chunks, "guide.md")] == [target]


def test_escaped_table_cells_roundtrip_and_shortcut_links():
    body = "| k | v |\n| --- | --- |\n| a \\| b | c |"
    cfg = {"max_chars": 360, "overlap": 0}
    output = parse(body.encode(), "t.md", cfg)[0]["text"]
    tokens = MarkdownIt("commonmark").enable("table").parse(output)
    assert [t.content for t in tokens if t.type == "inline"] == ["k", "v", "a | b", "c"]
    blocks = parse(b"See [target].\n\n[target]: ./other.md", "t.md", cfg)
    assert [link["target_path"] for link in extract_markdown_links(blocks, "t.md")] == ["other.md"]


def test_legacy_coverage_and_scoped_signals(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("target", "B", "b/private.md", "# private.object\n\nDetails")
            await ingest("alias", "B", "b/link.md", "# Alias\n\n[private.object](private.md)")
            for filters in ({"collection_id": "A"}, {"path_prefix": "a/"}):
                _, signals = await kb.search_with_signals(
                    ["s1"], "private.object", "fts", 10, include_identifier_signals=True, **filters
                )
                assert signals[0]["status"] == "not_found"
            blocks = parse(b"old data", "old.md", {"max_chars": 360, "overlap": 0})
            await store.prepare("s1", "old", "old", blocks, [[1, 0]])
            page = await kb.kb_list_tree(SimpleNamespace(scope_id="s1", query={}))
            assert page["index_coverage"] == "partial"
            _, signals = await kb.search_with_signals(
                ["s1"], "missing.object", "fts", 10, include_identifier_signals=True
            )
            assert signals[0]["status"] == "unverified"

    asyncio.run(scenario())


def test_tree_scans_historical_versions_and_link_overflow(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("target", "c", "target.md", "# target.object\n\nbody")
            row = (await store.list_doc_index("s1"))[0]
            async with store.engine.begin() as conn:
                await conn.execute(insert(doc_index), [{**row, "result_id": f"0{i:05}"} for i in range(65)])
            page = await kb.kb_list_tree(SimpleNamespace(scope_id="s1", query={"limit": ["1"]}))
            assert [i["document_id"] for i in page["items"]] == ["target"]
            for i in range(12):
                await ingest(f"in{i}", "c", f"in{i}.md", "# Source\n\n[read](target.md)")
            hits, _ = await kb.search_with_signals(["s1"], "target.object", "fts", 10, expand_links=1)
            target = next(hit for hit in hits if hit["relative_path"] == "target.md")
            assert len(target["related_links"]) == 10
            assert target["links_truncated"]

    asyncio.run(scenario())


def test_section_keys_across_identical_headings_and_long_paths(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            for doc, title, sub in [("short", "A", "Status"), ("long", "H" * 601, "S" * 301)]:
                source = f"# {title}\n\n## {sub}\n\nfirst [ref](target.md)\n\n## {sub}\n\nsecond [ref](target.md)"
                await ingest(doc, "c", f"{doc}.md", source)
                row = (await store.list_doc_index("s1", prefix=f"{doc}.md"))[0]
                assert len(row["doc_title"]) <= 512
                keys = [r["section_key"] for r in row["outline_json"] if r["heading_path"] == [title, sub]]
                assert len(set(keys)) == 2 and all(len(k) <= 256 for k in keys)
                if doc == "short":
                    assert keys == ["A > Status#0", "A > Status#1"]
                links = await store.links_out("s1", doc, row["result_id"])
                assert {r["source_section_key"] for r in links} == set(keys)
                blocks = await store.blocks("s1", doc, row["result_id"])
                assign_section_keys(blocks)
                assert set(keys) <= {r["section_key"] for r in blocks}
                for key, label in zip(keys, ("first", "second"), strict=True):
                    page = await kb.kb_read_section(
                        SimpleNamespace(
                            scope_id="s1",
                            path_params={"document_id": doc, "revision": "1"},
                            query={"section_key": [key]},
                        )
                    )
                    assert any(label in r["text"] for r in page["items"])

    asyncio.run(scenario())


def test_html_document_matches_preserve_repeated_sections_and_node_paths(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _store, ingest):
            await ingest(
                "manual",
                "a",
                "guide.html",
                "<html><body><article><h1>Guide</h1>"
                "<h2>Status</h2><p>Restart the cluster in maintenance mode.</p>"
                "<h2>Status</h2><p>Restart the service afterwards.</p></article></body></html>",
            )
            hits, _ = await kb.search_with_signals(["s1"], "Restart", "fts", 1, expand_document=True)
            (hit,) = hits
            (other,) = hit["document_matches"]
            assert hit["heading_path"] == other["heading_path"] == ["Guide", "Status"]
            assert hit["section_key"] != other["section_key"]
            assert {item["source_locator"]["path"]: item["text"] for item in (hit, other)} == {
                "/doc/main/head[2]": "Status\n\nRestart the cluster in maintenance mode.",
                "/doc/main/head[3]": "Status\n\nRestart the service afterwards.",
            }

    asyncio.run(scenario())


def test_document_recall_respects_section_identity_scope_and_revision(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest(
                "manual",
                "a",
                "docs/a.md",
                "# Guide\n\n## Status\n\nwidget.service\n\n## Status\n\nwidget.service green",
            )
            await ingest("other", "b", "docs/b.md", "# Guide\n\nwidget.service outside selected collection")
            hits, _ = await kb.search_with_signals(
                ["s1"], "widget.service", "fts", 1, collection_id="a", expand_document=True
            )
            assert hits[0]["document"]["artifact_id"] == "manual"
            extra = hits[0]["document_matches"]
            assert len(extra) == 1
            assert extra[0]["section_key"] != hits[0]["section_key"]
            assert extra[0]["heading_path"] == hits[0]["heading_path"]
            assert extra[0]["locator"] and extra[0]["chunk_id"] != hits[0]["chunk_id"]
            plain, _ = await kb.search_with_signals(["s1"], "widget.service", "fts", 1, collection_id="a")
            assert [h["chunk_id"] for h in hits] == [h["chunk_id"] for h in plain]
            assert "document_matches" not in plain[0]
            assert not await store.candidates(
                ["s1"], "widget.service", [], "fts", 8, document_revision=("manual", "obsolete")
            )
            actual = (await store.list_doc_index("s1", collection_id="a"))[0]["result_id"]
            assert not await store.candidates(
                ["other-scope"], "widget.service", [], "fts", 8, document_revision=("manual", actual)
            )

    asyncio.run(scenario())


def test_embedding_trims_context_and_preserves_whole_body():
    from pc_knowledge_base.content import ContentError
    from pc_knowledge_base.embedding import _fit_input

    class Tokenizer:
        def encode(self, value):
            return SimpleNamespace(ids=[*value, "CLS", "SEP"])

    tokenizer = Tokenizer()
    body = "订单数" * 150
    text = "资料/" * 40 + "\n" + body
    fitted = _fit_input(tokenizer, 512, text, body)
    assert fitted.endswith(body) and len(tokenizer.encode(fitted).ids) == 512
    assert _fit_input(tokenizer, 512, body, body) == body
    with pytest.raises(ContentError):
        _fit_input(tokenizer, 512, text, None)
    with pytest.raises(ContentError):
        _fit_input(tokenizer, 512, text, text)


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
def test_setext_siblings_and_outline_link_totals(tmp_path, newline):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            source = "A\n=\n\nStatus\n------\n\nfirst\n\nStatus\n------\n\nsecond\n"
            await ingest("dst", "c", "dst.md", source.replace("\n", newline))
            refs = "\n\n".join(f"[ref{i}](dst.md)" for i in range(205))
            await ingest("src", "c", "src.md", "# Guide\n\n" + refs)

            async def outline(doc):
                return await kb.kb_get_outline(
                    SimpleNamespace(scope_id="s1", path_params={"document_id": doc}, query={})
                )

            target = await outline("dst")
            assert {s["section_key"] for s in target["outline"]} >= {"A > Status#0", "A > Status#1"}
            for key, expected, other in [("A > Status#0", "first", "second"), ("A > Status#1", "second", "first")]:
                page = await kb.kb_read_section(
                    SimpleNamespace(
                        scope_id="s1", path_params={"document_id": "dst", "revision": "1"}, query={"section_key": [key]}
                    )
                )
                text = "\n".join(chunk["text"] for chunk in page["items"])
                assert expected in text and other not in text
            assert target["in_link_count"] == (await outline("src"))["out_link_count"] == 205

    asyncio.run(scenario())


def test_identifier_probe_budget_is_uncertain(tmp_path, monkeypatch):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("mention", "c", "guide.md", "# Guide\n\nUse widget.service today.")
            await ingest("obj", "c", "widget.service.md", "# widget.service\n")
            sample = await store.fts_rows_for_token(["s1"], identifier_token("widget.service"), limit=10)
            by_doc = {row["document_id"]: row for row in sample}
            for doc, expected in [("mention", "unverified"), ("obj", "resolved_object")]:

                async def limited(scopes, token, *, collection_id=None, path_prefix=None, limit=100, row=by_doc[doc]):
                    return [row] * limit

                monkeypatch.setattr(store, "fts_rows_for_token", limited)
                (signal,) = await kb._probe_identifier_signals(["s1"], "widget.service", "fts", {})
                assert signal["status"] == expected
                if doc == "obj":
                    assert signal["truncated"]
                else:
                    assert signal["reason"] == "probe_budget_exhausted"

    asyncio.run(scenario())


@pytest.mark.parametrize("indent", [" ", "  ", "   "])
def test_indented_atx_siblings_have_independent_sections(indent):
    doc = f"# A\n\n{indent}## Status\n\nfirst\n\n{indent}## Status\n\nsecond\n"
    chunks = parse(doc.encode(), "guide.md", {"max_chars": 360, "overlap": 0})
    sections = {c["section_key"]: c["text"] for c in chunks}
    assert "first" in sections["A > Status#0"] and "second" not in sections["A > Status#0"]
    assert "second" in sections["A > Status#1"] and "first" not in sections["A > Status#1"]


def test_packed_table_resolves_references_inside_inline_html():
    body = b"| Field | Value |\n| --- | --- |\n| Name | <div>[a]</div> |\n\n[a]: notes.md"
    chunks = parse(body, "guide.md", {"max_chars": 360, "overlap": 40})
    assert chunks[0]["table_row_mode"] == "packed"
    assert [link["target_path"] for link in extract_markdown_links(chunks, "guide.md")] == ["notes.md"]


@pytest.mark.parametrize("mode", ["per_row", "packed"])
def test_reference_table_rows_keep_links_and_provenance(mode):
    body = "# Guide\n\n| Name |\n| --- |\n| [first][one] |\n| [two] |\n\n[one]: ./a.md\n[two]: ./b.md\n"
    chunks = parse(body.encode(), "guide.md", {"max_chars": 180, "overlap": 0, "table_row_mode": mode})
    assert all(c["table_row_mode"] == mode and len(c["text"]) <= 180 for c in chunks)
    links = extract_markdown_links(chunks, "guide.md")
    assert sorted(link["target_path"] for link in links) == ["a.md", "b.md"]
    if mode == "per_row":
        assert [c["row_id"] for c in chunks] == ["t0:r0", "t0:r1"]
        assert [link["source_chunk_id"] for link in links] == [c["chunk_id"] for c in chunks]
        assert "b.md" not in chunks[0]["text"] and "a.md" not in chunks[1]["text"]


def test_link_expansion_respects_path_prefix_in_both_directions(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            await ingest("center", "c", "guide/center.md", "# needle\n\n[keep](a.md) [drop](../archive/b.md)")
            await ingest("inside", "c", "guide/a.md", "# A\n\n[back](center.md)")
            await ingest("outside", "c", "archive/b.md", "# B\n\n[back](../guide/center.md)")
            hits, _ = await kb.search_with_signals(["s1"], "needle", "fts", 10, path_prefix="guide/", expand_links=1)
            center = next(h for h in hits if h["relative_path"] == "guide/center.md")
            assert [
                (link["direction"], link.get("target_path") or link.get("source_path"))
                for link in center["related_links"]
            ] == [("out", "guide/a.md"), ("in", "guide/a.md")]
            assert not center["links_truncated"]

    asyncio.run(scenario())


def test_deferred_doc_index_and_alias_path_cache(tmp_path, monkeypatch):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            for i in range(25):
                await ingest(f"d{i:02d}", "c", f"docs/d{i:02d}.md", f"# Doc {i}\n\nShared alpha content {i}.\n")
            doc_index_row_calls = 0
            doc_index_rows_calls = 0
            orig_row = store.doc_index_row
            orig_rows = store.doc_index_rows

            async def track_row(*args, **kwargs):
                nonlocal doc_index_row_calls
                doc_index_row_calls += 1
                return await orig_row(*args, **kwargs)

            async def track_rows(*args, **kwargs):
                nonlocal doc_index_rows_calls
                doc_index_rows_calls += 1
                return await orig_rows(*args, **kwargs)

            monkeypatch.setattr(store, "doc_index_row", track_row)
            monkeypatch.setattr(store, "doc_index_rows", track_rows)

            hits, _ = await kb.search_with_signals(["s1"], "Shared alpha content", "hybrid", 5, expand_document=False)
            assert len(hits) == 5
            assert doc_index_row_calls == 0
            assert doc_index_rows_calls == 0

            hits_outline, _ = await kb.search_with_signals(
                ["s1"], "Shared alpha content", "hybrid", 5, include_outline=True, expand_document=False
            )
            assert len(hits_outline) == 5
            assert all("outline" in h for h in hits_outline)
            assert doc_index_row_calls == 0
            assert doc_index_rows_calls == 1

            # Request-local path cache collapses repeated alias target lookups to one call
            await ingest("target", "c", "tables/orders.md", "# prod.orders\n\nTable body.\n")
            for i in range(10):
                await ingest(f"ref{i}", "c", f"tasks/t{i}.md", f"# Task {i}\n\n[llm_prod.orders](../tables/orders.md)")
            by_path_calls = 0
            orig_by_path = store.doc_index_by_path

            async def track_by_path(*args, **kwargs):
                nonlocal by_path_calls
                by_path_calls += 1
                return await orig_by_path(*args, **kwargs)

            monkeypatch.setattr(store, "doc_index_by_path", track_by_path)
            await kb.search_with_signals(["s1"], "llm_prod.orders", "fts", 5, expand_document=False)
            assert by_path_calls == 1

    asyncio.run(scenario())


def test_link_expansion_scans_each_revision_once_and_filters_before_pagination(tmp_path, monkeypatch):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            sections = [f"## Section {i}\n\nneedle {i}" for i in range(6)]
            # Seventy out-of-prefix links reproduce seven pages per hit at the old batch size.
            outside = "\n\n".join(f"[a{i}](../Guide/{i}.md)" for i in range(70))
            await ingest("center", "c", "guide/center.md", "\n\n".join(sections) + "\n\n" + outside)
            incoming = "\n\n".join(f"[a{i}](../guide/center.md#{i})" for i in range(38))
            await ingest("outside", "c", "Guide/other.md", "# Other\n\n" + incoming)

            center = (await store.doc_index_by_path("s1", "c", "guide/center.md"))[0]
            target_hash = hashlib.sha256(b"guide/center.md").hexdigest()
            assert len(await store.links_out("s1", "center", center["result_id"], limit=100)) == 70
            assert len(await store.links_in("s1", "c", target_hash, limit=100)) == 38
            scans = {"out": [], "in": []}

            def track(direction, lookup):
                async def tracked(*args, **kwargs):
                    rows = await lookup(*args, **kwargs)
                    scans[direction].append(len(rows))
                    return rows

                return tracked

            monkeypatch.setattr(store, "links_out", track("out", store.links_out))
            monkeypatch.setattr(store, "links_in", track("in", store.links_in))
            hits, _ = await kb.search_with_signals(["s1"], "needle", "fts", 5, path_prefix="guide/", expand_links=1)
            assert len(hits) == 5
            for hit in hits:
                assert hit["relative_path"] == "guide/center.md"
                assert hit["related_links"] == []
                assert not hit["links_truncated"]
            assert scans == {"out": [0], "in": [0]}

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["sqlite", "oceanbase"])
def test_path_prefix_case_sensitivity_consistent_across_surfaces(tmp_path, backend):
    async def scenario():
        storage = None
        if backend == "oceanbase":
            config = json.loads(os.environ.get("POWERCONTEXT_TEST_KB_SQL", "{}"))
            if config.get("kind") != "oceanbase":
                pytest.skip("requires a dedicated OceanBase tenant")
            storage = await sql_plugin_storage(
                OceanBaseConfig.model_validate(config), None, "kb-path-" + identity(str(tmp_path))[:12]
            )
        async with indexed_library(tmp_path, storage) as (kb, store, ingest):
            for doc, case, other in [("lower", "guide", "Guide"), ("upper", "Guide", "guide")]:
                await ingest(doc, "c", f"{case}/a.md", f"# needle\n\n[ok](b.md) [other](../{other}/b.md)")
                await ingest(doc + "-b", "c", f"{case}/b.md", f"# Info\n\n[ok](a.md) [other](../{other}/a.md)")
            for doc, case in [("lower", "guide"), ("upper", "Guide")]:
                path = case + "/"
                for mode in ["fts", "vector", "hybrid"]:
                    rows = await store.candidates(["s1"], "needle", [1.0, 0.0], mode, 10, path_prefix=path)
                    assert rows and {r["document_id"] for r in rows} <= {doc, doc + "-b"}
                hits, _ = await kb.search_with_signals(["s1"], "needle", "fts", 10, path_prefix=path, expand_links=1)
                assert [h["relative_path"] for h in hits] == [path + "a.md"]
                assert [
                    (link["direction"], link.get("target_path") or link.get("source_path"))
                    for link in hits[0]["related_links"]
                ] == [("out", path + "b.md"), ("in", path + "b.md")]
                assert hits[0]["related_links"][0]["target_revision"] == 1
                assert not hits[0]["links_truncated"]
                exact = await store.doc_index_by_path("s1", "c", path + "a.md")
                assert [row["document_id"] for row in exact] == [doc]
                path_hash = hashlib.sha256((path + "a.md").encode()).hexdigest()
                incoming = await store.links_in("s1", "c", path_hash, path_prefix=path)
                assert [r["source_document_id"] for r in incoming] == [doc + "-b"]
                tree = await kb.kb_list_tree(SimpleNamespace(scope_id="s1", query={"prefix": [path]}))
                assert [item["relative_path"] for item in tree["items"]] == [path + "a.md", path + "b.md"]

            await ingest(
                "accents",
                "c",
                "index.md",
                "# Resume\n\n[good](first.md)\n\n# Résumé\n\n[other](second.md)",
            )
            hits, _ = await kb.search_with_signals(["s1"], "resume", "fts", 10, expand_links="auto")
            assert [link["target_path"] for link in hits[0]["related_links"]] == ["first.md"]

    asyncio.run(scenario())


def test_long_filename_identifier_is_resolved_not_missing(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            long_path = "very_long_directory_prefix_for_truncation_test/db.orders_daily_metric_v2.md"
            await ingest("long_id_doc", "c", long_path, "# Overview\n\nPlain body without the filename identifier.\n")
            _, signals = await kb.search_with_signals(
                ["s1"],
                "db.orders_daily_metric_v2",
                "fts",
                5,
                include_identifier_signals=True,
                expand_document=False,
            )
            assert len(signals) == 1
            assert signals[0]["status"] == "resolved_object"
            assert [c["document_id"] for c in signals[0]["candidates"]] == ["long_id_doc"]

    asyncio.run(scenario())


def test_store_prepare_offloads_row_building_to_worker_thread(tmp_path, monkeypatch):
    import threading

    import pc_knowledge_base.store as store_mod

    observed_threads: list[int] = []
    orig_build = store_mod._build_prepare_rows

    def spy_build(*args, **kwargs):
        observed_threads.append(threading.get_ident())
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(store_mod, "_build_prepare_rows", spy_build)

    async def scenario():
        main_tid = threading.get_ident()
        async with indexed_library(tmp_path) as (_, _, ingest):
            await ingest("doc1", "c", "a.md", "# Title\n\nBody text.\n")
        assert observed_threads
        assert all(tid != main_tid for tid in observed_threads)

    asyncio.run(scenario())


def test_independent_identifier_mentions_and_empty_document(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            await ingest("empty", "c", "customer_order.md", "")
            await ingest("full", "c", "prod.customer_orders.md", "orders data")
            hits, signals = await kb.search_with_signals(
                ["s1"], "比较 prod.customer_orders 和 customer_order", "fts", 10, include_identifier_signals=True
            )
            assert hits and [s["identifier"] for s in signals] == ["prod.customer_orders", "customer_order"]
            assert [s["candidates"][0]["document_id"] for s in signals] == ["full", "empty"]
            assert all(s["status"] == "resolved_object" for s in signals)
            assert extract_high_confidence_identifiers("prod.customer_orders") == ["prod.customer_orders"]

    asyncio.run(scenario())


def test_alias_limits_apply_within_path_and_probe_batches_document_versions(tmp_path, monkeypatch):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("target", "c", "guide/info.md", "# Info\n\nInfo prod.orders")
            await ingest("outside", "c", "archive/src.md", "[prod.orders](../guide/info.md) " * 120)
            hits, _ = await kb.search_with_signals(["s1"], "prod.orders", "fts", 10, path_prefix="guide/")
            assert hits and all("anchor_alias" not in h["match_reasons"] for h in hits)
            await ingest("inside", "c", "guide/src.md", "[prod.orders](info.md)")
            rows = await store.links_by_anchor(["s1"], "prod.orders", path_prefix="guide/", limit=1)
            assert len(rows) == 1 and rows[0]["source_document_id"] == "inside"
            await ingest("mention", "c", "many.md", "\n\n".join(f"## {i}\n\nwidget.service" for i in range(510)))
            original = store.doc_index_rows
            batches = []

            async def counted(keys):
                batches.append(keys)
                return await original(keys)

            monkeypatch.setattr(store, "doc_index_rows", counted)
            (signal,) = await kb._probe_identifier_signals(["s1"], "widget.service", "fts", {})
            assert signal["status"] == "unverified"
            assert len(batches) == 1 and len(batches[0]) == 1

    asyncio.run(scenario())


def test_expand_section_uses_pinned_outline_and_reads_each_eligible_section_once(tmp_path, monkeypatch):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest(
                "doc",
                "c",
                "a.md",
                "# One\n\nneedle\n\n## Two\n\n" + ("needle " * 70) + "\n\n## Large\n\n" + "needle " * 480,
            )
            read = store.section_chunks
            calls = []

            async def traced(*key, **options):
                calls.append(key)
                return await read(*key, **options)

            monkeypatch.setattr(store, "section_chunks", traced)

            async def expanded():
                hits, _ = await kb.search_with_signals(["s1"], "needle", "fts", 50, expand_section=True)
                return hits

            indexed = await expanded()
            assert {h["heading_path"][-1] for h in indexed} == {"One", "Two", "Large"}
            eligible = [h for h in indexed if h.get("expanded_chunks")]
            assert len(eligible) == 2 and all(h["heading_path"][-1] == "Two" for h in eligible)
            assert len(calls) == 1 and calls[0][-1] == eligible[0]["section_key"]
            calls.clear()

            async def old_index(keys):
                return {}

            monkeypatch.setattr(store, "doc_index_rows", old_index)
            assert await expanded() == indexed
            assert len(calls) == 3

    asyncio.run(scenario())


def test_sqlite_pinned_fts_preserves_rrf_scores_and_filter_boundaries(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (_, store, ingest):
            await ingest("target", "c", "guide/t.md", "# first\n\nmetric_value\n\n## second\n\nmetric_value")
            row = (await store.list_doc_index("s1"))[0]
            revision = ("target", row["result_id"])

            async def ranked(*, pinned, scopes=("s1",), **filters):
                rows = await store.candidates(
                    scopes, "metric_value", [], "fts", 8, document_revision=revision if pinned else None, **filters
                )
                return [(r["chunk_id"], r["score"]) for r in rows]

            expected = await ranked(pinned=False)
            assert len(expected) == 2
            # Competing documents can make an identifier globally nonselective.
            # The pinned query still ranks both exact and lexical channels within this revision.
            await ingest("other", "c", "guide/b.md", "\n\n".join(f"# {i}\n\nmetric_value" for i in range(60)))
            assert await ranked(pinned=True, collection_id="c", path_prefix="guide/") == expected
            assert not await ranked(pinned=True, path_prefix="Guide/")
            assert not await ranked(pinned=True, collection_id="other")
            assert not await ranked(pinned=True, scopes=("s2",))
            assert not await store.candidates(["s1"], "metric_value", [], "fts", 8, document_revision=("target", "old"))

    asyncio.run(scenario())


def test_search_reuses_checked_reader_only_within_request(tmp_path, monkeypatch):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            await ingest("a", "c", "a.md", "# common\n\n[common](b.md)")
            await ingest("b", "c", "b.md", "# common\n\nbody")
            scopes = []
            reads = kb.ctx.reads

            def checked(scope):
                scopes.append(scope)
                return reads(scope)

            monkeypatch.setattr(kb.ctx, "reads", checked)
            hits, _ = await kb.search_with_signals(["s1"], "common", "fts", 10, expand_links=1)
            assert {hit["relative_path"] for hit in hits} == {"a.md", "b.md"}
            assert scopes == ["s1"]
            head = await reads("s1").get("b")
            head.lifecycle_state = "forgotten"
            hits, _ = await kb.search_with_signals(["s1"], "common", "fts", 10, expand_links=1)
            assert scopes == ["s1", "s1"]
            assert [hit["relative_path"] for hit in hits] == ["a.md"]
            assert hits[0]["related_links"][0]["target_revision"] is None

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_full_column_name_retrieves_its_own_value(tmp_path, mode):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            names = [
                "daily_settlement_amount_in_local_currency_forecast_after_tax_in_cents",
                "daily_settlement_amount_in_local_currency_actual_after_tax_in_cents",
                "monthly_settlement_amount_in_local_currency_adjusted_after_tax_in_cents",
            ]
            values = ["estimate", "booked", "revised"]
            table = "| " + " | ".join(names) + " |\n| --- | --- | --- |\n| " + " | ".join(v * 80 for v in values) + " |"
            await ingest("amounts", "c", "amounts.md", table, table_row_mode=mode)
            for name, expected in zip(names, values, strict=True):
                hits, _ = await kb.search_with_signals(["s1"], name, "fts", 1)
                assert hits and hits[0]["text"].startswith(f"{name}: ") and expected in hits[0]["text"]

    asyncio.run(scenario())


def test_paragraph_link_points_to_complete_evidence_in_overlap(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            link = "[orders_daily](b.md)"
            await ingest("src", "c", "a.md", "x" * 354 + " " + link + " " + "y" * 400)
            head = await kb.ctx.reads("s1").get("src")
            result = head.content["result_id"]
            blocks = await store.blocks("s1", "src", result)
            (edge,) = await store.links_out("s1", "src", result)
            assert link not in blocks[0]["text"] and link in blocks[1]["text"]
            assert edge["source_chunk_id"] == blocks[1]["chunk_id"]

    asyncio.run(scenario())


def test_per_row_skips_section_metadata_except_when_requested(tmp_path, monkeypatch):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest(
                "table",
                "c",
                "table.md",
                "| Role | Value |\n| --- | --- |\n| clerk | needle |",
                table_row_mode="per_row",
            )
            read = store.doc_index_rows
            reads = []

            async def traced(keys):
                reads.extend(key[1] for key in keys)
                return await read(keys)

            monkeypatch.setattr(store, "doc_index_rows", traced)
            hits, _ = await kb.search_with_signals(["s1"], "needle", "fts", 10, expand_section=True)
            assert len(hits) == 1 and "expanded_chunks" not in hits[0]
            assert reads == []
            await ingest("text", "c", "text.md", "# Example\n\nneedle")
            await kb.search_with_signals(["s1"], "needle", "fts", 10, expand_section=True)
            assert reads == ["text"]
            reads.clear()
            hits, _ = await kb.search_with_signals(
                ["s1"], "needle", "fts", 10, expand_section=True, include_outline=True
            )
            assert set(reads) == {"text", "table"} and all(hit["outline"] for hit in hits)

    asyncio.run(scenario())


async def _alias_ranking(directory):
    async with indexed_library(directory) as (kb, _, ingest):
        aliases = [f"alias_{word}" for word in ("one", "two", "three", "four", "five", "six")]
        for i, alias in enumerate(aliases):
            await ingest(f"src{i}", "c", f"a{i}.md", f"common [{alias}](b{i}.md)")
            await ingest(f"target{i}", "c", f"b{i}.md", "common metadata")
        hits, _ = await kb.search_with_signals(["s1"], "common " + " ".join(aliases), "fts", 20)
        boosted = sorted(hit["relative_path"] for hit in hits if "anchor_alias_chunk" in hit["match_reasons"])
        assert boosted == [f"a{i}.md" for i in range(5)]
        return [hit["relative_path"] for hit in hits]


def test_alias_ranking_is_stable_across_worker_hash_seeds(tmp_path):
    invocation = (
        "import asyncio,json,sys; from pathlib import Path; "
        "from tests.knowledge_base.test_retrieval_optimization import _alias_ranking; "
        "print(json.dumps(asyncio.run(_alias_ranking(Path(sys.argv[1])))))"
    )
    rankings = []
    for seed in ("1", "2", "3"):
        directory = tmp_path / seed
        directory.mkdir()
        output = subprocess.check_output(
            [sys.executable, "-c", invocation, str(directory)], env={**os.environ, "PYTHONHASHSEED": seed}, text=True
        )
        rankings.append(json.loads(output))
    assert rankings[0] == rankings[1] == rankings[2]


def test_sqlite_scoped_fts_upgrade_covers_lookup_and_preserves_rank(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (_, store, ingest):
            for doc in ("one", "two", "three"):
                await ingest(doc, "c", f"{doc}.md", "# Guide\n\nshared phrase")
            async with store.engine.begin() as conn:
                await conn.execute(text("DROP INDEX kb_chunk_row_scope"))

            async def ranked(scopes):
                rows = await store.candidates(scopes, "shared", [], "fts", 2)
                return [(r["chunk_id"], r["score"]) for r in rows]

            original = await ranked(["s1"])
            assert len(original) == 2
            await store.initialize()
            await store.initialize()
            assert await ranked(["s1"]) == original
            assert await ranked(["other"]) == []
            async with store.engine.connect() as conn:
                stmt = _sqlite_ranked_fts(":scope", "", "", pinned=False)
                plan = await conn.execute(
                    text("EXPLAIN QUERY PLAN " + stmt), {"query": "shared", "scope": "s1", "limit": 2}
                )
                assert any("COVERING INDEX kb_chunk_row_scope" in row[-1] for row in plan)

    asyncio.run(scenario())


def test_cr_only_table_preserves_table_chunking():
    source = "| id | note |\r| --- | --- |\r| r1 | alpha |\r| r2 | beta |\r"
    chunks = parse(source.encode(), "cr.md", {"max_chars": 360, "overlap": 0, "table_row_mode": "per_row"})
    assert len(chunks) == 2
    assert all(c["table_id"] == "t0" and c["table_row_mode"] == "per_row" for c in chunks)
    assert [c["row_id"] for c in chunks] == ["t0:r0", "t0:r1"]


def test_scoped_identifier_probe_filters_before_limit(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            rows = "| id | note |\n| --- | --- |\n" + "\n".join(f"| r{i} | widget.service |" for i in range(520))
            await ingest(
                "archive_big",
                "c_arch",
                "archive/big.md",
                rows,
                overlap=0,
                table_row_mode="per_row",
            )
            await ingest("guide_clean", "c_guide", "guide/intro.md", "# Guide\n\nUnrelated text.\n")

            _, sig_prefix = await kb.search_with_signals(
                ["s1"], "widget.service", "fts", 5, path_prefix="guide/", include_identifier_signals=True
            )
            assert sig_prefix[0]["status"] == "not_found"

            _, sig_coll = await kb.search_with_signals(
                ["s1"], "widget.service", "fts", 5, collection_id="c_guide", include_identifier_signals=True
            )
            assert sig_coll[0]["status"] == "not_found"

    asyncio.run(scenario())


def test_legacy_empty_active_manifest_keeps_coverage_partial_until_reindexed(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("empty", "c", "catalog_order.md", "")
            async with store.engine.begin() as conn:
                await conn.execute(doc_index.delete())
            # A staged, unpublished projection for the same document cannot certify the active result.
            await kb.prepare(
                "s1",
                "empty",
                {"relative_path": "catalog_order.md", "collection_id": "c"},
                parse(b"future contents", "catalog_order.md", {"max_chars": 360, "overlap": 0}),
            )
            await store.initialize()
            req = SimpleNamespace(scope_id="s1", query={})
            assert (await kb.kb_list_tree(req))["index_coverage"] == "partial"
            _, signals = await kb.search_with_signals(
                ["s1"], "catalog_order", "fts", 10, include_identifier_signals=True
            )
            assert signals[0]["status"] == "unverified"
            await ingest("empty", "c", "catalog_order.md", "")
            tree = await kb.kb_list_tree(req)
            assert tree["index_coverage"] == "complete"
            assert [row["relative_path"] for row in tree["items"]] == ["catalog_order.md"]
            assert (await kb._probe_identifier_signals(["s1"], "catalog_order", "fts", {}))[0][
                "status"
            ] == "resolved_object"

    asyncio.run(scenario())


def test_identifier_aliases_share_path_lookup_with_search_and_expansion(tmp_path, monkeypatch):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("dst", "c", "dictionary.md", "definitions")
            await ingest(
                "src", "c", "manual.md", "\n\n".join(f"row {n} [catalog_order](dictionary.md)" for n in range(90))
            )
            calls = []
            lookup = store.doc_index_by_path

            async def counted(*args):
                calls.append(args)
                return await lookup(*args)

            monkeypatch.setattr(store, "doc_index_by_path", counted)
            _, signals = await kb.search_with_signals(
                ["s1"], "catalog_order", "fts", 10, expand_links=1, include_identifier_signals=True
            )
            assert calls == [("s1", "c", "dictionary.md")]
            assert [r["document_id"] for r in signals[0]["candidates"]] == ["dst"]

    asyncio.run(scenario())


@pytest.mark.parametrize("legacy", ["chunks", "lexical"])
def test_known_plugin_gap_uses_point_lookups_until_repaired_or_removed(tmp_path, legacy):
    from pc_knowledge_base.store import chunks
    from sqlalchemy import event

    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("normal", "c", "guide.md", "guide")
            await ingest("zz", "c", "batch_late.md", "legacy body")
            indexed = (await store.rows(doc_index, scope_id="s1", document_id="zz"))[0]
            async with store.engine.begin() as c:
                if legacy == "chunks":
                    await c.execute(doc_index.delete().where(doc_index.c.document_id == "zz"))
                else:
                    await c.execute(doc_index.update().where(doc_index.c.document_id == "zz").values(lexical_version=0))
            assert await kb._has_partial_index(["s1"])
            statements = []

            @event.listens_for(store.engine.sync_engine, "before_cursor_execute")
            def capture(conn, cursor, statement, params, context, many):
                if "UNION ALL" in statement and "NOT (EXISTS" in statement:
                    statements.append((statement, params))

            assert await kb._has_partial_index(["s2"]) is False
            statements.clear()
            assert await kb._has_partial_index(["s2", "s1"])
            assert len(statements) == 1
            sql, params = statements[0]
            async with store.engine.connect() as c:
                plan = await c.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)
                probes = [row[-1] for row in plan if "pc_knowledge_base" in row[-1]]
                assert len(probes) == 3
                assert all("scope_id=? AND document_id=? AND result_id=?" in probe for probe in probes)
            if legacy == "lexical":
                # Removing a stale revision entirely also clears its witness.
                async with store.engine.begin() as c:
                    await c.execute(doc_index.delete().where(doc_index.c.document_id == "zz"))
                    await c.execute(chunks.delete().where(chunks.c.document_id == "zz"))
            else:
                async with store.engine.begin() as c:
                    await c.execute(insert(doc_index).values(**indexed))
            assert await kb._has_partial_index(["s1"]) is False

    asyncio.run(scenario())


def test_rolling_empty_coverage_is_read_only_and_rechecks_only_the_known_gap(tmp_path, monkeypatch):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            req = SimpleNamespace(scope_id="s1", query={})
            await ingest("normal", "c", "guide.md", "guide")
            # An older release's persisted complete certificate can outlive that release.
            await store.add_resource("s1", "index_audit", "empty-v1", {})
            assert (await kb.kb_list_tree(req))["index_coverage"] == "complete"
            await ingest("late", "c", "batch_late.md", "")
            async with store.engine.begin() as conn:
                await conn.execute(doc_index.delete().where(doc_index.c.document_id == "late"))

            async with store.engine.connect() as lock:
                await lock.exec_driver_sql("BEGIN IMMEDIATE")
                # First reader after restart must be able to establish partial coverage
                # even while another process holds the plugin database's writer slot.
                restarted = KnowledgeBase(kb.ctx, store, None, kb.embedding)
                assert (await restarted.kb_list_tree(req))["index_coverage"] == "partial"
                with monkeypatch.context() as patch:

                    def reject_scan(*args):
                        pytest.fail("an unchanged empty gap must not rescan the library")

                    patch.setattr(restarted, "_active_empty_results", reject_scan)
                    patch.setattr(store, "unindexed_result", reject_scan)
                    assert (await restarted.kb_list_tree(req))["index_coverage"] == "partial"
                    signals = await restarted._probe_identifier_signals(["s1"], "batch_late", "fts", {})
                    assert signals[0]["status"] == "unverified"
                await lock.rollback()
            await ingest("late", "c", "batch_late.md", "")
            assert (await restarted.kb_list_tree(req))["index_coverage"] == "complete"

            async with store.engine.connect() as lock:
                await lock.exec_driver_sql("BEGIN IMMEDIATE")
                assert (await KnowledgeBase(kb.ctx, store, None, kb.embedding).kb_list_tree(req))[
                    "index_coverage"
                ] == "complete"
                await lock.rollback()

            def reject_audit(*args):
                pytest.fail("pure vector identifier probing must not audit coverage")

            monkeypatch.setattr(restarted, "_has_partial_index", reject_audit)
            _, signals = await restarted.search_with_signals(
                ["s1"], "batch_late", "vector", 10, include_identifier_signals=True
            )
            assert signals == [
                {"identifier": "batch_late", "status": "unverified", "reason": "vector_mode_skips_exact"}
            ]

    asyncio.run(scenario())


def test_link_list_resolves_40_edges_to_one_path_once_per_request(tmp_path, monkeypatch):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "\n\n".join(f"[label {i}](d.md)" for i in range(40)))
            lookup = store.doc_index_by_path
            calls = []

            async def counted(scope, collection, path):
                calls.append((scope, collection, path))
                return await lookup(scope, collection, path)

            monkeypatch.setattr(store, "doc_index_by_path", counted)
            request = SimpleNamespace(
                scope_id="s1", path_params={"document_id": "src", "revision": "1"}, query={"direction": ["out"]}
            )
            missing = await kb.kb_list_links(request)
            assert len(missing["items"]) == 40 and all(row["target_document_id"] is None for row in missing["items"])
            assert calls == [("s1", "c", "d.md")]

            await ingest("target", "c", "d.md", "# Dictionary")
            found = await kb.kb_list_links(request)
            assert len(found["items"]) == 40 and all(row["target_document_id"] == "target" for row in found["items"])
            assert calls == [("s1", "c", "d.md")] * 2

    asyncio.run(scenario())


def test_legacy_outline_counts_links_at_the_requested_path_and_revision(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("dst", "c", "old.md", "legacy body")
            old = await kb.ctx.reads("s1").get("dst")
            await ingest("dst", "c", "new.md", "current body")
            new = await kb.ctx.reads("s1").get("dst")
            kb.ctx._docs["s1"]["dst"] = {1: old, 2: type(new)("dst", 2, new.content)}
            await ingest("oldsrc", "c", "oldsrc.md", "[then](old.md)")
            await ingest("newsrc", "c", "newsrc.md", "[now](new.md) [more](new.md)")
            await ingest("stale", "c", "stale.md", "[stale](old.md)")
            await ingest("stale", "c", "stale.md", "revised source")
            await ingest("foreign", "elsewhere", "foreign.md", "[other collection](old.md)")
            async with store.engine.begin() as conn:
                await conn.execute(doc_index.delete().where(doc_index.c.document_id == "dst"))

            for revision, path, source, count in ((1, "old.md", "oldsrc", 1), (2, "new.md", "newsrc", 2)):
                outline_req = SimpleNamespace(
                    scope_id="s1", path_params={"document_id": "dst"}, query={"revision": [str(revision)]}
                )
                outline = await kb.kb_get_outline(outline_req)
                assert (outline["collection_id"], outline["relative_path"], outline["revision"]) == (
                    "c",
                    path,
                    revision,
                )
                assert outline["outline"] == [] and outline["identifiers"] == []
                incoming = await kb.kb_list_links(
                    SimpleNamespace(
                        scope_id="s1",
                        path_params={"document_id": "dst", "revision": str(revision)},
                        query={"direction": ["in"]},
                    )
                )
                assert outline["in_link_count"] == len(incoming["items"]) == count
                assert {link["source_document_id"] for link in incoming["items"]} == {source}
            current = await kb.kb_get_outline(
                SimpleNamespace(scope_id="s1", path_params={"document_id": "dst"}, query={})
            )
            assert current == outline

    asyncio.run(scenario())


def test_navigation_and_exact_search_reuse_checked_readers_only_within_the_request(tmp_path, monkeypatch):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            await ingest("dst", "c", "widget.service.md", "# widget.service")
            await ingest("src1", "c", "guide.md", "[widget.service](widget.service.md)")
            await ingest("src2", "c", "faq.md", "Use [widget.service](widget.service.md)")
            factory = kb.ctx.reads
            readers = []
            allowed = True

            def checked(scope):
                if not allowed:
                    raise PermissionError("scope access was revoked")
                readers.append(scope)
                return factory(scope)

            monkeypatch.setattr(kb.ctx, "reads", checked)
            tree_req = SimpleNamespace(scope_id="s1", query={})
            outline_req = SimpleNamespace(scope_id="s1", path_params={"document_id": "dst"}, query={})
            links_req = SimpleNamespace(scope_id="s1", path_params={"document_id": "dst", "revision": "1"}, query={})
            for endpoint, request in [
                (kb.kb_list_tree, tree_req),
                (kb.kb_get_outline, outline_req),
                (kb.kb_list_links, links_req),
            ]:
                readers.clear()
                await endpoint(request)
                assert readers == ["s1"]
                allowed = False
                with pytest.raises(PermissionError, match="revoked"):
                    await endpoint(request)
                allowed = True

            readers.clear()
            hits, signals = await kb.search_with_signals(
                ["s1", "s2"], "widget.service", "fts", 5, expand_links=1, include_identifier_signals=True
            )
            assert hits and signals[0]["status"] == "resolved_object"
            assert sorted(readers) == ["s1", "s2"]
            allowed = False
            with pytest.raises(PermissionError, match="revoked"):
                await kb.search_with_signals(["s1"], "widget.service", "fts", 5, include_identifier_signals=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize(("maximum", "overlap", "width"), [(360, 40, 311), (100, 20, 48), (100, 20, 51)])
def test_table_definition_only_charges_the_part_that_uses_it(mode, maximum, overlap, width):
    target = "a" * width + ".md"
    body = f"| ID | Detail |\n| --- | --- |\n| A | [ref] db.orders_archive is active |\n\n[ref]: {target}"
    blocks = parse(body.encode(), "guide.md", {"max_chars": maximum, "overlap": overlap, "table_row_mode": mode})
    assert all(len(b["text"]) <= maximum for b in blocks)
    assert any("db.orders_archive" in b["text"] and target not in b["text"] for b in blocks)
    assert [edge["target_path"] for edge in extract_markdown_links(blocks, "guide.md")] == [target]


def test_overlap_does_not_create_a_partial_identifier(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = "x" * 309 + " salesdb.orders_archive " + "y" * 21 + " crm.customers_archive"
            await ingest("src", "c", "guide.md", source)
            result = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            first, second = await store.blocks("s1", "src", result)
            assert "salesdb.orders_archive" in first["text"] and "crm.customers_archive" in second["text"]
            start = source.index("salesdb.orders_archive")
            assert second["locator"]["block_char_start"] not in range(start + 1, start + len("salesdb.orders_archive"))
            _, signals = await kb.search_with_signals(
                ["s1"], "db.orders_archive", "fts", 10, include_identifier_signals=True
            )
            assert signals[0]["status"] == "not_found"

    asyncio.run(scenario())


def test_definition_shrinking_respects_paragraph_identifier_boundaries():
    source = "[r] " + "x" * 72 + " salesdb.orders_archive " + "y" * 40 + "\n\n[r]: d.md"
    blocks = parse(source.encode(), "guide.md", {"max_chars": 100, "overlap": 20})
    assert all(len(b["text"]) <= 100 for b in blocks)
    assert any("salesdb.orders_archive" in b["text"] for b in blocks)
    assert blocks[0]["locator"]["block_char_end"] == source.index("salesdb.orders_archive")


def test_deferred_identifier_preserves_link_opening_owner():
    target = "a" * 95 + ".md"
    source = "x" * 60 + f" [a]({target})"
    blocks = parse(source.encode(), "guide.md", {"max_chars": 100, "overlap": 40})
    assert blocks[1]["locator"]["block_char_start"] > source.index("[a]")
    (edge,) = extract_markdown_links(blocks, "guide.md")
    assert (edge["source_chunk_id"], edge["target_path"]) == (blocks[0]["chunk_id"], target)


def test_definition_shrinking_inside_leading_identifier_does_not_drop_text():
    ident = "a" * 57 + ".md"
    source = f"{ident} [r]\n\n[r]: {'b' * 30}.md"
    blocks = parse(source.encode(), "guide.md", {"max_chars": 80, "overlap": 0})
    assert len(blocks) >= 2
    assert blocks[1]["locator"]["block_char_start"] <= blocks[0]["locator"]["block_char_end"]
    reconstructed = "".join(
        block["text"][: block["locator"]["block_char_end"] - block["locator"]["block_char_start"]] for block in blocks
    )
    assert ident in reconstructed


def test_section_chunks_omits_internal_editing_metadata(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = "# " + "x" * 400 + " sales_daily\n\n[example " + "z" * 400 + "](manual.md)"
            await ingest("src", "c", "guide.md", source)
            head = await kb.ctx.reads("s1").get("src")
            blocks = await store.blocks("s1", "src", head.content["result_id"])
            assert "import_heading_level" in blocks[0]
            items, total = await store.section_chunks("s1", "src", head.content["result_id"], blocks[0]["section_key"])
            assert total == len(items) > 0
            forbidden = {
                "import_text",
                "import_heading_level",
                "source_link_fragment",
                "source_links",
                "table_split_origin",
                "table_continuation_prefix",
            }
            for item in items:
                assert forbidden.isdisjoint(item)
                assert "chunk_id" in item and "text" in item and "ordinal" in item

    asyncio.run(scenario())
