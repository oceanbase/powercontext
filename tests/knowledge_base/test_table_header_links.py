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

"""Link rows represent authored occurrences, including repeated links in different table cells."""

import asyncio
import hashlib
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
import pc_knowledge_base.service as service
from pc_knowledge_base.content import extract_markdown_links, parse, parse_document
from pc_knowledge_base.models import identity

from tests.knowledge_base import test_retrieval_optimization as fixtures


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_table_header_copies_preserve_authored_links_and_their_chunks(mode):
    header = "| [same][def] | [same][def] |\n| --- | --- |\n"
    source = (
        header
        + "| r0 | [same][def] |\n| r1 | [same][def] |\n| r2 | plain |\n\n"
        + "Next table.\n\n"
        + header
        + "| r3 | plain |\n| r4 | plain |\n\n[def]: ./d.md\n"
    )
    chunks = parse(source.encode(), "guide.md", {"max_chars": 96, "overlap": 0, "table_row_mode": mode})
    table_chunks = [block for block in chunks if "table_id" in block]
    assert len({block["table_id"] for block in table_chunks}) == 2
    assert all(block["part_total"] == 1 for block in table_chunks)
    assert len(table_chunks) > 2
    # Updating unrelated body text must not make a synthetic header a new occurrence.
    table_chunks[1].update(text=table_chunks[1]["text"].replace("r1", "edited"), manually_modified=True)
    links = extract_markdown_links(chunks, "guide.md")
    assert [link["target_path"] for link in links] == ["d.md"] * 6
    by_chunk = Counter(link["source_chunk_id"] for link in links)
    for table_id in ("t0", "t1"):
        parts = [block for block in table_chunks if block["table_id"] == table_id]
        for index, part in enumerate(parts):
            body_count = part["text"].count("[same][def]") - 2
            assert by_chunk[part["chunk_id"]] == int(index == 0) * 2 + body_count


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_oversized_rows_count_source_links_even_when_labels_repeat_or_are_truncated(mode):
    source = (
        "| [a](h.md) | [a very long header label](wide.md) |\n| --- | --- |\n"
        + "| [body](b.md) | "
        + "z" * 221
        + " [tail](tail.md) |\n"
        + "| [body](b.md) | "
        + "w" * 210
        + " |\n"
    )
    chunks = parse(source.encode(), "guide.md", {"max_chars": 80, "overlap": 0, "table_row_mode": mode})
    assert all(block["part_total"] > 1 for block in chunks)
    links = extract_markdown_links(chunks, "guide.md")
    assert Counter(link["target_path"] for link in links) == {"h.md": 1, "wide.md": 1, "b.md": 2, "tail.md": 1}
    assert all(
        link["source_chunk_id"] == chunks[0]["chunk_id"] for link in links if link["target_path"] in {"h.md", "wide.md"}
    )
    assert len({link["source_chunk_id"] for link in links if link["target_path"] == "b.md"}) == 2


def test_reprocessing_legacy_table_replaces_duplicate_edges_in_active_outline(tmp_path, monkeypatch):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("dst", "c", "d.md", "# Dictionary\n")
            source = "# needle\n\n| [Dict](d.md) |\n| --- |\n" + "".join(f"| row {i} {'x' * 52} |\n" for i in range(60))
            chunking = {"max_chars": 360, "overlap": 40}
            current = parse(source.encode(), "guide.md", chunking)
            legacy = []
            for ordinal, block in enumerate(current):
                fields = {
                    k: v for k, v in block.items() if k not in {"chunk_id", "table_header_links", "table_body_links"}
                }
                legacy.append({**fields, "chunk_id": identity("parsed", ordinal, fields)})
            assert len(legacy) > 10
            with monkeypatch.context() as old:
                # The old indexer interpreted every rendered table as its own source.
                old.setattr(
                    service,
                    "extract_markdown_links",
                    lambda blocks, path: [link for b in blocks for link in extract_markdown_links([b], path)],
                )
                old.setattr(fixtures, "parse", lambda *_: legacy)
                await ingest("src", "c", "guide.md", source)
            previous = await kb.ctx.reads("s1").get("src")
            parsed = parse_document(source.encode(), "guide.md")
            previous.content.update(
                content_digest=hashlib.sha256(source.encode()).hexdigest(),
                chunking=chunking,
                parser_profile=parsed.profile.model_dump(mode="json"),
                parsed_result_id=parsed.result_id,
            )
            first_result = previous.content["result_id"]
            pinned = {
                **previous.content,
                "document_id": "src",
                "force_reprocess": True,
                "base_revision": 1,
                "snapshot": "snapshot",
                "manual_edits_policy": "reject",
            }
            await store.add_resource(
                "s1", "request", "req", {"pinned": pinned, "original_source": pinned["original_source"]}, "sp1"
            )
            processing = SimpleNamespace(
                ref="req",
                projection={
                    "key": "req",
                    "payload": {"request_key": "req", "original_source": pinned["original_source"]},
                },
            )
            kb.snapshots = SimpleNamespace(read=lambda *_: source.encode())
            writer = MagicMock()
            writer.get = AsyncMock(side_effect=lambda _, revision=None: previous if revision is None else None)
            writer.put = AsyncMock()
            writer.transaction.return_value.__aenter__.return_value = writer
            await kb.generate(SimpleNamespace(scope_id="s1", sources=[processing]), writer)
            writer.put.assert_awaited_once()
            published = writer.put.await_args
            assert published is not None
            assert published.kwargs["expected_revision"] == 1
            previous.content = published.kwargs["content"]
            new_result = previous.content["result_id"]
            assert first_result != new_result
            assert len(await store.links_out("s1", "src", first_result)) == len(legacy)
            assert len(await store.links_out("s1", "src", new_result)) == 1

            async def outline(doc):
                return await kb.kb_get_outline(
                    SimpleNamespace(scope_id="s1", path_params={"document_id": doc}, query={})
                )

            assert (await outline("src"))["out_link_count"] == (await outline("dst"))["in_link_count"] == 1
            hits, _ = await kb.search_with_signals(["s1"], "needle", "fts", 10, expand_links=1)
            hit = next(h for h in hits if h["relative_path"] == "guide.md")
            assert [link["target_path"] for link in hit["related_links"]] == ["d.md"]
            assert not hit["links_truncated"]

    asyncio.run(scenario())
