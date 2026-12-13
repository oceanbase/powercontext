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

"""Map extracted HTML trees into blocks and protect the shared packing contract."""

from __future__ import annotations

import sys
from html import escape
from pathlib import Path

import pytest
from lxml import etree
from markdown_it import MarkdownIt

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
import pc_knowledge_base.content as content
from pc_knowledge_base.content import ContentError, html_blocks, parse, parse_html, parser_profile, relative_path
from pc_knowledge_base.parser_contract import MarkupLocator, ParsedBlock, can_reuse_parse, parsed_result_id


def map_tree(xml):
    """Map an extracted tree without a source-level preformatted body set."""
    return html_blocks(xml)


def test_headings_build_paths_and_do_not_rewrite_earlier_blocks():
    xml = """<doc><main>
<head rend="h1">Top</head><p>one</p>
<head rend="h2">Second</head><p>two</p>
<head rend="h3">Third</head><p>three</p>
<head rend="2">Sibling</head><p>four</p>
</main></doc>"""
    blocks = map_tree(xml)
    assert [block.heading_path for block in blocks] == [
        ("Top",),
        ("Top",),
        ("Top", "Second"),
        ("Top", "Second"),
        ("Top", "Second", "Third"),
        ("Top", "Second", "Third"),
        ("Top", "Sibling"),
        ("Top", "Sibling"),
    ]
    assert blocks[1].heading_path == ("Top",)


def test_blank_heading_is_ignored_and_missing_headings_leave_an_empty_path():
    blocks = map_tree('<doc><main><head rend="h2">  </head><p>body</p></main></doc>')
    assert [(block.text, block.heading_path) for block in blocks] == [("body", ())]


def test_heading_line_breaks_keep_separate_words():
    blocks = map_tree('<doc><main><head rend="h1">Restart<lb/>Checklist</head><p>body</p></main></doc>')
    assert blocks[0].text == "Restart Checklist"
    assert blocks[1].heading_path == ("Restart Checklist",)


def test_unwrapped_root_text_and_uncovered_tails_keep_document_order_and_locations():
    xml = (
        '<doc><main>Root text.<head rend="h1">Heading</head>Heading tail.'
        "<div>Outer text.<p>Paragraph.</p>Inner tail.</div>Outer tail.</main></doc>"
    )
    blocks = map_tree(xml)
    assert [block.text for block in blocks] == [
        "Root text.",
        "Heading",
        "Heading tail.",
        "Outer text.",
        "Paragraph.",
        "Inner tail.",
        "Outer tail.",
    ]
    assert blocks[0].heading_path == ()
    assert all(block.heading_path == ("Heading",) for block in blocks[1:])
    root = etree.fromstring(xml.encode())
    for index in (0, 2, 3, 5, 6):
        block = blocks[index]
        assert root.xpath(block.locator.path) == [block.text]
        assert block.locator.block == "paragraph"


def test_uncovered_text_is_published_without_duplicating_recognized_subtrees():
    blocks = map_tree(
        "<doc><main><quote><p>Quoted text.</p>Inside quote.</quote>After quote."
        "<p>Body <hi>inline</hi> text.</p><!-- omitted -->After comment.</main></doc>"
    )
    assert [block.text for block in blocks] == [
        "Quoted text.\n\nInside quote.",
        "After quote.",
        "Body inline text.",
        "After comment.",
    ]
    assert [block.locator.block for block in blocks] == ["quote", "paragraph", "paragraph", "paragraph"]


def test_root_text_only_keeps_its_literal_markdown_meaning():
    blocks = map_tree("<doc><main>Write &amp;copy; or &lt;img&gt; literally. *Example*</main></doc>")
    assert len(blocks) == 1
    assert (
        MarkdownIt("commonmark").render(blocks[0].text)
        == "<p>Write &amp;copy; or &lt;img&gt; literally. *Example*</p>\n"
    )


def test_article_body_after_a_heading_is_preserved_in_the_published_chunk():
    body = (
        "Restart requires BACKUP_APPROVED before the service can be stopped. "
        "Verify the backup and drain the traffic before restarting."
    )
    source = f"<html><body><article><h1>Restart guide</h1>{body}</article></body></html>".encode()
    chunks = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    assert len(chunks) == 1
    assert MarkdownIt("commonmark").render(chunks[0]["text"]) == f"<p>Restart guide</p>\n<p>{body}</p>\n"
    assert chunks[0]["heading_path"] == ["Restart guide"]


