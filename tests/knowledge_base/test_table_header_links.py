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


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize("maximum", [360, 12000])
def test_long_header_reference_survives_ingestion(tmp_path, monkeypatch, mode, maximum):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            monkeypatch.setattr(
                fixtures,
                "parse",
                lambda data, path, _: parse(data, path, {"max_chars": maximum, "overlap": 0, "table_row_mode": mode}),
            )
            header = "a" * 38 + " [dict][r] " + "b" * 38
            source = f"| id | {header} |\n| --- | --- |\n| [row](row.md) | {'w' * 13000} |\n\n[r]: dict.md"
            await ingest("src", "c", "wide.md", source)
            head = await kb.ctx.reads("s1").get("src")
            result = head.content["result_id"]
            blocks = await store.blocks("s1", "src", result)
            assert len(blocks) > 1 and all(len(b["text"]) <= maximum for b in blocks)
            assert any("[dict][r]" in b["text"] and "dict.md" in b["text"] for b in blocks)
            links = await store.links_out("s1", "src", result)
            assert Counter(r["target_path"] for r in links) == {"dict.md": 1, "row.md": 1}
            for target in ("row.md", "dict.md"):
                assert len(await store.links_in("s1", "c", hashlib.sha256(target.encode()).hexdigest())) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_heading_references_and_plain_header_row_anchor(mode):
    source = (
        "# [Catalog][ref]\n\n| id | body |\n| --- | --- |\n| [one](one.md) | "
        + "z" * 4100
        + " |\n\n[ref]: "
        + "a" * 35
        + ".md"
    )
    blocks = parse(source.encode(), "a.md", {"max_chars": 80, "overlap": 0, "table_row_mode": mode})
    assert all(len(b["text"]) <= 80 for b in blocks)
    assert Counter(r["anchor_text"] for r in extract_markdown_links(blocks, "a.md")) == {"Catalog": 1, "one": 1}


def test_authored_paragraph_links_ignore_overlap_hard_cuts_and_code_fences():
    para = "z" * 76 + " [one](b.md) " + "z" * 95 + " [two](" + "x" * 100 + ".md)"
    source = para + "\n\n" + "```\n" + "z" * 126 + "\n[fake](bad.md)\n" + "z" * 100 + "\n```"
    blocks = parse(source.encode(), "a.md", {"max_chars": 100, "overlap": 30})
    links = extract_markdown_links(blocks, "a.md")
    assert [r["anchor_text"] for r in links] == ["one", "two"]
    for link in links:
        block = next(b for b in blocks if b["chunk_id"] == link["source_chunk_id"])
        assert (
            block["locator"]["block_char_start"]
            <= para.index("[" + link["anchor_text"])
            < block["locator"]["block_char_end"]
        )


def test_packed_table_reference_parsing_work_is_linear(monkeypatch):
    from pc_knowledge_base import content

    original = content.required_references
    sizes = []

    def counted(value, environment):
        sizes.append(len(value))
        return original(value, environment)

    monkeypatch.setattr(content, "required_references", counted)
    source = "| H |\n| --- |\n| [one][r] |\n" + "| ordinary row |\n" * 540 + "\n[r]: a.md"
    blocks = parse(source.encode(), "t.md", {"max_chars": 12000, "overlap": 0})
    assert len(blocks) == 1 and len(extract_markdown_links(blocks, "t.md")) == 1
    assert sum(sizes) < 5 * len(source)


