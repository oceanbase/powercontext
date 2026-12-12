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
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.models import Retrieve
from pc_knowledge_base.service import _link_heading_pattern

from tests.knowledge_base.test_retrieval_optimization import indexed_library


def test_link_expansion_options():
    assert Retrieve(query="ref").expand_links == 0
    assert Retrieve(query="ref", expand_links=1).expand_links == 1
    assert Retrieve(query="ref", expand_links="auto").expand_links == "auto"
    with pytest.raises(ValidationError):
        Retrieve.model_validate({"query": "ref", "expand_links": 2})


def test_auto_matches_query_words_not_numbers_or_english_substrings():
    assert _link_heading_pattern("12500") is None
    pattern = _link_heading_pattern("log 12500 中文")
    assert pattern and pattern.search("LOG folder") and pattern.search("中文说明")
    assert pattern.search("查看Log文件")
    assert not pattern.search("catalog 12500")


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
        async with indexed_library(tmp_path) as (kb, _, ingest):
            await ingest("src", "a", "start.md", "# 集合\n\n## 联系人\n\n[小林](red.md)\n")
            await ingest("dst", "a", "red.md", "# Reference\n\nA long description.\n")
            for option in ("auto", 1):
                hits, _ = await kb.search_with_signals(["s1"], "联系人", "fts", 10, expand_links=option)
                (outgoing,) = hits[0]["related_links"]
                assert outgoing["target_revision"] == 1
                assert bool(outgoing["target_abstract"]) == (option == 1)
                assert outgoing["evidence_text"] == "【联系人】 小林 → red.md"
            hits, _ = await kb.search_with_signals(["s1"], "description", "fts", 10, expand_links=1)
            (incoming,) = hits[0]["related_links"]
            assert incoming["direction"] == "in"
            assert incoming["source_path"] == "start.md"
            assert incoming["evidence_text"] == outgoing["evidence_text"]

    asyncio.run(scenario())