@pytest.mark.parametrize(
    ("xml", "expected"),
    [
        (
            "<doc><main><table><row><cell>a</cell><cell>b</cell></row><row><cell>c</cell><cell>d</cell></row></table></main></doc>",
            {"block": "table", "rows": 2, "columns": 2},
        ),
        ("<doc><main><list><item>one</item><item>two</item></list></main></doc>", {"block": "list"}),
        ("<doc><main><quote><p>first</p><p>second</p></quote></main></doc>", {"block": "quote"}),
        (
            '<doc><main><code rend="python">print(1)\nprint(2)</code></main></doc>',
            {"block": "code", "language": "python"},
        ),
    ],
)
def test_structured_elements_produce_single_blocks(xml, expected):
    blocks = map_tree(xml)
    assert len(blocks) == 1
    for key, value in expected.items():
        assert getattr(blocks[0].locator, key) == value


def test_table_lists_quotes_and_line_breaks_render_text():
    table = map_tree(
        "<doc><main><table><row><cell>Name</cell><cell>Value</cell></row>"
        "<row><cell>Timeout</cell><cell>30s</cell></row></table></main></doc>"
    )
    assert table[0].text == "Name | Value\nTimeout | 30s"
    lists = map_tree("<doc><main><list><item>one</item><item>two</item></list></main></doc>")
    assert lists[0].text == "one\ntwo"
    quotes = map_tree("<doc><main><quote><p>first</p><p>second</p></quote></main></doc>")
    assert quotes[0].text == "first\n\nsecond"
    codes = map_tree('<doc><main><code rend="python">def run():\n    return 1</code></main></doc>')
    assert codes[0].text == "```python\ndef run():\n    return 1\n```"
    assert codes[0].locator.language == "python"
    broken = map_tree("<doc><main><p>a<lb/>b</p></main></doc>")
    assert broken[0].text == "a\nb"


def test_inline_elements_keep_their_separating_space():
    blocks = map_tree("<doc><main><p>Run <code>make test</code> <code>make lint</code> now.</p></main></doc>")
    assert blocks[0].text == "Run make test make lint now."


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("<p>Check backups</p><code>make test</code>", "Check backups\n\nmake test"),
        ("<p>Check backups</p>  <hi>make test</hi>", "Check backups\n\nmake test"),
        ("<p>Check backups</p><!-- annotation --><code>make test</code>", "Check backups\n\nmake test"),
        ("<p>Check backups</p><!-- annotation -->Then <code>make test</code>", "Check backups\n\nThen make test"),
        ("<p>Check backups</p><hi/><code>make test</code>", "Check backups\n\nmake test"),
        ("<p>Check backups</p><hi/><p>make test</p>", "Check backups\n\nmake test"),
        ("<p>Check backups</p><hi> </hi><p>make test</p>", "Check backups\n\nmake test"),
        ("<hi><p>Check backups</p></hi><code>make test</code>", "Check backups\n\nmake test"),
        ("<hi>Run:<p>Check backups</p></hi><code>make test</code>", "Run:\n\nCheck backups\n\nmake test"),
        ("<list><item>Check backups</item></list><code>make test</code>", "Check backups\nmake test"),
        ("<quote>Check backups</quote><code>make test</code>", "Check backups\nmake test"),
        (
            "<table><row><cell>Check</cell><cell>backups</cell></row></table><code>make test</code>",
            "Check | backups\nmake test",
        ),
        ("<p>Check backups</p><p>Then test</p><code>make test</code>", "Check backups\n\nThen test\n\nmake test"),
    ],
)
def test_nested_block_boundaries_survive_before_inline_siblings(body, expected):
    blocks = map_tree(f"<doc><main><list><item>{body}</item></list></main></doc>")
    assert len(blocks) == 1
    assert blocks[0].text == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "<ul><li>Run:<p>Check backups</p><code>make test</code></li></ul>",
            "Run:\n\nCheck backups\n\nmake test",
        ),
        (
            "<ul><li>Run:<ul><li>Check backups</li></ul><code>make test</code></li></ul>",
            "Run:\nCheck backups\nmake test",
        ),
        (
            "<table><tr><th>Action</th><th>When</th></tr>"
            "<tr><td><p>Check backups</p><code>make test</code></td><td>Before restart</td></tr></table>",
            "Action | When\nCheck backups make test | Before restart",
        ),
    ],
)
def test_nested_block_boundaries_reach_complete_published_chunks(body, expected):
    source = f"<html><body><article>{body}</article></body></html>".encode()
    chunks = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    assert len(chunks) == 1
    assert chunks[0]["text"] == expected


def test_nested_lists_keep_item_boundaries():
    blocks = map_tree("<doc><main><list><item>one<list><item>nested</item></list></item></list></main></doc>")
    assert blocks[0].text == "one\nnested"


def test_embedded_tables_are_separated_from_surrounding_text():
    blocks = map_tree(
        "<doc><main><list><item>before<table><row><cell>a</cell><cell>b</cell></row></table>after"
        "</item></list></main></doc>"
    )
    assert blocks[0].text == "before\na | b\nafter"