def test_plain_oversized_row_keeps_preexisting_chunk_ids():
    body = "| id | body |\n| --- | --- |\n| one | " + "w" * 600 + " |"
    chunks = parse(body.encode(), "wide.md", {"max_chars": 80, "overlap": 0})
    assert len(chunks) > 1
    for i, block in enumerate(chunks):
        old = {
            key: val for key, val in block.items() if key not in {"chunk_id", "table_header_links", "table_body_links"}
        }
        assert identity("parsed", i, old) == block["chunk_id"]


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_oversized_header_link_belongs_to_persisted_slice_showing_it(tmp_path, mode):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            label = "[orders_daily](b.md)"
            source = f"| body | {label} |\n| --- | --- |\n| {'a' * 730} | invoice |\n| short | next |"
            await ingest("src", "c", "a.md", source, table_row_mode=mode)
            result = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            chunks = await store.blocks("s1", "src", result)
            assert label not in chunks[0]["text"]
            (link,) = await store.links_out("s1", "src", result)
            assert link["source_chunk_id"] == next(c["chunk_id"] for c in chunks if label in c["text"])

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize("next_row", ["| z | ok |", "| z | " + "q" * 650 + " |", ""])
def test_header_link_split_in_first_row_is_indexed_on_complete_evidence(tmp_path, mode, next_row):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            link = "[orders_daily](b.md)"
            source = f"| id | {'x' * 233} {link} |\n| --- | --- |\n| {'A' * 90} | {'w' * 600} |\n{next_row}"
            await ingest("src", "c", "guide.md", source, table_row_mode=mode)
            result = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            chunks = await store.blocks("s1", "src", result)
            assert all(link not in chunk["text"] for chunk in chunks[:4])
            (edge,) = await store.links_out("s1", "src", result)
            target = next(chunk for chunk in chunks if edge["source_chunk_id"] == chunk["chunk_id"])
            assert link in target["text"] and len(target["text"]) <= 360
            if next_row:
                assert target["row_id"] == "t0:r1"
            else:
                assert target["text"] == link
            assert len(await store.links_in("s1", "c", hashlib.sha256(b"b.md").hexdigest())) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_later_row_retains_two_identical_authored_header_links_and_its_body_link(mode):
    label = "[same](d.md)"
    source = f"| id | {'x' * 233} {label} {label} |\n| --- | --- |\n| {'A' * 90} | {'w' * 600} |\n| z | {label} |"
    chunks = parse(source.encode(), "guide.md", {"max_chars": 360, "overlap": 0, "table_row_mode": mode})
    links = extract_markdown_links(chunks, "guide.md")
    assert len(links) == 3
    origins = {chunk["chunk_id"]: chunk for chunk in chunks}
    assert all(link["target_path"] == "d.md" and label in origins[link["source_chunk_id"]]["text"] for link in links)
    assert sum(link["source_chunk_id"] == chunks[-1]["chunk_id"] for link in links) == 2


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize("prepend", [False, True])
def test_edit_split_table_body_keeps_copied_prefix_and_authored_links_distinct(tmp_path, mode, prepend):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            label = "[alpha](a.md)"
            source = f"| {label} | B |\n| --- | --- |\n| id | {'z' * 780} |"
            await ingest("src", "c", "guide.md", source, table_row_mode=mode, max_chars=120, overlap=0)
            head = await kb.ctx.reads("s1").get("src")
            head.lineage = SimpleNamespace(sources=[])
            writer = MagicMock()
            writer.get = AsyncMock(return_value=head)
            tx = writer.transaction.return_value.__aenter__.return_value
            chunks = await store.blocks("s1", "src", head.content["result_id"])
            edited = chunks[1]
            copied = edited["text"].replace("zz", "zy", 1)
            assert copied.startswith(f"{label}: id | B: ")
            target_hash = hashlib.sha256(b"a.md").hexdigest()

            async def apply(new_text, expected_in_slice):
                req = SimpleNamespace(
                    scope_id="s1",
                    artifact_id="src",
                    expected_revision=1,
                    content={"operation": "edit_chunk", "chunk_id": edited["chunk_id"], "text": new_text},
                )
                await kb.update_artifact(req, writer)
                head.content = tx.put.await_args.kwargs["content"]
                edges = await store.links_out("s1", "src", head.content["result_id"])
                assert len(edges) == 1 + expected_in_slice
                assert sum(link["source_chunk_id"] == edited["chunk_id"] for link in edges) == expected_in_slice
                incoming = await store.links_in("s1", "c", target_hash)
                assert sum(link["result_id"] == head.content["result_id"] for link in incoming) == len(edges)

            await apply(copied, 0)
            copied = copied.replace(": id", ": key", 1)
            await apply(copied, 0)
            await apply(f"{copied} authored {label}", 1)
            await apply(copied, 0)
            # Removing the rendered copy must preserve the identical, newly authored occurrence.
            if prepend:
                authored = f"{label} is a new body reference. "
                await apply(authored + copied, 1)
                await apply(authored + copied.removeprefix(label), 1)
            else:
                await apply(f"{copied} authored {label}", 1)
                await apply(f"{copied.removeprefix(label)} authored {label}", 1)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_split_header_and_identical_body_link_own_their_actual_source_cells(mode):
    spelling = "[same](d.md)"
    first = f"| {'A' * 90} | {'w' * 500} BODY {spelling} |"
    source = f"| id | {'x' * 245} {spelling} |\n| --- | --- |\n{first}\n| z | ok |"
    chunks = parse(source.encode(), "a.md", {"max_chars": 360, "overlap": 0, "table_row_mode": mode})
    origins = {c["chunk_id"]: c for c in chunks}
    links = [origins[e["source_chunk_id"]] for e in extract_markdown_links(chunks, "a.md")]
    assert len(links) == 2
    assert [(c["row_id"], spelling in c["text"]) for c in links] == [("t0:r0", True), ("t0:r1", True)]
    assert "BODY " + spelling in links[0]["text"]


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_repeated_anchor_never_claims_later_body_link_with_same_spelling(mode):
    spelling = "[same](d.md)"
    source = f"| {spelling} | note |\n| --- | --- |\n| first | ordinary |\n| id | {'w' * 960} BODY {spelling} |"
    chunks = parse(source.encode(), "a.md", {"max_chars": 360, "overlap": 0, "table_row_mode": mode})
    origins = {c["chunk_id"]: c for c in chunks}
    links = [origins[e["source_chunk_id"]] for e in extract_markdown_links(chunks, "a.md")]
    assert len(links) == 2
    assert links[0]["row_id"] == "t0:r0"
    assert links[1]["part_index"] > 0 and "BODY " + spelling in links[1]["text"]


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_cut_occurrences_sharing_reference_retain_independent_evidence(mode):
    source = (
        f"| id | {'x' * 245} [hdr][r] |\n| --- | --- |\n"
        f"| {'A' * 90} | {'w' * 600} |\n| {'B' * 90} | {'y' * 203} [body][r] {'z' * 400} |\n\n[r]: dict.md"
    )
    chunks = parse(source.encode(), "a.md", {"max_chars": 360, "overlap": 0, "table_row_mode": mode})
    origins = {c["chunk_id"]: c for c in chunks}
    edges = extract_markdown_links(chunks, "a.md")
    assert {e["anchor_text"]: e["target_path"] for e in edges} == {"hdr": "dict.md", "body": "dict.md"}
    assert len(edges) == 2
    for edge in edges:
        text = origins[edge["source_chunk_id"]]["text"]
        assert f"[{edge['anchor_text']}][r]" in text and "[R]: <dict.md>" in text
        assert len(text) <= 360


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_cut_reference_image_keeps_its_reference_without_creating_an_edge(mode):
    source = (
        f"| id | label |\n| --- | --- |\n| {'A' * 90} | {'w' * 216} ![diagram][img] {'z' * 400} |\n\n[img]: diagram.png"
    )
    chunks = parse(source.encode(), "a.md", {"max_chars": 360, "overlap": 0, "table_row_mode": mode})
    assert all(len(c["text"]) <= 360 for c in chunks)
    assert any("![diagram][img]" in c["text"] and "[IMG]: <diagram.png>" in c["text"] for c in chunks)
    assert extract_markdown_links(chunks, "a.md") == []


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize("maximum", [360, 11990])
def test_edit_repetitive_long_table_slice_does_not_reauthor_copied_link(tmp_path, mode, maximum):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            notes = "[code](c.md) [mod](m.md) [dom](o.md) quoted docs mode c.d. "
            source = f"| [doc](d.md) | Notes |\n| --- | --- |\n| row1 | {notes * (2 * maximum // len(notes) + 1)} |"
            await ingest("src", "c", "guide.md", source, table_row_mode=mode, max_chars=maximum, overlap=0)
            head = await kb.ctx.reads("s1").get("src")
            head.lineage = SimpleNamespace(sources=[])
            result = head.content["result_id"]
            # The default links API page is smaller than the high-density 12k case.
            old_edges = await store.links_out("s1", "src", result, limit=5000)
            chunks = await store.blocks("s1", "src", result)
            part = chunks[1]
            assert part["part_index"] == 1 and len(part["text"]) >= 200 and part["text"].startswith("[doc](d.md)")
            edited = "Note: " + part["text"].replace("row1", "row2", 1)
            writer = MagicMock()
            writer.get = AsyncMock(return_value=head)
            req = SimpleNamespace(
                scope_id="s1",
                artifact_id="src",
                expected_revision=1,
                content={"operation": "edit_chunk", "chunk_id": part["chunk_id"], "text": edited},
            )
            await kb.update_artifact(req, writer)
            published = writer.transaction.return_value.__aenter__.return_value.put.await_args.kwargs["content"]
            edges = await store.links_out("s1", "src", published["result_id"], limit=5000)
            assert Counter(e["target_path"] for e in edges) == Counter(e["target_path"] for e in old_edges)
            (doc,) = [e for e in edges if e["target_path"] == "d.md"]
            assert doc["source_chunk_id"] == chunks[0]["chunk_id"]

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize("first", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_edit_body_link_before_identical_next_column_header(tmp_path, monkeypatch, mode, first, legacy):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            link = "[H](h.md)"
            wide = f"| {link} | {'x' * 550} |"
            rows = [wide, "| a | b |"] if first else ["| a | b |", wide]
            source = f"| Col1 | {link} |\n| --- | --- |\n" + "\n".join(rows)
            if legacy:

                def previous_parse(*args):
                    blocks = parse(*args)
                    for block in blocks:
                        block.pop("table_edit_origins", None)
                    return blocks

                monkeypatch.setattr(fixtures, "parse", previous_parse)
            await ingest("src", "c", "guide.md", source, table_row_mode=mode)
            head = await kb.ctx.reads("s1").get("src")
            head.lineage = SimpleNamespace(sources=[])
            blocks = await store.blocks("s1", "src", head.content["result_id"])
            part = next(b for b in blocks if b["part_index"] == 0 and b["text"].startswith(f"Col1: {link} |"))
            assert part.get("table_edit_origins") == (None if legacy else [-1, 0 if first else None])
            assert all("table_edit_origins" not in b for b in blocks if b["part_total"] == 1)
            writer = MagicMock()
            writer.get = AsyncMock(return_value=head)
            req = SimpleNamespace(
                scope_id="s1",
                artifact_id="src",
                expected_revision=1,
                content={
                    "operation": "edit_chunk",
                    "chunk_id": part["chunk_id"],
                    "text": part["text"].replace(link, "", 1),
                },
            )
            await kb.update_artifact(req, writer)
            published = writer.transaction.return_value.__aenter__.return_value.put.await_args.kwargs["content"]
            (edge,) = await store.links_out("s1", "src", published["result_id"])
            assert edge["target_path"] == "h.md"
            assert edge["source_chunk_id"] == (part["chunk_id"] if first else blocks[0]["chunk_id"])

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_replacing_copied_link_with_same_link_in_new_body_counts_both(tmp_path, mode):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            link = "[alpha](a.md)"
            await ingest(
                "src", "c", "guide.md", f"| {link} | B |\n| --- | --- |\n| id | {'z' * 850} |", table_row_mode=mode
            )
            head = await kb.ctx.reads("s1").get("src")
            head.lineage = SimpleNamespace(sources=[])
            blocks = await store.blocks("s1", "src", head.content["result_id"])
            part = blocks[1]
            assert "table_edit_origins" not in part
            writer = MagicMock()
            writer.get = AsyncMock(return_value=head)
            req = SimpleNamespace(
                scope_id="s1",
                artifact_id="src",
                expected_revision=1,
                content={
                    "operation": "edit_chunk",
                    "chunk_id": part["chunk_id"],
                    "text": f"A new document reference appears in the revised prose. Read {link} for a complete example.",
                },
            )
            await kb.update_artifact(req, writer)
            published = writer.transaction.return_value.__aenter__.return_value.put.await_args.kwargs["content"]
            edges = await store.links_out("s1", "src", published["result_id"])
            assert Counter(e["source_chunk_id"] for e in edges) == {blocks[0]["chunk_id"]: 1, part["chunk_id"]: 1}

    asyncio.run(scenario())
