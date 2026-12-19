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


"""Edits to generated copies and split Markdown occurrences."""

import asyncio
import hashlib

import pytest

from tests.knowledge_base import test_retrieval_optimization as fixtures
from tests.knowledge_base.test_retrieval_optimization import indexed_library
from tests.knowledge_base.test_revision_evidence import edit_chunk


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize("extra_row", ["", "\n| next | OK |"])
@pytest.mark.parametrize("remove_owner", [False, True])
def test_edit_header_retires_copies_without_changing_history(tmp_path, mode, extra_row, remove_owner):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("old", "c", "d.md", "# Destination")
            await ingest("new", "c", "alt.md", "# Alternative")
            source = "| [dict_alias](d.md) | Notes |\n| --- | --- |\n| row | " + "x" * 910 + " |" + extra_row
            await ingest("src", "c", "guide.md", source, table_row_mode=mode)
            prior = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            previous = {prior}
            if remove_owner:
                prior = await edit_chunk(kb, store)
                previous.add(prior)
            result = await edit_chunk(kb, store, new=lambda s: s.replace("[dict_alias](d.md)", "[new_alias](alt.md)"))
            (edge,) = await store.links_out("s1", "src", result)
            assert (edge["anchor_text"], edge["target_path"]) == ("new_alias", "alt.md")
            (old,) = await store.links_out("s1", "src", prior)
            assert old["target_path"] == "d.md"
            incoming = await store.links_in("s1", "c", hashlib.sha256(b"d.md").hexdigest())
            assert {row["result_id"] for row in incoming} == previous
            _, signals = await kb.search_with_signals(
                ["s1"], "dict_alias new_alias", "fts", 10, include_identifier_signals=True
            )
            assert {s["identifier"]: s["status"] for s in signals} == {
                "dict_alias": "text_mention_only",
                "new_alias": "resolved_object",
            }
            result = await edit_chunk(kb, store)
            assert not await store.links_out("s1", "src", result)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_surviving_whole_row_header_edit_keeps_other_links_once(tmp_path, monkeypatch, mode, mixed, legacy):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            if legacy:
                parse = fixtures.parse

                def old_parse(*args):
                    blocks = parse(*args)
                    for block in blocks:
                        if "table_body_links" not in block:
                            block.pop("table_header_links", None)
                    return blocks

                monkeypatch.setattr(fixtures, "parse", old_parse)
            header = "| [one](a.md) [two](b.md) [two](b.md) | Notes |\n| --- | --- |\n"
            row = "| row | " + "x" * 250 + " |\n"
            source = header + row * 2 + ("| row | " + "z" * 910 + " |\n" if mixed else row)
            await ingest("src", "c", "guide.md", source, table_row_mode=mode)
            if not legacy:
                await edit_chunk(kb, store)
            result = await edit_chunk(kb, store, new=lambda s: s.replace("[one](a.md)", ""))
            edges = await store.links_out("s1", "src", result)
            assert [edge["target_path"] for edge in edges] == ["b.md", "b.md"]
            result = await edit_chunk(kb, store)
            edges = await store.links_out("s1", "src", result)
            assert [edge["target_path"] for edge in edges] == ["b.md", "b.md"]

    asyncio.run(scenario())