def test_empty_table_cells_keep_their_position_and_empty_rows_are_skipped():
    blocks = map_tree(
        "<doc><main><table><row><cell>a</cell><cell/></row><row/><row><cell>b</cell><cell>c</cell></row>"
        "</table></main></doc>"
    )
    assert blocks[0].text == "a | \nb | c"
    assert (blocks[0].locator.rows, blocks[0].locator.columns) == (2, 2)


def test_table_empty_cells_keep_column_association():
    leading = map_tree("<doc><main><table><row><cell>A</cell><cell/><cell>X</cell></row></table></main></doc>")
    trailing = map_tree("<doc><main><table><row><cell>A</cell><cell>X</cell><cell/></row></table></main></doc>")
    assert leading[0].text == "A |  | X"
    assert trailing[0].text == "A | X | "
    assert leading[0].text != trailing[0].text


def test_table_columns_count_empty_cells():
    blocks = map_tree("<doc><main><table><row><cell>a</cell><cell/><cell>c</cell></row></table></main></doc>")
    assert blocks[0].text == "a |  | c"
    assert blocks[0].locator.columns == 3


@pytest.mark.parametrize(
    ("table", "expected", "columns"),
    [
        (
            "<tr><th>Command</th><th>Meaning</th></tr><tr><td><pre>make test</pre></td><td>Run tests</td></tr>",
            "Command | Meaning\n```\nmake test\n```\n| Run tests",
            2,
        ),
        (
            "<tr><th>Before</th><th>Command</th><th>After</th></tr>"
            "<tr><td>First</td><td><pre>def run():\n    return 1</pre></td><td></td></tr>",
            "Before | Command | After\nFirst |\n```\ndef run():\n    return 1\n```\n|",
            3,
        ),
    ],
)
def test_preformatted_table_cells_keep_column_boundaries_in_published_chunks(table, expected, columns):
    source = f"<html><body><article><table>{table}</table></article></body></html>".encode()
    chunks = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    assert len(chunks) == 1
    assert chunks[0]["text"] == expected
    assert chunks[0]["source_locator"]["block"] == "table"
    assert chunks[0]["source_locator"]["columns"] == columns
    assert chunks[0]["source_locator"]["rows"] == 2


def test_list_items_separate_preformatted_code_from_inline_code():
    blocks = parse_html(
        b"<html><body><article><ul><li>Use <code>make build</code> locally.</li>"
        b"<li>Run this:<pre><code>make test\nmake lint</code></pre></li></ul></article></body></html>"
    )
    assert blocks[0].text == "Use make build locally.\nRun this:\n```\nmake test\nmake lint\n```"


def test_code_blocks_are_fenced_so_literal_markup_survives_rendering():
    blocks = map_tree('<doc><main><code rend="html">&lt;div&gt;hello&lt;/div&gt;</code></main></doc>')
    assert blocks[0].text == "```html\n<div>hello</div>\n```"


def test_code_fence_outgrows_backtick_runs_in_the_content():
    blocks = map_tree("<doc><main><code>```\nx\n```</code></main></doc>")
    assert blocks[0].text == "````\n```\nx\n```\n````"


def test_preformatted_code_keeps_indentation_inside_a_quote():
    blocks = parse_html(
        b"<html><body><article><blockquote><p>Example</p>"
        b"<pre><code>def f():\n    return 1</code></pre></blockquote></article></body></html>"
    )
    assert blocks[0].text == "Example\n```\ndef f():\n    return 1\n```"


def test_preformatted_code_keeps_indentation_through_enclosing_containers():
    blocks = parse_html(
        b"<html><body><article><ul><li>Run this:<pre><code>def f():\n    return 1</code></pre>"
        b"</li></ul></article></body></html>"
    )
    assert blocks[0].text == "Run this:\n```\ndef f():\n    return 1\n```"


def test_nested_code_is_fenced_so_markdown_rendering_keeps_its_markup():
    source = (
        b"<html><body><article><h1>Guide</h1><ul><li>Run this:<pre><code>&lt;div&gt;hello&lt;/div&gt;\n"
        b"&lt;span&gt;world&lt;/span&gt;</code></pre></li></ul></article></body></html>"
    )
    chunks = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    assert "```\n<div>hello</div>\n<span>world</span>\n```" in chunks[0]["text"]


def test_single_line_nested_code_is_fenced_so_literal_markup_survives_rendering():
    source = (
        b"<html><body><article><ul><li>Run:<pre><code>&lt;div&gt;hello&lt;/div&gt;</code></pre>"
        b"</li></ul></article></body></html>"
    )
    chunks = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    assert chunks[0]["text"] == "Run:\n```\n<div>hello</div>\n```"


