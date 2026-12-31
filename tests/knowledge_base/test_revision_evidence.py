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


"""End-to-end plugin regressions for structured evidence, revisions and coverage."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError

from tests.knowledge_base import test_retrieval_optimization as fixtures


async def edit_chunk(kb, store, *, new=None, index=0):
    head = await kb.ctx.reads("s1").get("src")
    head.lineage = SimpleNamespace(sources=[])
    blocks = await store.blocks("s1", "src", head.content["result_id"])
    first = blocks[index]
    content = {"operation": "remove_chunk", "chunk_id": first["chunk_id"]}
    if new is not None:
        content.update(operation="edit_chunk", text=new(first["text"]))
    writer = MagicMock()
    writer.get = AsyncMock(return_value=head)
    request = SimpleNamespace(scope_id="s1", artifact_id="src", expected_revision=1, content=content)
    await kb.update_artifact(request, writer)
    head.content = writer.transaction.return_value.__aenter__.return_value.put.await_args.kwargs["content"]
    return head.content["result_id"]


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_independent_references_and_heading_evidence(tmp_path, mode):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            heading = "开头" * 20 + " my_unique_section " + "结尾" * 20
            notes = " ".join(f"[item{i}][r{i}] " + "word " * 23 for i in range(4))
            definitions = "\n".join(f"[r{i}]: " + "a" * 75 + f"{i}.md" for i in range(4))
            source = f"# Guide\n\n## {heading}\n\n| Name | Notes |\n| --- | --- |\n| Test | {notes} |\n\n{definitions}"
            await ingest("src", "c", "guide.md", source, table_row_mode=mode)
            head = await kb.ctx.reads("s1").get("src")
            result = head.content["result_id"]
            blocks = {b["chunk_id"]: b["text"] for b in await store.blocks("s1", "src", result)}
            assert all(len(s) <= 360 for s in blocks.values())
            edges = await store.links_out("s1", "src", result)
            assert sorted(e["anchor_text"] for e in edges) == [f"item{i}" for i in range(4)]
            for edge in edges:
                evidence = blocks[edge["source_chunk_id"]]
                assert edge["anchor_text"] in evidence and edge["target_path"] in evidence
            hits, signals = await kb.search_with_signals(
                ["s1"], "my_unique_section", "fts", 10, include_identifier_signals=True
            )
            assert any(heading in h["text"] for h in hits)
            assert signals[0]["status"] == "text_mention_only"

    asyncio.run(scenario())


def test_edit_updates_title_descendants_signals_and_links(tmp_path):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            await ingest(
                "src", "c", "guide.md", "# old_table\n\nbody\n\n## Child\n\n[see](d.md)\n\n# old_table\n\nnext"
            )
            result = await edit_chunk(kb, store, new=lambda s: s.replace("old_table", "new_table"))
            outline = await kb.kb_get_outline(
                SimpleNamespace(scope_id="s1", path_params={"document_id": "src"}, query={})
            )
            assert outline["doc_title"] == "new_table"
            assert [o["heading_path"] for o in outline["outline"]] == [
                ["new_table"],
                ["new_table", "Child"],
                ["old_table"],
            ]
            (edge,) = await store.links_out("s1", "src", result)
            assert edge["source_section_key"] == "new_table > Child#0"
            _, signals = await kb.search_with_signals(
                ["s1"], "new_table old_table", "fts", 10, include_identifier_signals=True
            )
            assert {s["identifier"]: s["status"] for s in signals} == {
                "new_table": "resolved_object",
                "old_table": "text_mention_only",
            }

    asyncio.run(scenario())


def test_edit_preserves_original_markdown_lines(tmp_path):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "# Guide\n\nOriginal body.")
            result = await edit_chunk(kb, store, new=lambda _: "# Guide\n\nNew\nbody.")
            (block,) = await store.blocks("s1", "src", result)
            assert block["manually_modified"] is True
            assert (block["locator"]["line_start"], block["locator"]["line_end"]) == (1, 3)

    asyncio.run(scenario())


def test_demoting_heading_reparents_former_children(tmp_path):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            source = "# Guide\n\n## Old\n\n#### Nested\n\n### Child\n\n#### Leaf\n\n## Next"
            await ingest("src", "c", "guide.md", source)
            result = await edit_chunk(kb, store, index=1, new=lambda _: "### New")
            index = await store.doc_index_row("s1", "src", result)
            assert [entry["heading_path"] for entry in index["outline_json"]] == [
                ["Guide"],
                ["Guide", "New"],
                ["Guide", "New", "Nested"],
                ["Guide", "Child"],
                ["Guide", "Child", "Leaf"],
                ["Guide", "Next"],
            ]
            result = await edit_chunk(kb, store, index=5, new=lambda _: "#### Next")
            index = await store.doc_index_row("s1", "src", result)
            assert index["outline_json"][-1]["heading_path"] == ["Guide", "Child", "Next"]

    asyncio.run(scenario())


def test_promoting_heading_adopts_former_siblings_until_next_peer(tmp_path):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            source = "# Guide\n\n### Parent\n\n#### Old\n\n#### Sibling\n\n### Peer"
            await ingest("src", "c", "guide.md", source)
            result = await edit_chunk(kb, store, index=2, new=lambda _: "### New")
            index = await store.doc_index_row("s1", "src", result)
            assert [entry["heading_path"] for entry in index["outline_json"]] == [
                ["Guide"],
                ["Guide", "Parent"],
                ["Guide", "New"],
                ["Guide", "New", "Sibling"],
                ["Guide", "Peer"],
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize("table", [False, True])
@pytest.mark.parametrize("change", ["escape", "fence", "inline"])
def test_edit_disables_split_markdown_link(tmp_path, table, change):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            body = "x" * 347 + " [orders_daily](old.md)"
            if table:
                body = "| Name |\n| --- |\n| [orders_daily" + "x" * 400 + "](old.md) |"
            await ingest("src", "c", "guide.md", body, overlap=0)
            head = await kb.ctx.reads("s1").get("src")
            (edge,) = await store.links_out("s1", "src", head.content["result_id"])
            assert edge["target_path"] == "old.md"

            def disable(text):
                assert "[" in text and "old.md" not in text
                if change == "escape":
                    return text.replace("[", r"\[")
                if change == "fence":
                    return "~~~\n" + text
                return f"`{text}`"

            result = await edit_chunk(kb, store, new=disable)
            assert not await store.links_out("s1", "src", result)

    asyncio.run(scenario())


@pytest.mark.parametrize("references", [False, True])
def test_edit_preserves_cross_slice_link_until_fragment_is_removed(tmp_path, references):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            beginning = "x [x][x] " if references else ""
            source = beginning.ljust(302, "x") + " [" + "a" * 78 + "](d.md) " + "z" * 430
            if references:
                source += "\n\n[x]: x.md"
            await ingest("src", "c", "guide.md", source)
            for prefix in ("y", "z"):
                result = await edit_chunk(kb, store, new=lambda s, p=prefix: p + s[1:])
                edges = await store.links_out("s1", "src", result)
                assert sorted(e["target_path"] for e in edges) == (["d.md", "x.md"] if references else ["d.md"])
            if references:
                result = await edit_chunk(kb, store, new=lambda s: s.replace("x.md", "y.md"))
                edges = await store.links_out("s1", "src", result)
                assert sorted(e["target_path"] for e in edges) == ["d.md", "y.md"]
                result = await edit_chunk(kb, store, new=lambda s: s.split("\n\n")[0].replace("[x][x]", "plain"))
                (edge,) = await store.links_out("s1", "src", result)
                assert edge["target_path"] == "d.md"
            result = await edit_chunk(kb, store, new=lambda s: s.split("[")[0])
            assert not await store.links_out("s1", "src", result)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize("legacy", [True, False])
def test_remove_owner_preserves_one_complete_header_copy(tmp_path, mode, legacy, monkeypatch):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            if legacy:
                parse = fixtures.parse

                def old_parse(*args):
                    blocks = parse(*args)
                    for b in blocks:
                        b.pop("table_header_copies", None)
                    return blocks

                monkeypatch.setattr(fixtures, "parse", old_parse)
            await ingest(
                "src",
                "c",
                "guide.md",
                "| [dict](d.md) | B |\n| --- | --- |\n| id | " + "z" * 800 + " |",
                table_row_mode=mode,
            )
            for _ in range(2):
                result = await edit_chunk(kb, store)
                (edge,) = await store.links_out("s1", "src", result)
                blocks = await store.blocks("s1", "src", result)
                assert edge["source_chunk_id"] == blocks[0]["chunk_id"] and "[dict](d.md)" in blocks[0]["text"]

    asyncio.run(scenario())


def test_section_pagination_budgets_metadata_as_well_as_body(tmp_path):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            source = (
                "# " + "长" * 220 + "\n\n| A | B |\n| --- | --- |\n" + "".join(f"| id{i} | foo |\n" for i in range(100))
            )
            await ingest("src", "c", "guide.md", source, table_row_mode="per_row")
            result = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            blocks = await store.blocks("s1", "src", result)
            offset = 0
            received = []
            while offset is not None:
                page = await kb.kb_read_section(
                    SimpleNamespace(
                        scope_id="s1",
                        path_params={"document_id": "src", "revision": "1"},
                        query={"section_key": [blocks[0]["section_key"]], "offset": [str(offset)], "limit": ["100"]},
                    )
                )
                assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()) <= 65536
                assert page["items"]
                received.extend(item["chunk_id"] for item in page["items"])
                offset = page["next_offset"]
                assert offset is None or offset == len(received)
            assert received == [b["chunk_id"] for b in blocks]

    asyncio.run(scenario())


def test_empty_constraint_error_cannot_publish_an_unindexed_manifest(tmp_path):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (_, store, ingest):
            async with store.engine.begin() as c:
                await c.exec_driver_sql(
                    "CREATE TRIGGER reject_new BEFORE INSERT ON pc_knowledge_base_doc_index BEGIN SELECT RAISE(ABORT,'reject index'); END"
                )
            with pytest.raises(IntegrityError, match="reject index"):
                await ingest("src", "c", "empty.md", "")
            async with store.engine.begin() as c:
                await c.exec_driver_sql("DROP TRIGGER reject_new")
            await ingest("src", "c", "empty.md", "")
            await ingest("src", "c", "empty.md", "")
            async with store.engine.connect() as c:
                assert await c.scalar(text("SELECT count(*) FROM pc_knowledge_base_doc_index")) == 1

    asyncio.run(scenario())


def test_cached_vectors_require_the_same_profile_even_at_equal_dimension(tmp_path):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "body")
            old = (await kb.ctx.reads("s1").get("src")).content
            blocks = await store.blocks("s1", "src", old["result_id"])
            kb.embedding.profile = "stub-v2"
            kb.embedding.embed = AsyncMock(return_value=[[0.0, 1.0]])
            current = await kb.prepare("s1", "src", old, blocks, prior_result_id=old["result_id"])
            kb.embedding.embed.assert_awaited_once()
            vectors = await store.cached_vectors("s1", "src", current["result_id"], embedding_profile="stub-v2")
            assert list(vectors.values()) == [[0, 1]]

    asyncio.run(scenario())


def test_healthy_scopes_skip_repeated_audit_and_batch_empty_lookups(tmp_path):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "ordinary")
            await ingest("zero", "c", "empty_one.md", "")
            await ingest("two", "c", "empty_two.md", "")
            scans = []
            empty = []

            @event.listens_for(store.engine.sync_engine, "before_cursor_execute")
            def observe(conn, cursor, statement, params, context, many):
                if "UNION ALL" in statement and "NOT (EXISTS" in statement:
                    scans.append(statement)
                if "json_array_length" in statement:
                    empty.append((statement, params))

            for _ in range(3):
                signals = await kb._probe_identifier_signals(["s1"], "empty_one empty_two missing_obj", "fts", {})
                assert [s["status"] for s in signals] == ["resolved_object", "resolved_object", "not_found"]
            assert len(scans) == 1 and len(empty) == 3
            async with store.engine.connect() as c:
                sql, params = empty[0]
                plan = await c.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)
                assert any("kb_empty_docs" in row[-1] for row in plan)
                async with store.engine.begin() as other:
                    await other.exec_driver_sql("DELETE FROM pc_knowledge_base_doc_index WHERE document_id='src'")
            assert await kb._has_partial_index(["s1"])

    asyncio.run(scenario())


@pytest.mark.parametrize(("level", "title"), [("#", "Intro"), ("##", "Alpha")])
def test_insert_heading_preserves_subsequent_top_level_sections(tmp_path, level, title):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            await ingest(
                "src", "c", "guide.md", "Preface.\n\n" + "x" * 500 + "\n\n# Alpha\n\nBody A.\n\n# Beta\n\nBody B."
            )
            result = await edit_chunk(kb, store, new=lambda s: f"{level} Intro\n\n{s}")
            index = await store.doc_index_row("s1", "src", result)
            assert index["doc_title"] == title
            assert [e["section_key"] for e in index["outline_json"]] == ["Intro#0", "Alpha#0", "Beta#0"]

    asyncio.run(scenario())


def test_insert_heading_adopts_all_slices_of_child_section(tmp_path):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "Preface.\n\n## Alpha\n\n" + "x" * 500 + "\n\nMore.")
            result = await edit_chunk(kb, store, new=lambda s: "# Intro\n\n" + s)
            index = await store.doc_index_row("s1", "src", result)
            assert [e["section_key"] for e in index["outline_json"]] == ["Intro#0", "Intro > Alpha#0"]
            assert index["outline_json"][1]["chunk_count"] > 1

    asyncio.run(scenario())


def test_insert_subheading_preserves_following_sibling(tmp_path):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "# Guide\n\n" + "x" * 350 + "\n\nNext.\n\n## Child\n\nSee.")
            result = await edit_chunk(kb, store, index=1, new=lambda s: "### Note\n\n" + s)
            index = await store.doc_index_row("s1", "src", result)
            assert [e["section_key"] for e in index["outline_json"]] == ["Guide#0", "Guide > Note#0", "Guide > Child#0"]

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize(
    ("prefix", "opening", "owner"), [(None, "[", 0), (470, "[", 1), (353, "[", 0), (370, "[![p](p.png)", 1)]
)
def test_replace_oversized_inline_link_drops_only_removed_evidence(tmp_path, mode, prefix, opening, owner):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            wide = opening + "a" * 440 + "](d.md)"
            label, body = (wide, "row") if prefix is None else ("Name", "x" * prefix + wide)
            source = f"| {label} |\n| --- |\n| {body} |"
            await ingest("src", "c", "guide.md", source, table_row_mode=mode)
            result = await edit_chunk(kb, store, index=owner, new=lambda s: "Note: " + s)
            (edge,) = await store.links_out("s1", "src", result)
            blocks = await store.blocks("s1", "src", result)
            assert edge["source_chunk_id"] == blocks[owner]["chunk_id"]
            result = await edit_chunk(kb, store, index=owner, new=lambda s: "[other](other.md)")
            (edge,) = await store.links_out("s1", "src", result)
            assert edge["target_path"] == "other.md"

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize("size", [334, 340])
def test_edit_split_link_keeps_label_like_text_in_the_anchor(tmp_path, mode, size):
    async def scenario():
        async with fixtures.indexed_library(tmp_path) as (kb, store, ingest):
            anchor = "orders_daily " + "x" * size + " See: tail"
            source = f"| Name |\n| --- |\n| See: [{anchor}](d.md) |"
            await ingest("src", "c", "guide.md", source, table_row_mode=mode)
            await edit_chunk(kb, store, new=lambda s: s.replace("orders_daily", "new_orders"))
            result = await edit_chunk(kb, store, index=1, new=lambda s: s.replace("d.md", "new.md"))
            (edge,) = await store.links_out("s1", "src", result)
            assert edge["anchor_text"] == anchor.replace("orders_daily", "new_orders")
            assert edge["target_path"] == "new.md"

    asyncio.run(scenario())


def test_following_slices_stop_at_a_paragraph_with_a_deleted_first_chunk():
    from pc_knowledge_base.content import _following_slices, parse

    text = "a" * 300 + " [item " + "b" * 100 + "](d.md)\n\n" + "c" * 600
    blocks = parse(text.encode(), "guide.md", {"max_chars": 360, "overlap": 40})
    assert len(blocks) == 4
    del blocks[2]
    assert [b for _, b in _following_slices(blocks, 0)] == [blocks[1]]