def test_whole_header_can_add_a_link_after_removing_all_links(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "| [alias](a.md) | Notes |\n| --- | --- |\n| row | abc |")
            result = await edit_chunk(kb, store, new=lambda s: s.replace("[alias](a.md)", "plain"))
            assert not await store.links_out("s1", "src", result)
            result = await edit_chunk(kb, store, new=lambda s: s.replace("plain", "[alias](b.md)"))
            (edge,) = await store.links_out("s1", "src", result)
            assert edge["target_path"] == "b.md"

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["paragraph", "packed", "per_row"])
@pytest.mark.parametrize("change", ["remove", "rewrite", "remove_middle"])
def test_cross_slice_link_depends_on_its_continuation(tmp_path, mode, change):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("old", "c", "d.md", "# Destination")
            link = "[ghost_label " + "x" * (80 if mode == "paragraph" else 400)
            if change == "remove_middle":
                link += "w" * 400
            link += "](d.md)"
            source = "a" * 300 + " " + link if mode == "paragraph" else "| Name |\n| --- |\n| " + link + " |"
            await ingest("src", "c", "guide.md", source, table_row_mode="per_row" if mode == "per_row" else "packed")
            prior = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            (old,) = await store.links_out("s1", "src", prior)
            assert old["target_path"] == "d.md"
            if change == "rewrite":
                result = await edit_chunk(kb, store, index=1, new=lambda s: s + " unrelated")
                (kept,) = await store.links_out("s1", "src", result)
                assert kept["target_path"] == "d.md"
                result = await edit_chunk(kb, store, index=1, new=lambda s: s.replace("d.md", "alt.md"))
            else:
                result = await edit_chunk(kb, store, index=1)
            edges = await store.links_out("s1", "src", result)
            assert [e["target_path"] for e in edges] == (["alt.md"] if change == "rewrite" else [])
            _, signals = await kb.search_with_signals(["s1"], "ghost_label", "fts", 10, include_identifier_signals=True)
            assert signals[0]["status"] != "resolved_object"

    asyncio.run(scenario())


@pytest.mark.parametrize(("remove_copy", "expected"), [(True, 2), (False, 1)])
@pytest.mark.parametrize("legacy", [False, True])
def test_overlap_copy_and_identical_split_link_have_different_owners(
    tmp_path, remove_copy, expected, legacy, monkeypatch
):
    if legacy:
        parse = fixtures.parse

        def old_parse(*args):
            blocks = parse(*args)
            for block in blocks:
                block.pop("source_link_fragment", None)
            return blocks

        monkeypatch.setattr(fixtures, "parse", old_parse)

    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = ("x" * 326 + " [a](d.md) ").ljust(596, "y") + ' [a](d.md "' + "t" * 120 + '") end'
            await ingest("src", "c", "guide.md", source)
            result = await edit_chunk(
                kb, store, index=1, new=lambda s: s.replace("[a](d.md)", "", 1) if remove_copy else s[: s.rfind("[a]")]
            )
            assert len(await store.links_out("s1", "src", result)) == expected

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["paragraph", "packed", "per_row"])
def test_reparse_split_link_after_editing_multiple_fragments(tmp_path, mode):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            link = "[orders_daily " + "x" * 850 + "](d.md)"
            source = "a" * 300 + " " + link if mode == "paragraph" else "| Name |\n| --- |\n| " + link + " |"
            await ingest("src", "c", "guide.md", source, table_row_mode="per_row" if mode == "per_row" else "packed")
            result = await edit_chunk(kb, store, new=lambda s: s.replace("orders_daily", "new_orders"))
            (link_row,) = await store.links_out("s1", "src", result)
            assert link_row["anchor_text"].startswith("new_orders")
            result = await edit_chunk(kb, store, index=1, new=lambda s: s[:140] + "other" + s[145:])
            (link_row,) = await store.links_out("s1", "src", result)
            assert "other" in link_row["anchor_text"]
            blocks = await store.blocks("s1", "src", result)
            if mode != "paragraph":
                await edit_chunk(kb, store, index=0, new=lambda s: "Note: " + s)
            result = await edit_chunk(kb, store, index=len(blocks) - 1, new=lambda s: s.replace("d.md", "alt.md"))
            (link_row,) = await store.links_out("s1", "src", result)
            assert link_row["target_path"] == "alt.md"

    asyncio.run(scenario())


@pytest.mark.parametrize("separator", ["\n\n", "\n~~~\n", "`"])
def test_invalid_continuation_revokes_link_even_when_target_text_remains(tmp_path, separator):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = "a" * 300 + " [ghost_label " + "x" * 80 + "](d.md)"
            await ingest("src", "c", "guide.md", source)
            result = await edit_chunk(kb, store, index=1, new=lambda s: s[:40] + separator + s[40:] + separator)
            assert not await store.links_out("s1", "src", result)

    asyncio.run(scenario())