def test_inline_code_sharing_a_preformatted_text_is_fenced_once():
    source = (
        b"<html><body><article><ul>"
        b"<li>Run <code>make test</code>.</li>"
        b"<li><pre><code>make test</code></pre></li>"
        b"</ul></article></body></html>"
    )
    chunks = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    assert chunks[0]["text"].count("```") == 2


def test_imported_html_keeps_headings_code_and_table_columns():
    source = (
        b"<html><body><article><h1>Restart<br>Checklist</h1><p>Intro.</p>"
        b"<pre><code>&lt;div&gt;hello&lt;/div&gt;</code></pre>"
        b"<table><tr><th>Mode</th><th>Enabled</th><th>Disabled</th></tr>"
        b"<tr><td>A</td><td></td><td>X</td></tr><tr><td>A</td><td>X</td><td></td></tr></table>"
        b"</article></body></html>"
    )
    chunk = parse(source, "example.html", {"max_chars": 12000, "overlap": 0})[0]
    assert chunk["heading_path"] == ["Restart Checklist"]
    assert "```\n<div>hello</div>\n```" in chunk["text"]
    assert "A |  | X" in chunk["text"]
    assert "A | X | " in chunk["text"]
    assert chunk["source_locator"]["path"].startswith("/doc/main/")


def test_html_list_code_keeps_indentation_after_extraction():
    source = (
        b"<html><body><article><h1>Guide</h1><ul><li>Run this:<pre><code>def f():\n    return 1</code></pre>"
        b"</li></ul></article></body></html>"
    )
    chunks = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    assert "def f():\n    return 1" in chunks[0]["text"]


def test_preformatted_body_outside_the_extracted_content_does_not_fence_inline_code():
    blocks = parse_html(
        b"<html><body><article><ul><li>Run <code>make test</code> locally.</li></ul></article>"
        b"<footer><pre>make test</pre></footer></body></html>"
    )
    assert blocks[0].text == "Run make test locally."


def test_inline_code_before_an_equal_preformatted_block_stays_inline():
    blocks = parse_html(
        b"<html><body><article><h1>G</h1><p>Run <code>make test</code> now.</p>"
        b"<pre><code>make test</code></pre></article></body></html>"
    )
    assert blocks[1].text == "Run make test now."
    assert blocks[2].text == "```\nmake test\n```"


def test_preformatted_code_does_not_leave_a_blank_line_before_the_next_item():
    blocks = parse_html(
        b"<html><body><article><ul><li><pre><code>make test\nmake lint\n</code></pre></li>"
        b"<li>Then verify.</li></ul></article></body></html>"
    )
    assert blocks[0].text == "```\nmake test\nmake lint\n```\nThen verify."


def test_utf8_without_charset_keeps_heading_and_code_text():
    blocks = parse_html(
        '<html><body><article><h1>安装说明</h1><pre>print("你好")</pre></article></body></html>'.encode()
    )
    assert blocks[0].text == "安装说明"
    assert blocks[1].text == '```\nprint("你好")\n```'


def test_literal_text_resembling_a_masking_token_is_not_replaced():
    blocks = parse_html(
        b"<html><body><article><p>The literal protocol token pckbpre0pckbend must be sent unchanged.</p>"
        b"<pre>actual command</pre></article></body></html>"
    )
    assert blocks[0].text == "The literal protocol token pckbpre0pckbend must be sent unchanged."
    assert blocks[1].text == "```\nactual command\n```"


def test_masking_prefix_avoids_every_literal_candidate():
    blocks = parse_html(
        b"<html><body><article><p>pckbpre0pckbend pckbpre_0pckbend stay.</p><pre>code</pre></article></body></html>"
    )
    assert MarkdownIt("commonmark").render(blocks[0].text) == "<p>pckbpre0pckbend pckbpre_0pckbend stay.</p>\n"


def test_preformatted_markers_do_not_multiply_an_uploaded_underscore_run():
    source = (
        "<html><body><article><p>pckbpre" + "_" * 10000 + "</p>" + "<pre>x</pre>" * 100 + "</article></body></html>"
    ).encode()
    transformed, _, _ = content.mask_preformatted(source)
    assert len(transformed.encode()) < 2 * len(source)


def test_preformatted_markers_avoid_literal_fixed_length_candidates():
    source = (
        b"<html><body><article><p>pckbpre00000000_ pckbpre00000001_</p><pre>actual code</pre></article></body></html>"
    )
    blocks = parse_html(source)
    assert MarkdownIt("commonmark").render(blocks[0].text) == "<p>pckbpre00000000_ pckbpre00000001_</p>\n"
    assert blocks[1].text == "```\nactual code\n```"


