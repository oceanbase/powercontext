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

"""Revision and retrieval regressions for split and elided Markdown headings."""

import asyncio

import pytest

from tests.knowledge_base.test_retrieval_optimization import indexed_library
from tests.knowledge_base.test_revision_evidence import edit_chunk


@pytest.mark.parametrize("heading", ["# {}", "{}\n==="])
def test_replacing_first_slice_of_long_heading_updates_the_whole_section(tmp_path, heading):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            title = "legacy_table " + "长" * 400
            source = heading.format(title) + "\n\nbody\n\n## Status\n\n[see](d.md)"
            await ingest("src", "c", "guide.md", source)
            result = await edit_chunk(kb, store, new=lambda _: "# replacement_table")
            index = await store.doc_index_row("s1", "src", result)
            assert index["doc_title"] == "replacement_table"
            root, child = index["outline_json"]
            assert root["section_key"] == "replacement_table#0" and root["chunk_count"] > 1
            assert child["section_key"] == "replacement_table > Status#0"
            (edge,) = await store.links_out("s1", "src", result)
            assert edge["source_section_key"] == child["section_key"]
            hits, signals = await kb.search_with_signals(
                ["s1"], "replacement_table legacy_table", "fts", 10, include_identifier_signals=True
            )
            assert hits and all(h["heading_path"][0] == "replacement_table" for h in hits)
            assert {s["identifier"]: s["status"] for s in signals} == {
                "replacement_table": "resolved_object",
                "legacy_table": "not_found",
            }

    asyncio.run(scenario())