def test_edit_before_copied_link_keeps_one_occurrence(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "a" * 320 + " [ok](d.md) " + "b" * 100)
            for change in (lambda s: "X" + s[1:], lambda s: s + " more"):
                result = await edit_chunk(kb, store, index=1, new=change)
                (edge,) = await store.links_out("s1", "src", result)
                assert (edge["anchor_text"], edge["target_path"]) == ("ok", "d.md")

    asyncio.run(scenario())


def test_edit_target_across_legacy_overlap(tmp_path, monkeypatch):
    source = "x" * 351 + " [see](old.md)"
    parse = fixtures.parse

    def old_parse(*args):
        # Existing documents can have a hard cut after "[see](ol" inside the target.
        first, second = parse(*args)
        first["locator"]["block_char_end"] = 360
        second["locator"]["block_char_start"] = 320
        first.update(text=source[:360], length=360)
        second.update(text=source[320:], length=len(source) - 320)
        return [first, second]

    monkeypatch.setattr(fixtures, "parse", old_parse)

    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", source)
            for change in (lambda s: s.replace("old.md", "new.md"), lambda s: s + " more"):
                result = await edit_chunk(kb, store, index=1, new=change)
                (edge,) = await store.links_out("s1", "src", result)
                assert (edge["anchor_text"], edge["target_path"]) == ("see", "new.md")

    asyncio.run(scenario())


@pytest.mark.parametrize("closer", ["\n```", ""])
def test_fenced_definition_does_not_resolve_a_reference_after_edits(tmp_path, closer):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = "```\n" + "x" * 400 + " example\n\n[r]: ghost.md" + closer
            await ingest("src", "c", "guide.md", source)
            result = await edit_chunk(kb, store, new=lambda s: "[r]\n\n" + s)
            assert not await store.links_out("s1", "src", result)
            result = await edit_chunk(kb, store, index=1, new=lambda s: s.replace("example", "edited"))
            assert not await store.links_out("s1", "src", result)

    asyncio.run(scenario())


def test_shared_definition_and_shortened_overlap_keep_the_link(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = "[ok][r] " + "a" * 280 + " [long_name " + "x" * 100 + "][r].\n\n[r]: d.md"
            await ingest("src", "c", "guide.md", source)
            for change in (lambda s: s.replace("].", "]!"), lambda s: s[10:], lambda s: s + " note"):
                result = await edit_chunk(kb, store, index=1, new=change)
                edges = await store.links_out("s1", "src", result)
                assert sorted(e["anchor_text"] for e in edges) == ["long_name " + "x" * 100, "ok"]

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["paragraph", "packed", "per_row"])
@pytest.mark.parametrize("target", ["r.md", "v2.md"])
def test_edit_split_anchor_with_trailing_definition(tmp_path, mode, target):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            label = "x" * (100 if mode == "paragraph" else 400)
            link = f"[orders_daily {label}](d.md)"
            body = (
                "[ok][r] " + "a" * 280 + " " + link
                if mode == "paragraph"
                else "| Name |\n| --- |\n| [ok][r] " + link + " |"
            )
            source = body + "\n\n[r]: r.md"
            await ingest("src", "c", "guide.md", source, table_row_mode="per_row" if mode == "per_row" else "packed")
            result = await edit_chunk(
                kb, store, new=lambda s: s.replace("orders_daily", "new_orders").replace("r.md", target)
            )
            edges = await store.links_out("s1", "src", result)
            assert sorted((e["target_path"], e["anchor_text"]) for e in edges) == [
                ("d.md", "new_orders " + label),
                (target, "ok"),
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["paragraph", "packed", "per_row"])
@pytest.mark.parametrize("field", ["anchor_text", "target_path"])
def test_edit_prefix_and_extend_split_link_in_owning_slice(tmp_path, mode, field):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            size = 100 if mode == "paragraph" else 400
            anchor = "orders_daily" + (" " + "x" * size if field == "anchor_text" else "")
            path = ("x" * size if field == "target_path" else "") + "d.md"
            link = f"[{anchor}]({path})"
            source = "a" * 300 + " " + link if mode == "paragraph" else "| Name |\n| --- |\n| " + link + " |"
            await ingest("src", "c", "guide.md", source, table_row_mode="per_row" if mode == "per_row" else "packed")
            result = await edit_chunk(
                kb, store, new=lambda s: "Note: " + s.replace("Name:", "Other:").replace("orders_daily", "new_orders")
            )
            (before,) = await store.links_out("s1", "src", result)
            assert before["anchor_text"] == anchor.replace("orders_daily", "new_orders")
            assert before["target_path"] == path
            result = await edit_chunk(kb, store, new=lambda s: s + "v2")
            (after,) = await store.links_out("s1", "src", result)
            assert "v2" in after[field]
            assert after[field].replace("v2", "") == before[field]

    asyncio.run(scenario())