def test_code_dominated_article_keeps_content_selection_and_heading():
    code = "\n".join(f"# install step {i}\nmake build TARGET=target_{i}" for i in range(30))
    navigation = "".join(f'<a href="/n/{i}">Menu {i}</a>' for i in range(10))
    source = (
        f"<html><body><nav>{navigation}</nav><article><h1>Deployment guide</h1><pre>{code}</pre></article></body></html>"
    ).encode()
    blocks = parse_html(source)
    assert [block.locator.block for block in blocks] == ["heading", "code"]
    assert blocks[-1].heading_path == ("Deployment guide",)
    assert blocks[-1].text == f"```\n{code}\n```"
    assert not any("Menu" in block.text for block in blocks)


@pytest.mark.parametrize(
    ("body", "rendered"),
    [
        ("Write &amp;copy; or &lt;img src=x&gt; literally.", "Write &amp;copy; or &lt;img src=x&gt; literally."),
        ("*stars* _underscores_ [label](url) `ticks`", "*stars* _underscores_ [label](url) `ticks`"),
        ("# comment", "# comment"),
        ("1. item", "1. item"),
    ],
)
def test_html_prose_keeps_its_literal_meaning_in_markdown(body, rendered):
    source = f"<html><body><article><p>{body}</p></article></body></html>".encode()
    chunk = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})[0]
    assert MarkdownIt("commonmark").render(chunk["text"]) == f"<p>{rendered}</p>\n"


def test_literal_prose_beside_code_is_escaped_without_escaping_the_code():
    source = b"<html><body><article><blockquote><p>*literal*</p><pre>&amp;copy; &lt;img&gt;</pre></blockquote></article></body></html>"
    chunk = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})[0]
    assert (
        MarkdownIt("commonmark").render(chunk["text"])
        == "<p>*literal*</p>\n<pre><code>&amp;copy; &lt;img&gt;\n</code></pre>\n"
    )


def test_literal_marker_pairs_created_by_inline_markup_are_not_restored():
    literal = "pckbpre00000000_0pckbstart literal pckbpre00000000_0pckbend"
    source = (
        b"<html><body><article><p>pckb<span>pre00000000_0pckbstart literal pckb</span>pre00000000_0pckbend</p>"
        b"<pre>actual code</pre></article></body></html>"
    )
    blocks = parse_html(source)
    assert MarkdownIt("commonmark").render(blocks[0].text) == f"<p>{literal}</p>\n"
    assert blocks[1].text == "```\nactual code\n```"


def test_transformed_html_is_bounded_before_extraction(monkeypatch):
    monkeypatch.setattr(content, "MAX_HTML_BYTES", 1024)
    source = b"<html><body><article><p>" + b"&" * 700 + b"</p><pre>code</pre></article></body></html>"
    with pytest.raises(ContentError, match="representation exceeds"):
        parse_html(source)


def test_unknown_heading_rend_is_a_top_level_heading():
    blocks = map_tree('<doc><main><head rend="bold">Top</head><head rend="h2">Child</head><p>body</p></main></doc>')
    assert blocks[-1].heading_path == ("Top", "Child")


def test_parser_profile_snapshot_only_tracks_output_settings():
    snapshot = content.extract_config_snapshot()
    assert set(snapshot) == {"max_tree_size", "min_extracted_size", "min_output_comm_size", "min_output_size"}
    for unrelated in ("download_timeout", "max_redirects", "min_duplcheck_size", "max_repetitions"):
        assert unrelated not in snapshot


def _markup(block):
    assert isinstance(block.locator, MarkupLocator)
    return block.locator


def _table(index, rows, columns):
    return ParsedBlock(
        text=f"table{rows}",
        heading_path=("H",),
        locator=MarkupLocator(path=f"/doc/main/table[{index}]", block="table", rows=rows, columns=columns),
    )


def test_markup_packing_keeps_the_first_node_and_clears_table_shape():
    packed = content.pack_markup((_table(1, 2, 2), _table(2, 3, 4)), 12000)
    assert len(packed) == 1
    locator = _markup(packed[0])
    assert locator.path == "/doc/main/table[1]"
    assert locator.block == "table"
    assert locator.rows is None and locator.columns is None


def test_markup_packing_clears_mixed_block_kinds():
    note = ParsedBlock(
        text="note", heading_path=("H",), locator=MarkupLocator(path="/doc/main/p[1]", block="paragraph")
    )
    packed = content.pack_markup((_table(1, 2, 2), note), 12000)
    assert len(packed) == 1
    locator = _markup(packed[0])
    assert locator.block is None
    assert locator.rows is None


