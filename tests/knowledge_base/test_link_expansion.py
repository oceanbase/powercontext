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

"""Optional relationship evidence in plugin retrieval."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import jieba
import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.models import Retrieve
from pc_knowledge_base.service import _link_heading_matcher

from tests.knowledge_base.test_retrieval_optimization import indexed_library


def test_link_expansion_options():
    assert Retrieve(query="ref").expand_links == 0
    assert Retrieve(query="ref", expand_links=1).expand_links == 1
    assert Retrieve(query="ref", expand_links="auto").expand_links == "auto"
    with pytest.raises(ValidationError):
        Retrieve.model_validate({"query": "ref", "expand_links": 2})


def test_auto_matches_query_words_not_numbers_or_english_substrings():
    assert _link_heading_matcher("12500") is None
    matches = _link_heading_matcher("log 12500 中文")
    assert matches and matches("LOG folder") and matches("中文说明")
    assert matches("查看Log文件")
    assert not matches("catalog 12500")
    owners = _link_heading_matcher("who are the owners")
    assert owners and owners("service_OWNERS") and not owners("coowners")
    inputs = _link_heading_matcher("输入")
    assert inputs and inputs("输入字段") and not inputs("传输入口")


def test_auto_only_segments_distinct_candidate_headings():
    query = "输入 " * 500
    with patch.object(jieba, "cut_for_search", wraps=jieba.cut_for_search) as segment:
        matches = _link_heading_matcher(query)
        assert matches and not matches("文档目录")
        assert matches("输入字段") and matches("输入字段")
        assert [call.args[0] for call in segment.call_args_list] == [query, "输入字段"]


def test_auto_selects_source_headings_before_limiting_and_preserves_scope(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            noise = " ".join(f"[ref{i}](ref{i}.md)" for i in range(15))
            await ingest(
                "src",
                "a",
                "guide/service.md",
                f"# Service\n\nneedle\n\n## Notes\n\n{noise}\n\n## Service Owners\n\n[Red](red.md) [Private](../private.md)\n",
            )
            await ingest("other", "b", "guide/red.md", "# Secret owner\n")
            await ingest("incoming", "a", "guide/index.md", "# Owners\n\n[Catalog](service.md)\n")
            store.links_in = AsyncMock(side_effect=AssertionError("unexpected incoming scan"))
            store.links_out = AsyncMock(wraps=store.links_out)
            for option in (0, "auto"):
                hits, _ = await kb.search_with_signals(["s1"], "needle", "fts", 10, expand_links=option)
                assert hits and all("related_links" not in h for h in hits)
            store.links_out.assert_not_awaited()
            hits, _ = await kb.search_with_signals(
                ["s1"], "needle owners", "fts", 10, expand_links="auto", collection_id="a", path_prefix="guide/"
            )
            first, *rest = [h for h in hits if h["relative_path"] == "guide/service.md"]
            assert rest and not any("related_links" in h for h in rest)
            (link,) = first["related_links"]
            assert not first["links_truncated"]
            assert link["anchor_text"] == "Red"
            assert link["evidence_text"] == "【Service Owners】 Red → guide/red.md"
            assert link["target_revision"] is None and link["target_abstract"] is None

    asyncio.run(scenario())


def test_citation_direction_and_auto_no_summary(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "a", "start.md", "# 集合\n\n## 联系人\n\n[小林](red.md)\n")
            await ingest("dst", "a", "red.md", "# Reference\n\nA long description.\n")
            for option in ("auto", 1):
                hits, _ = await kb.search_with_signals(["s1"], "联系人", "fts", 10, expand_links=option)
                (outgoing,) = hits[0]["related_links"]
                assert outgoing["target_revision"] == 1
                assert bool(outgoing["target_abstract"]) == (option == 1)
                assert outgoing["evidence_text"] == "【联系人】 小林 → red.md"
            store.doc_index_rows = AsyncMock(wraps=store.doc_index_rows)
            hits, _ = await kb.search_with_signals(["s1"], "description", "fts", 10, expand_links=1)
            (incoming,) = hits[0]["related_links"]
            assert incoming["direction"] == "in"
            assert incoming["source_path"] == "start.md"
            # An unambiguous full path is available without fetching the source outline.
            assert incoming["evidence_text"] == "【集合 > 联系人】 小林 → red.md"
            store.doc_index_rows.assert_not_awaited()

    asyncio.run(scenario())


def test_citations_batch_only_missing_hashed_titles_and_keep_literal_separator(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("target", "a", "target.md", "# Destination\n\nneedle")
            await ingest("short", "a", "short.md", "# Cost > Budget\n\n[short](target.md)")
            for i in range(2):
                await ingest(
                    f"long{i}",
                    "a",
                    f"long{i}.md",
                    f"# {'x' * 260}\n\n## Cost > Budget {i}\n\n[long{i}](target.md)",
                )
            store.doc_index_rows = AsyncMock(wraps=store.doc_index_rows)
            hits, _ = await kb.search_with_signals(["s1"], "needle", "fts", 1, expand_links=1)
            expected = {
                "【Cost > Budget】 short → target.md",
                "【Cost > Budget 0】 long0 → target.md",
                "【Cost > Budget 1】 long1 → target.md",
            }
            assert {link["evidence_text"] for link in hits[0]["related_links"]} == expected
            store.doc_index_rows.assert_awaited_once()
            assert {doc for _, doc, _ in store.doc_index_rows.await_args_list[0].args[0]} == {"long0", "long1"}

            store.doc_index_rows.reset_mock()
            hits, _ = await kb.search_with_signals(["s1"], "budget", "fts", 10, expand_links=1)
            assert {link["evidence_text"] for hit in hits for link in hit["related_links"]} == expected
            store.doc_index_rows.assert_not_awaited()

    asyncio.run(scenario())
