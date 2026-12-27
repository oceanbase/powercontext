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


def test_citation_direction_and_resolved_summary(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "a", "start.md", "# 集合\n\n## 联系人\n\n[小林](red.md)\n")
            await ingest("dst", "a", "red.md", "# Reference\n\nA long description.\n")
            for option in ("auto", 1):
                hits, _ = await kb.search_with_signals(["s1"], "联系人", "fts", 10, expand_links=option)
                (outgoing,) = hits[0]["related_links"]
                assert outgoing["target_revision"] == 1
                assert "A long description" in outgoing["target_abstract"]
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


def test_auto_uses_matching_active_summary_without_more_target_lookups(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("guide", "a", "guide.md", "# Guide\n\n## Maintainers\n\n[Ada](ada.md) [Lin](lin.md)")
            await ingest("one", "a", "ada.md", "# Ada\n\nRotations every Friday")
            await ingest("two", "a", "lin.md", "# Lin\n\nOutside team")
            store.doc_index_by_path = AsyncMock(wraps=store.doc_index_by_path)
            hits, _ = await kb.search_with_signals(["s1"], "maintainers rotations", "fts", 10, expand_links="auto")
            guide = next(h for h in hits if h["relative_path"] == "guide.md" and "related_links" in h)
            links = {link["target_path"]: link for link in guide["related_links"]}
            assert "Rotations" in links["ada.md"]["target_abstract"]
            assert "Outside team" in links["lin.md"]["target_abstract"]
            assert store.doc_index_by_path.await_count == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("fragment", ["2b_rev8", "chapter_2b_rev8.md"])
def test_auto_can_expand_a_later_filename_match_without_reranking(tmp_path, fragment):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            for doc in ("alpha", "beta", "gamma"):
                await ingest(doc, "a", doc + ".md", "# Owners\n\n[Maintainer](team.md)")
            await ingest("ref", "a", "guide/chapter_2b_rev8.md", "# Owners\n\n[Directory](contacts.md)")
            candidates = store.candidates

            async def ranked(*args, **kwargs):
                rows = await candidates(*args, **kwargs)
                return [{**row, "score": 0.0 if row["document_id"] == "ref" else 1.0} for row in rows]

            store.candidates = ranked
            store.links_out = AsyncMock(wraps=store.links_out)
            hits, _ = await kb.search_with_signals(
                ["s1"], f"owners {fragment}", "fts", 10, expand_document=False, expand_links="auto"
            )
            assert len(hits) == 4 and hits[-1]["relative_path"] == "guide/chapter_2b_rev8.md"
            assert hits[-1]["related_links"][0]["anchor_text"] == "Directory"
            assert "related_links" in hits[0]
            assert store.links_out.await_count == 2

    asyncio.run(scenario())


def test_auto_summary_deduplication_and_fanout_limit(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            for name in ("blue", "red", "green"):
                await ingest(name, "a", f"{name}.md", f"# Palette\n\nColour {name}")
            await ingest("pair", "a", "pair.md", "# Pair\n\n[blue](blue.md) [another](blue.md#more)")
            await ingest("many", "a", "many.md", "# Many\n\n[blue](blue.md) [red](red.md) [green](green.md)")
            repeated = " ".join(f"[blue](blue.md#{i})" for i in range(11))
            await ingest("long", "a", "long.md", "# Long\n\n" + repeated)
            for name, count, expected in (("pair", 2, 1), ("many", 3, 0), ("long", 10, 0)):
                for option in ("auto", 1):
                    hits, _ = await kb.search_with_signals(["s1"], name, "fts", 10, expand_links=option)
                    links = hits[0]["related_links"]
                    assert len(links) == count
                    assert hits[0]["links_truncated"] == (name == "long")
                    assert all(link["target_revision"] == 1 for link in links)
                    assert sum(bool(link["target_abstract"]) for link in links) == (
                        expected if option == "auto" else len(links)
                    )

    asyncio.run(scenario())


def test_compact_citation_keeps_heading_and_distinct_destinations(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, _, ingest):
            await ingest(
                "source",
                "a",
                "start.md",
                "# Partners\n\n[core.v2 team](dir/core.v2.md) [score.v2](core.v2.md) [core.v2](core.v2.md#notes)",
            )
            for option in ("auto", 1):
                hits, _ = await kb.search_with_signals(["s1"], "partners", "fts", 10, expand_links=option)
                links = {link["anchor_text"]: link for link in hits[0]["related_links"]}
                assert links["core.v2 team"]["evidence_text"] == "【Partners】 core.v2 team"
                assert links["core.v2 team"]["target_path"] == "dir/core.v2.md"
                assert links["score.v2"]["evidence_text"] == "【Partners】 score.v2 → core.v2.md"
                assert links["core.v2"]["evidence_text"] == "【Partners】 core.v2 → core.v2.md"
                assert links["core.v2"]["target_fragment"] == "notes"

    asyncio.run(scenario())