def test_markup_packing_stops_at_a_heading_boundary():
    other = ParsedBlock(
        text="next", heading_path=("Other",), locator=MarkupLocator(path="/doc/main/p[2]", block="paragraph")
    )
    packed = content.pack_markup((_table(1, 2, 2), other), 12000)
    assert len(packed) == 2


def test_markup_packing_respects_the_chunk_limit():
    packed = content.pack_markup((_table(1, 2, 2), _table(2, 3, 4)), 5)
    assert len(packed) == 2


def test_html_parsing_merges_adjacent_blocks_without_reference_definitions():
    source = (
        b"<html><body><article><h1>Deployment Guide</h1>"
        b"<p>This guide explains how to deploy the service in a production environment with verification.</p>"
        b"<p>Run the installer, then verify the health endpoint before moving traffic to the new target.</p>"
        b"</article></body></html>"
    )
    chunks = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    assert len(chunks) == 1
    assert chunks[0]["heading_path"] == ["Deployment Guide"]
    assert chunks[0]["source_locator"]["path"] == "/doc/main/head"


def test_short_html_still_produces_a_block():
    source = b"<html><body><p>Hello world, this is a short page.</p></body></html>"
    chunks = parse(source, "short.html", {"max_chars": 360, "overlap": 0})
    assert [chunk["text"] for chunk in chunks] == ["Hello world, this is a short page."]


def test_repeated_paragraphs_are_kept():
    source = (
        b"<html><body><article><p>"
        + b"same paragraph. " * 12
        + b"</p><p>"
        + b"different paragraph. " * 12
        + b"</p><p>"
        + b"same paragraph. " * 12
        + b"</p></article></body></html>"
    )
    chunks = parse(source, "repeat.html", {"max_chars": 12000, "overlap": 0})
    assert sum(chunk["text"].count("same paragraph.") for chunk in chunks) == 24


def test_repeated_parsing_is_deterministic():
    source = (
        "<html><body><article><h1>Guide</h1><p>"
        + "This sentence explains the deployment carefully. " * 20
        + "</p></article></body></html>"
    ).encode()
    first = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    assert parse(source, "guide.html", {"max_chars": 12000, "overlap": 0}) == first
    assert parse(source, "guide.html", {"max_chars": 12000, "overlap": 0}) == first
    assert parse(source, "guide.htm", {"max_chars": 12000, "overlap": 0}) == first


def test_extraction_failures_become_content_errors(monkeypatch):
    monkeypatch.setattr(content, "extract", lambda *args, **kwargs: None)
    with pytest.raises(ContentError, match="no extractable main content"):
        content.parse_html(b"<html></html>")
    monkeypatch.setattr(content, "extract", lambda *args, **kwargs: "<doc><main/></doc>")
    with pytest.raises(ContentError, match="no extractable main content"):
        content.parse_html(b"<html></html>")
    monkeypatch.setattr(content, "extract", lambda *args, **kwargs: "<doc><main><p>broken</main></doc>")
    with pytest.raises(ContentError, match="mapping failed"):
        content.parse_html(b"<html></html>")


def test_html_paths_and_profiles_are_registered():
    assert relative_path("docs/guide.html") == "docs/guide.html"
    assert relative_path("docs/guide.htm") == "docs/guide.htm"
    with pytest.raises(ContentError, match="HTML"):
        relative_path("docs/guide.txt")
    assert parser_profile("guide.html") == parser_profile("guide.htm")
    assert parser_profile("guide.html") != parser_profile("guide.md")


def test_html_profile_mismatch_is_rejected():
    source = b"<html><body><article><p>Hello.</p></article></body></html>"
    adapter = content.parser_for("guide.html")
    stale = adapter.profile().model_copy(update={"version": "0"})
    with pytest.raises(ContentError, match="different parser profile"):
        adapter.parse_document(source, profile=stale)


def test_html_parse_reuse_requires_the_same_profile():
    profile = parser_profile("guide.html")
    result_id = parsed_result_id("0" * 64, "html", profile)
    assert can_reuse_parse(result_id, "0" * 64, "html", profile)
    assert not can_reuse_parse(result_id, "0" * 64, "html", profile.model_copy(update={"config_digest": "1" * 64}))


def test_markdown_line_locators_are_unchanged():
    chunks = parse(b"# Start\n\nalpha\n\nbeta\n", "steps.md", {"max_chars": 360, "overlap": 0})
    assert all("line_start" in chunk["locator"] for chunk in chunks)
    assert all("source_locator" not in chunk["locator"] for chunk in chunks)