def test_inserted_identical_heading_starts_a_new_section(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = "# Status\n\nBefore.\n\n| Code |\n| --- |\n| 42 |\n\nAfter. [see](d.md)"
            await ingest("src", "c", "guide.md", source)
            result = await edit_chunk(kb, store, index=-1, new=lambda text: "# Status\n\n" + text)
            blocks = await store.blocks("s1", "src", result)
            assert [b["section_key"] for b in blocks] == ["Status#0", "Status#0", "Status#1"]
            (edge,) = await store.links_out("s1", "src", result)
            assert edge["source_section_key"] == "Status#1"

    asyncio.run(scenario())


def test_demoted_title_removes_old_parent_from_peer_and_link(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "# original_table\n\nbody\n\n## Status\n\n[see](d.md)")
            result = await edit_chunk(kb, store, new=lambda _: "## rename_table\n\nbody")
            index = await store.doc_index_row("s1", "src", result)
            assert [s["section_key"] for s in index["outline_json"]] == ["rename_table#0", "Status#0"]
            (edge,) = await store.links_out("s1", "src", result)
            assert edge["source_section_key"] == "Status#0"
            _, signals = await kb.search_with_signals(
                ["s1"], "original_table", "fts", 10, include_identifier_signals=True
            )
            assert signals[0]["status"] == "not_found"

    asyncio.run(scenario())


@pytest.mark.parametrize("remove", [True, False])
def test_removing_heading_or_replacing_split_setext_with_prose_drops_old_title(tmp_path, remove):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            heading = "# original_table" if remove else "original_table " + "长" * 400 + "\n==="
            await ingest("src", "c", "guide.md", heading + "\n\nbody\n\n## Status\n\n[see](d.md)")
            result = await edit_chunk(kb, store, new=None if remove else lambda _: "plain text")
            index = await store.doc_index_row("s1", "src", result)
            assert index["doc_title"] == "Status"
            assert index["outline_json"][-1]["section_key"] == "Status#0"
            (edge,) = await store.links_out("s1", "src", result)
            assert edge["source_section_key"] == "Status#0"
            _, signals = await kb.search_with_signals(
                ["s1"], "original_table", "fts", 10, include_identifier_signals=True
            )
            assert signals[0]["status"] == "not_found"

    asyncio.run(scenario())


def test_removing_multiple_headings_reparents_descendants_and_preserves_omitted_table_title():
    from pc_knowledge_base.content import parse, reconcile_heading_removals

    source = "# Guide\n\n## Gone\n\n### Child\n\n# Deleted\n\n## Table\n\n| A |\n| --- |\n| 1 |\n| 2 |\n\n# Next"
    blocks = parse(source.encode(), "guide.md", {"max_chars": 360, "overlap": 40, "table_row_mode": "per_row"})
    removed = {blocks[i]["chunk_id"] for i in (1, 3, 4)}
    reconcile_heading_removals(blocks, removed)
    assert [block["heading_path"] for block in blocks if block["chunk_id"] not in removed] == [
        ["Guide"],
        ["Guide", "Child"],
        ["Guide", "Table"],
        ["Next"],
    ]


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize("width", [317, 480])
def test_table_heading_keeps_its_level_for_title_and_inserted_parent(tmp_path, mode, width):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = "Preface.\n\n## temp_table\n\n| A |\n| --- |\n| " + "x" * width + " |\n\n# actual_table\n\ninfo"
            await ingest("src", "c", "guide.md", source, table_row_mode=mode)
            head = await kb.ctx.reads("s1").get("src")
            index = await store.doc_index_row("s1", "src", head.content["result_id"])
            assert index["doc_title"] == "actual_table"
            _, signals = await kb.search_with_signals(
                ["s1"], "actual_table", "fts", 10, include_identifier_signals=True
            )
            assert signals[0]["status"] == "resolved_object"
            result = await edit_chunk(kb, store, new=lambda text: "# Intro\n\n" + text)
            index = await store.doc_index_row("s1", "src", result)
            assert [s["section_key"] for s in index["outline_json"]] == [
                "Intro#0",
                "Intro > temp_table#0",
                "actual_table#0",
            ]
            result = await edit_chunk(kb, store, new=lambda _: "## Intro\n\nPreface.")
            index = await store.doc_index_row("s1", "src", result)
            assert index["doc_title"] == "actual_table"
            assert [s["section_key"] for s in index["outline_json"]] == ["Intro#0", "temp_table#0", "actual_table#0"]

    asyncio.run(scenario())


def test_title_display_limit_does_not_create_a_partial_identifier(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            title = "长" * 502 + " db.orders_archive"
            await ingest("src", "c", "guide.md", f"# {title}\n\nHistory.")
            head = await kb.ctx.reads("s1").get("src")
            index = await store.doc_index_row("s1", "src", head.content["result_id"])
            assert index["doc_title"] == title[:512]
            _, signals = await kb.search_with_signals(
                ["s1"], "db.orders db.orders_archive", "fts", 10, include_identifier_signals=True
            )
            statuses = {s["identifier"]: s["status"] for s in signals}
            assert statuses["db.orders_archive"] == "resolved_object"
            assert statuses["db.orders"] == "not_found"

    asyncio.run(scenario())


def test_long_link_aliases_do_not_resolve_their_shared_prefix(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            prefix = "db." + "a" * 253
            exact = "db." + "b" * 253
            await ingest("left", "c", "left.md", "# Left")
            await ingest("right", "c", "right.md", "# Right")
            links = f"[{prefix}left](left.md)\n\n[{prefix}right](right.md)\n\n[{exact}](right.md)"
            await ingest("src", "c", "guide.md", links)
            head = await kb.ctx.reads("s1").get("src")
            edges = await store.links_out("s1", "src", head.content["result_id"])
            assert sorted(e["anchor_text"] for e in edges) == [prefix + "left", prefix + "right", exact]
            _, signals = await kb.search_with_signals(
                ["s1"], f"{prefix} {exact}", "fts", 10, include_identifier_signals=True
            )
            statuses = {s["identifier"]: s["status"] for s in signals}
            assert statuses[exact] == "resolved_object"
            assert statuses[prefix] == "not_found"

    asyncio.run(scenario())


def test_saving_unchanged_split_setext_heading_preserves_title_and_link(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            title = "original_table " + "长" * 400
            await ingest("src", "c", "guide.md", title + "\n===\n\nbody\n\n## Status\n\n[see](d.md)")
            head = await kb.ctx.reads("s1").get("src")
            before = await store.doc_index_row("s1", "src", head.content["result_id"])
            result = await edit_chunk(kb, store, new=lambda text: text)
            index = await store.doc_index_row("s1", "src", result)
            assert index["doc_title"] == title
            assert index["outline_json"] == before["outline_json"]
            (edge,) = await store.links_out("s1", "src", result)
            assert edge["source_section_key"] == before["outline_json"][-1]["section_key"]

    asyncio.run(scenario())


@pytest.mark.parametrize("prefix", ["", "# Before\n\n"])
def test_new_heading_includes_following_prose_after_heading_was_erased(tmp_path, prefix):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", prefix + "Preface.\n\n# Alpha\n\n[see](d.md)\n\n# Next\n\nOther.")
            await edit_chunk(kb, store, index=1, new=lambda _: "[see](d.md)")
            result = await edit_chunk(kb, store, new=lambda _: "# Intro\n\nPreface.")
            index = await store.doc_index_row("s1", "src", result)
            assert [(s["section_key"], s["chunk_count"]) for s in index["outline_json"]] == [
                ("Intro#0", 2),
                ("Next#0", 1),
            ]
            (edge,) = await store.links_out("s1", "src", result)
            assert edge["source_section_key"] == "Intro#0"

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["title", "alias"])
def test_reprocessing_does_not_reuse_truncated_identifier_projection(tmp_path, monkeypatch, field):
    from pc_knowledge_base import service
    from pc_knowledge_base.models import identity

    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            title = "长" * 502 + " db.orders_archive" if field == "title" else "Guide"
            anchor = "db." + "a" * 260 if field == "alias" else "see"
            source = f"# {title}\n\n[{anchor}](d.md)"
            build = service.build_doc_index
            extract = service.extract_markdown_links

            def legacy_index(path, blocks):
                return {**build(path, blocks), "identifiers_json": ["db.orders"] if field == "title" else []}

            def legacy_links(blocks, path):
                for link in extract(blocks, path):
                    yield {**link, "anchor_identifier": anchor[:256] if field == "alias" else ""}

            with monkeypatch.context() as old:
                old.setattr(service, "identity", lambda version, *args: identity("result-v1", *args))
                old.setattr(service, "build_doc_index", legacy_index)
                old.setattr(service, "extract_markdown_links", legacy_links)
                await ingest("src", "c", "guide.md", source)
            first = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            await ingest("src", "c", "guide.md", source)
            second = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            assert first != second
            index = await store.doc_index_row("s1", "src", second)
            assert "db.orders" not in index["identifiers_json"]
            assert ("db.orders_archive" in index["identifiers_json"]) == (field == "title")
            (edge,) = await store.links_out("s1", "src", second)
            assert not edge["anchor_identifier"]

    asyncio.run(scenario())


def test_synthetic_heading_prefix_is_not_an_exact_mention(tmp_path):
    from pc_knowledge_base.content import identifier_token

    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "# Title: db.orders_archive_data_release_overview\n\nHistory.")
            assert await store.fts_rows_for_token(["s1"], identifier_token("db.orders_archive_data_release_overview"))
            assert not await store.fts_rows_for_token(["s1"], identifier_token("db.orders"))
            _, signals = await kb.search_with_signals(["s1"], "db.orders", "fts", 10, include_identifier_signals=True)
            assert signals[0]["status"] == "not_found"

    asyncio.run(scenario())


@pytest.mark.parametrize("prefix", ["", "# Before\n\n"])
def test_replacing_setext_tail_after_removing_its_first_slice_inserts_heading(tmp_path, prefix):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            title = "original_table " + "长" * 400
            await ingest("src", "c", "guide.md", prefix + title + "\n===\n\nbody\n\n### Status\n\n[see](d.md)")
            pos = 1 if prefix else 0
            await edit_chunk(kb, store, index=pos)
            heading = "## clean_sub" if prefix else "# clean_title"
            result = await edit_chunk(kb, store, index=pos, new=lambda _: heading + "\n\nbody")
            index = await store.doc_index_row("s1", "src", result)
            path = "Before > clean_sub" if prefix else "clean_title"
            expected = ["Before#0"] if prefix else []
            expected.extend([f"{path}#0", f"{path} > Status#0"])
            assert [s["section_key"] for s in index["outline_json"]] == expected
            assert index["doc_title"] == ("Before" if prefix else "clean_title")
            assert ("clean_title" in index["identifiers_json"]) == (not prefix)
            assert "original_table" not in index["identifiers_json"]
            (edge,) = await store.links_out("s1", "src", result)
            assert edge["source_section_key"] == expected[-1]

    asyncio.run(scenario())


@pytest.mark.parametrize("fence,overlap,rename", [("```", 40, False), ("~~~~", 0, False), ("```", 40, True)])
def test_editing_fenced_heading_continuation_keeps_prose_in_original_section(tmp_path, fence, overlap, rename):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            # Align the second slice with the hash, including the default 40-character overlap.
            prefix = f"# Real\n\n{fence}\n"
            prefix += "a" * (359 - overlap - len(prefix)) + "\n"
            code = "# fake\n" + "x" * 32 + "\n" + "b" * 100
            await ingest("src", "c", "guide.md", f"{prefix}{code}\n{fence}\n\nafter_body", overlap=overlap)
            title = "Real"
            if rename:
                # Earlier edits may move the opening fence beyond the original slice offset.
                title = "Revised"
                await edit_chunk(kb, store, new=lambda text: text.replace("Real", title + "\n\n" + "Intro. " * 50))
            result = await edit_chunk(kb, store, index=1, new=lambda text: text.replace("# fake", "# other"))
            blocks = await store.blocks("s1", "src", result)
            assert blocks[1]["text"].startswith("# other")
            index = await store.doc_index_row("s1", "src", result)
            assert [s["section_key"] for s in index["outline_json"]] == [f"{title}#0"]
            hits, _ = await kb.search_with_signals(["s1"], "after_body", "fts", 10)
            assert hits[0]["heading_path"] == [title]
            assert hits[0]["section_key"] == f"{title}#0"

    asyncio.run(scenario())


@pytest.mark.parametrize("heading", ["# {}", "{}\n==="])
def test_split_heading_continuation_refreshes_title_and_descendants(tmp_path, heading):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            title = "x" * 400 + " sales_daily"
            await ingest("src", "c", "guide.md", heading.format(title) + "\n\n## Child\n\n[see](d.md)")
            result = await edit_chunk(kb, store, index=1, new=lambda s: s.replace("sales_daily", "sales_weekly"))
            updated = "x" * 400 + " sales_weekly"
            index = await store.doc_index_row("s1", "src", result)
            assert index["doc_title"] == updated
            assert "sales_weekly" in index["identifiers_json"]
            assert "sales_daily" not in index["identifiers_json"]
            root, child = index["outline_json"]
            assert root["heading_path"] == [updated] and root["chunk_count"] == 2
            assert child["heading_path"] == [updated, "Child"]
            blocks = await store.blocks("s1", "src", result)
            assert [b["heading_path"] for b in blocks] == [[updated], [updated], [updated, "Child"]]
            (edge,) = await store.links_out("s1", "src", result)
            assert edge["source_section_key"] == child["section_key"]
            _, signals = await kb.search_with_signals(
                ["s1"], "sales_daily sales_weekly", "fts", 10, include_identifier_signals=True
            )
            assert {s["identifier"]: s["status"] for s in signals} == {
                "sales_daily": "not_found",
                "sales_weekly": "resolved_object",
            }

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["remove_tail", "rename", "trim_copy"])
def test_split_title_is_derived_from_surviving_slices(tmp_path, change):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            middle = "x" * 305 + "abcdefghij" * 4 + "y" * 55 if change == "trim_copy" else "x" * 400
            title = f"sales_launch {middle} sales_daily"
            await ingest("src", "c", "guide.md", f"# {title}\n\n## Child\n\n[see](d.md)")
            prior = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            first, second, _ = await store.blocks("s1", "src", prior)
            if change == "remove_tail":
                result = await edit_chunk(kb, store, index=1)
                expected = first["text"].removeprefix("# ")
                _, signals = await kb.search_with_signals(
                    ["s1"], "sales_daily", "fts", 10, include_identifier_signals=True
                )
                assert signals[0]["status"] == "not_found"
            else:
                if change == "rename":
                    result = await edit_chunk(kb, store, new=lambda s: s.replace("sales_launch", "sales_release"))
                    changed = await store.doc_index_row("s1", "src", result)
                    assert changed["doc_title"] == title.replace("sales_launch", "sales_release")
                    result = await edit_chunk(kb, store, new=lambda _: first["text"])
                else:
                    await edit_chunk(kb, store, index=1, new=lambda s: s[40:])
                    result = await edit_chunk(kb, store, index=1, new=lambda _: second["text"])
                expected = title
            index = await store.doc_index_row("s1", "src", result)
            assert index["doc_title"] == expected
            assert [s["heading_path"] for s in index["outline_json"]] == [[expected], [expected, "Child"]]
            assert ("sales_daily" in index["identifiers_json"]) == (change != "remove_tail")
            blocks = await store.blocks("s1", "src", result)
            assert blocks[-1]["heading_path"] == [expected, "Child"]
            if change != "remove_tail":
                directory = await store.chunk_page("s1", "src", result)
                assert all({"text", "import_text", "import_heading_level"}.isdisjoint(item) for item in directory)
                original = await store.doc_index_row("s1", "src", prior)
                for field in ("doc_title", "identifiers_json", "outline_json"):
                    assert index[field] == original[field]
                (edge,) = await store.links_out("s1", "src", result)
                assert edge["source_section_key"] == original["outline_json"][-1]["section_key"]

    asyncio.run(scenario())