def test_edit_shared_definition_updates_split_and_complete_links_together(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = "[ok][r] " + "a" * 280 + " [orders_daily " + "x" * 100 + "][r]\n\n[r]: r.md"
            await ingest("src", "c", "guide.md", source)
            for target, name in (("v1.md", "orders_daily"), ("v2.md", "new_orders")):
                result = await edit_chunk(
                    kb,
                    store,
                    new=lambda s, t=target, n=name: s.replace("orders_daily", n).split("\n\n")[0] + f"\n\n[r]: {t}",
                )
                edges = await store.links_out("s1", "src", result)
                assert {edge["target_path"] for edge in edges} == {target}
                assert sorted(edge["anchor_text"] for edge in edges) == sorted(["ok", name + " " + "x" * 100])

    asyncio.run(scenario())


def test_edit_split_link_with_definition_only_in_closing_slice(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = "a" * 300 + " [orders_daily " + "x" * 100 + "][r]\n\n[r]: r.md"
            await ingest("src", "c", "guide.md", source)
            await edit_chunk(kb, store, new=lambda s: s.replace("orders_daily", "new_orders"))
            result = await edit_chunk(kb, store, index=1, new=lambda s: s.replace("r.md", "alt.md"))
            (edge,) = await store.links_out("s1", "src", result)
            assert (edge["anchor_text"], edge["target_path"]) == ("new_orders " + "x" * 100, "alt.md")

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
@pytest.mark.parametrize("edit", ["owner", "copy", "promoted"])
def test_split_table_reference_edits_preserve_link_ownership(tmp_path, mode, edit):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = "| [hdr][r] | Notes |\n| --- | --- |\n| [ok][r] | " + "x" * 500 + " [tail][r] |\n\n[r]: a.md"
            await ingest("src", "c", "guide.md", source, table_row_mode=mode)
            if edit == "promoted":
                await edit_chunk(kb, store)
            result = await edit_chunk(kb, store, index=int(edit == "copy"), new=lambda s: s.replace("a.md", "b.md"))
            blocks = await store.blocks("s1", "src", result)
            edges = await store.links_out("s1", "src", result)
            header_target = "a.md" if edit == "copy" else "b.md"
            tail_target = "a.md" if edit == "owner" else "b.md"
            expected = [
                ("hdr", header_target, blocks[0]["chunk_id"]),
                ("tail", tail_target, blocks[-1]["chunk_id"]),
            ]
            if edit != "promoted":
                expected.append(("ok", header_target, blocks[0]["chunk_id"]))
            assert sorted((e["anchor_text"], e["target_path"], e["source_chunk_id"]) for e in edges) == sorted(expected)
            assert [link["anchor"] for link in blocks[-1]["table_body_links"]] == ["tail"]
            if edit == "owner":
                assert blocks[0]["table_header_links"] == [{"anchor": "hdr", "href": "b.md"}]
                assert not blocks[1]["table_header_copies"]

    asyncio.run(scenario())


@pytest.mark.parametrize("fence", ["```", "~~~"])
@pytest.mark.parametrize("existing_code_link", [False, True])
def test_edit_fenced_code_continuation_does_not_index_code_links(tmp_path, fence, existing_code_link):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            filler = "\n".join(f"line_{i:02d}_" + "x" * 35 for i in range(12))
            body_line = "[fake](ghost.md)" if existing_code_link else "example_line"
            source = f"# Real\n\n{fence}\n{filler}\n{body_line}\n{fence}\n\nafter_body [ok](ok.md)\n"
            await ingest("src", "c", "guide.md", source)
            result = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            blocks = await store.blocks("s1", "src", result)
            target_idx = next(i for i, b in enumerate(blocks) if body_line in b["text"])
            assert target_idx > 0
            assert [e["target_path"] for e in await store.links_out("s1", "src", result)] == ["ok.md"]

            result = await edit_chunk(
                kb,
                store,
                index=target_idx,
                new=lambda s: s.replace(body_line, "[fake](other.md)"),
            )
            assert [e["target_path"] for e in await store.links_out("s1", "src", result)] == ["ok.md"]

            # Preceding slice is manually edited; fence context must still hold on subsequent edits.
            await edit_chunk(kb, store, index=target_idx - 1, new=lambda s: s.replace("line_00_", "edited_00_"))
            result = await edit_chunk(
                kb,
                store,
                index=target_idx,
                new=lambda s: s.replace("other.md", "third.md"),
            )
            assert [e["target_path"] for e in await store.links_out("s1", "src", result)] == ["ok.md"]

    asyncio.run(scenario())


@pytest.mark.parametrize("existing_code_link", [False, True])
def test_edit_fenced_code_closing_slice_preserves_link_after_fence(tmp_path, existing_code_link):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            filler = "\n".join(f"line_{i:02d}_" + "x" * 35 for i in range(12))
            body_line = "[seed](seed.md)" if existing_code_link else "example_line"
            source = f"# Real\n\n```\n{filler}\n{body_line}\n```\n\nafter_body [ok](ok.md)\n"
            await ingest("src", "c", "guide.md", source)
            result = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            blocks = await store.blocks("s1", "src", result)
            target_idx = next(i for i, b in enumerate(blocks) if body_line in b["text"])
            result = await edit_chunk(
                kb,
                store,
                index=target_idx,
                new=lambda s: s.replace(body_line, "[fake](ghost.md)").replace("```", "```\n\nSee [real](real.md)", 1),
            )
            assert sorted(e["target_path"] for e in await store.links_out("s1", "src", result)) == ["ok.md", "real.md"]

            # Widening the opening fence invalidates the 3-backtick closer; re-editing must not raise IndexError.
            await edit_chunk(kb, store, index=target_idx - 1, new=lambda s: s.replace("```", "````", 1))
            result = await edit_chunk(
                kb,
                store,
                index=target_idx,
                new=lambda s: s.replace("real.md", "still-fenced.md"),
            )
            assert [e["target_path"] for e in await store.links_out("s1", "src", result)] == ["ok.md"]

    asyncio.run(scenario())


@pytest.mark.parametrize("fence", ["~~~", "```"])
@pytest.mark.parametrize(("overlap", "prefix_size"), [(0, 400), (40, 400), (40, 354)])
def test_paragraph_fence_invalidates_and_restores_later_links(tmp_path, fence, overlap, prefix_size):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "a" * prefix_size + " [see](d.md)", overlap=overlap)
            prior = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            (original,) = await store.links_out("s1", "src", prior)
            _, second = await store.blocks("s1", "src", prior)
            assert original["source_chunk_id"] == second["chunk_id"]
            opener = fence + "\n"
            result = await edit_chunk(kb, store, new=lambda s: opener + s)
            assert not await store.links_out("s1", "src", result)
            result = await edit_chunk(kb, store, new=lambda s: s.removeprefix(opener))
            (restored,) = await store.links_out("s1", "src", result)
            assert restored["target_path"] == "d.md"
            assert restored["source_chunk_id"] == original["source_chunk_id"]

    asyncio.run(scenario())


def test_restored_link_continuation_tracks_alias_and_target(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = "a" * 300 + " [orders_daily " + "x" * 80 + "](d.md)"
            await ingest("src", "c", "guide.md", source)
            prior = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            first, second = await store.blocks("s1", "src", prior)
            (original,) = await store.links_out("s1", "src", prior)
            assert original["anchor_identifier"] == "orders_daily"
            result = await edit_chunk(kb, store, index=1, new=lambda s: s.removesuffix("](d.md)"))
            assert not await store.links_out("s1", "src", result)
            result = await edit_chunk(kb, store, index=1, new=lambda _: second["text"])
            (restored,) = await store.links_out("s1", "src", result)
            assert (restored["anchor_text"], restored["target_path"]) == ("orders_daily " + "x" * 80, "d.md")
            await edit_chunk(kb, store, new=lambda s: s.replace("orders_daily", "orders_weekly"))
            result = await edit_chunk(kb, store, index=1, new=lambda s: s.replace("d.md", "alt.md"))
            (updated,) = await store.links_out("s1", "src", result)
            assert updated["source_chunk_id"] == first["chunk_id"]
            assert (updated["anchor_identifier"], updated["target_path"]) == ("orders_weekly", "alt.md")

    asyncio.run(scenario())


def test_missing_middle_slice_breaks_link_even_after_later_edits(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            source = "a" * 300 + " [orders_daily " + "x" * 500 + "](d.md)"
            await ingest("src", "c", "guide.md", source)
            prior = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            assert len(await store.links_out("s1", "src", prior)) == 1
            result = await edit_chunk(kb, store, index=1)
            assert not await store.links_out("s1", "src", result)
            result = await edit_chunk(kb, store, index=1, new=lambda s: s.replace("d.md", "alt.md"))
            assert not await store.links_out("s1", "src", result)

    asyncio.run(scenario())


def test_removing_copy_with_preceding_space_keeps_original_link(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "x" * 325 + " [end](d.md) " + "z" * 100)
            result = await edit_chunk(kb, store, index=1, new=lambda s: s.replace(" [end](d.md)", ""))
            first, _ = await store.blocks("s1", "src", result)
            (edge,) = await store.links_out("s1", "src", result)
            assert (edge["source_chunk_id"], edge["target_path"]) == (first["chunk_id"], "d.md")

    asyncio.run(scenario())


def test_reference_definition_is_local_to_link_owner(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "[first][r] " + "a" * 450 + " [second][r]\n\n[r]: d.md")
            result = await edit_chunk(kb, store, index=1, new=lambda s: s.replace("d.md", "new.md"))
            edges = await store.links_out("s1", "src", result)
            assert sorted((e["anchor_text"], e["target_path"]) for e in edges) == [
                ("first", "d.md"),
                ("second", "new.md"),
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["packed", "per_row"])
def test_restoring_split_table_link_restores_alias(tmp_path, mode):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("dst", "c", "d.md", "# Destination")
            source = "| Name |\n| --- |\n| [orders_daily " + "x" * 400 + "](d.md) |"
            await ingest("src", "c", "guide.md", source, table_row_mode=mode)
            prior = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            first, second = await store.blocks("s1", "src", prior)
            (original,) = await store.links_out("s1", "src", prior)
            result = await edit_chunk(kb, store, index=1, new=lambda s: s.replace("](d.md)", ""))
            assert not await store.links_out("s1", "src", result)
            result = await edit_chunk(kb, store, index=1, new=lambda _: second["text"])
            (restored,) = await store.links_out("s1", "src", result)
            assert restored["source_chunk_id"] == first["chunk_id"]
            assert restored["anchor_text"] == original["anchor_text"]
            assert (restored["anchor_identifier"], restored["target_path"]) == ("orders_daily", "d.md")
            _, signals = await kb.search_with_signals(
                ["s1"], "orders_daily", "fts", 10, include_identifier_signals=True
            )
            assert signals[0]["status"] == "resolved_object"

    asyncio.run(scenario())


def test_shortening_copied_target_then_restoring_recovers_original_owner(tmp_path):
    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest("src", "c", "guide.md", "x" * 325 + " [end](old.md) " + "z" * 100)
            prior = (await kb.ctx.reads("s1").get("src")).content["result_id"]
            first, second = await store.blocks("s1", "src", prior)
            result = await edit_chunk(kb, store, index=1, new=lambda s: s.replace("old.md", "ld.md"))
            (edge,) = await store.links_out("s1", "src", result)
            assert (edge["source_chunk_id"], edge["target_path"]) == (second["chunk_id"], "ld.md")
            result = await edit_chunk(kb, store, index=1, new=lambda _: second["text"])
            (restored,) = await store.links_out("s1", "src", result)
            assert (restored["source_chunk_id"], restored["target_path"]) == (first["chunk_id"], "old.md")

    asyncio.run(scenario())