def test_html_chunk_offsets_locate_slices_in_the_rendered_block_before_splitting():
    paragraph = "Check the health endpoint after the restart completes. " * 12
    source = f"<html><body><article><p>{paragraph}</p></article></body></html>".encode()
    document = content.parse_document(source, "guide.html")
    assert len(document.blocks) == 1
    chunks = content.chunk_document(document, {"max_chars": 100, "overlap": 20}, structured=False)
    assert len(chunks) > 1
    assert chunks[1]["locator"]["block_char_start"] > 0
    for chunk in chunks:
        start = chunk["locator"]["block_char_start"]
        end = chunk["locator"]["block_char_end"]
        assert document.blocks[0].text[start:end] == chunk["text"]


def test_markdown_line_range_locates_the_chunk_in_the_stored_document():
    document = (
        "# Restart\n\nStop the node first, then wait for the drain to finish.\n\n"
        "Start the node afterwards and check the health endpoint.\n"
    )
    lines = document.splitlines()
    chunks = parse(document.encode(), "restart.md", {"max_chars": 100, "overlap": 0})
    assert len(chunks) > 1
    for chunk in chunks:
        start = chunk["locator"]["line_start"]
        end = chunk["locator"]["line_end"]
        cited = "\n".join(lines[start - 1 : end])
        assert chunk["text"].split("\n\n[", 1)[0] in cited


def test_br_inside_preformatted_code_becomes_a_line_break():
    blocks = parse_html(b"<html><body><article><pre><code># install<br>make build</code></pre></article></body></html>")
    assert blocks[0].text == "```\n# install\nmake build\n```"


@pytest.mark.parametrize("annotation", ["<!-- hidden -->", "<?hidden instruction?>"])
def test_preformatted_annotations_are_omitted_without_losing_following_text(annotation):
    element = etree.fromstring(f"<pre><code># install\n{annotation}echo hi</code></pre>".encode())
    assert content._preformatted_body(element) == "# install\necho hi"
    source = (
        f"<html><body><article><pre><code># install\n{annotation}echo hi</code></pre></article></body></html>"
    ).encode()
    chunks = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    assert [chunk["text"] for chunk in chunks] == ["```\n# install\necho hi\n```"]


@pytest.mark.parametrize(
    "invisible",
    [
        "<span hidden>hidden label</span>",
        "<div hidden><span>hidden label</span></div>",
        "<style>pre { color: red; }</style>",
        '<script type="application/json">{"hidden": true}</script>',
        "<template><div>hidden label</div></template>",
        "<br hidden>",
    ],
)
def test_preformatted_invisible_subtrees_preserve_only_visible_code(invisible):
    source = f"<html><body><article><pre>make {invisible}build</pre></article></body></html>".encode()
    chunks = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    assert [chunk["text"] for chunk in chunks] == ["```\nmake build\n```"]


@pytest.mark.parametrize(
    "preformatted",
    [
        "<pre><span hidden>hidden label</span></pre>",
        "<pre hidden>hidden label</pre>",
        "<pre><template>hidden label</template></pre>",
    ],
)
def test_invisible_preformatted_bodies_leave_no_code_chunk(preformatted):
    source = (f"<html><body><article><p>Visible text.</p>{preformatted}<p>After.</p></article></body></html>").encode()
    chunks = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    assert [chunk["text"] for chunk in chunks] == ["Visible text.\n\nAfter."]


@pytest.mark.parametrize(
    "container", ["<div hidden>{}</div>", "<section hidden><div>{}</div></section>", "<template>{}</template>"]
)
def test_preformatted_code_inside_invisible_ancestors_is_not_published(container):
    hidden = container.format("<pre>HIDDEN_ANCESTOR_2832</pre>")
    source = (
        f"<html><body><article><p>Visible introduction.</p>{hidden}<p>Visible tail.</p>"
        "<pre>make test</pre></article></body></html>"
    ).encode()
    text = "\n\n".join(chunk["text"] for chunk in parse(source, "guide.html", {"max_chars": 12000, "overlap": 0}))
    assert "HIDDEN_ANCESTOR_2832" not in text
    assert "Visible introduction." in text and "Visible tail." in text
    assert "```\nmake test\n```" in text


def test_mixed_quote_keeps_the_quote_kind_around_preformatted_code():
    blocks = parse_html(
        b"<html><body><article><blockquote><p>Note this.</p><pre>make test</pre>"
        b"<p>Then commit.</p></blockquote></article></body></html>"
    )
    assert blocks[0].locator.block == "quote"
    assert blocks[0].text == "Note this.\n```\nmake test\n```\nThen commit."


def test_fully_preformatted_quote_is_labelled_as_code():
    blocks = parse_html(b"<html><body><article><blockquote><pre>make test</pre></blockquote></article></body></html>")
    assert blocks[0].locator.block == "code"


def test_block_children_inside_preformatted_code_start_new_lines():
    blocks = parse_html(
        b"<html><body><article><pre><div>line one</div><div>line two</div></pre></article></body></html>"
    )
    assert blocks[0].text == "```\nline one\nline two\n```"


