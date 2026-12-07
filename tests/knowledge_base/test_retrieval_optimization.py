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
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.content import (
    extract_high_confidence_identifiers,
    identifier_token,
    parse,
)
from pc_knowledge_base.service import KnowledgeBase
from pc_knowledge_base.store import Store

from powercontext.builtin.plugins.storage import SQLitePluginStorage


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


def test_oversized_table_header_terminates_cleanly():
    body = "| id | " + "h" * 400 + " |\n| --- | --- |\n| key | value |\n"
    chunks = parse(body.encode(), "wide.md", {"max_chars": 360, "overlap": 40})
    assert len(chunks) >= 1
    assert all(len(c["text"]) <= 360 for c in chunks)
    assert any("value" in c["text"] for c in chunks)


def test_tree_and_links_pagination_and_like_escape_and_rrf_contract(tmp_path):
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

    async def scenario():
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

            async def ingest(doc_id, coll_id, rel_path, body):
                blocks = parse(body.encode(), rel_path, {"max_chars": 360, "overlap": 40})
                manifest = await kb.prepare(
                    "s1",
                    doc_id,
                    {"relative_path": rel_path, "collection_id": coll_id, "original_source": {"kind": "local"}},
                    blocks,
                )
                docs["s1"][doc_id] = {1: FakeArtifact(doc_id, 1, manifest)}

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
        finally:
            await storage.aclose()

    asyncio.run(scenario())