@pytest.mark.parametrize(
    "body",
    [
        "<div># install</div>make build",
        "<div><span># install</span></div><span>make build</span>",
        "<div># install</div>\nmake build",
        "<div># install</div>\n\nmake build",
    ],
)
def test_closing_preformatted_block_separates_following_code(body):
    source = f"<html><body><article><pre>{body}</pre></article></body></html>".encode()
    chunks = parse(source, "guide.html", {"max_chars": 12000, "overlap": 0})
    separator = "\n\n" if "\n\n" in body else "\n"
    assert [chunk["text"] for chunk in chunks] == [f"```\n# install{separator}make build\n```"]


def test_consecutive_breaks_inside_preformatted_code_keep_a_blank_line():
    blocks = parse_html(b"<html><body><article><pre>install<br><br>verify</pre></article></body></html>")
    assert blocks[0].text == "```\ninstall\n\nverify\n```"


def test_preformatted_wrapper_around_structured_children_leaves_no_empty_code_chunk():
    blocks = parse_html(b"<html><body><article><pre><ul><li>alpha</li><li>beta</li></ul></pre></article></body></html>")
    assert [block.locator.block for block in blocks] == ["list"]
    assert blocks[0].text == "alpha\nbeta"


def test_whitespace_only_preformatted_body_leaves_no_code_chunk():
    blocks = parse_html(b"<html><body><article><p>Deploy the service.</p><pre>   </pre></article></body></html>")
    assert [block.locator.block for block in blocks] == ["paragraph"]


@pytest.mark.parametrize("overlap", [0, 20])
@pytest.mark.parametrize(
    "code", ["\n".join(f"# step {i}\nmake build TARGET={i}" for i in range(30)), "`" * 150 + "# literal <img> " * 30]
)
def test_each_fragment_of_a_long_code_block_is_independently_fenced(code, overlap):
    source = f"<html><body><article><pre>{escape(code)}</pre></article></body></html>".encode()
    document = content.parse_document(source, "guide.html")
    chunks = content.chunk_document(document, {"max_chars": 80, "overlap": overlap}, structured=False)
    assert len(chunks) > 1
    recovered = ""
    covered = chunks[0]["locator"]["block_char_start"]
    for chunk in chunks:
        assert len(chunk["text"]) <= 80
        tokens = MarkdownIt("commonmark").parse(chunk["text"])
        assert [token.type for token in tokens] == ["fence"]
        payload = tokens[0].content.removesuffix("\n")
        start, end = (chunk["locator"][key] for key in ("block_char_start", "block_char_end"))
        assert payload == document.blocks[0].text[start:end]
        assert start <= covered < end
        recovered += payload[covered - start :]
        covered = end
    assert recovered == code


def test_long_mixed_quote_preserves_prose_and_fenced_code_in_separate_chunks():
    code = "\n".join(f"# comment {i}\nmake test {i}" for i in range(20))
    source = (
        f"<html><body><article><blockquote><p>Before.</p><pre>{code}</pre><p>After.</p></blockquote></article></body></html>"
    ).encode()
    chunks = parse(source, "guide.html", {"max_chars": 80, "overlap": 0})
    assert chunks[0]["text"].strip() == "Before."
    assert chunks[-1]["text"].strip() == "After."
    assert all(chunk["source_locator"]["block"] == "quote" for chunk in chunks)
    for chunk in chunks[1:-1]:
        assert [token.type for token in MarkdownIt("commonmark").parse(chunk["text"])] == ["fence"]


@pytest.mark.parametrize("overlap", [0, 17, 79])
def test_splitting_literal_html_prose_cannot_create_markdown_syntax(overlap):
    prose = r"\*literal* _label_ [link](url) <img> &copy; `ticks` 12. item + item - item = end " * 3
    source = f"<html><body><article><p>{escape(prose)}</p></article></body></html>".encode()
    document = content.parse_document(source, "guide.html")
    chunks = content.chunk_document(document, {"max_chars": 80, "overlap": overlap}, structured=False)
    assert len(chunks) > 1
    recovered = ""
    covered = 0
    for chunk in chunks:
        assert len(chunk["text"]) <= 80
        tokens = MarkdownIt("commonmark").parse(chunk["text"])
        assert [token.type for token in tokens] == ["paragraph_open", "inline", "paragraph_close"]
        children = tokens[1].children
        assert children is not None
        assert {token.type for token in children} == {"text"}
        start, end = (chunk["locator"][key] for key in ("block_char_start", "block_char_end"))
        assert chunk["text"] == document.blocks[0].text[start:end]
        assert start < end and start <= covered <= end
        recovered += chunk["text"][covered - start :]
        covered = end
    assert recovered == document.blocks[0].text
