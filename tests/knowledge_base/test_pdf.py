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

"""Exercise PDF bytes through the shared adapter, reader and chunker."""

import asyncio
import io
import sys
from contextlib import closing
from pathlib import Path

import pytest

pytest.importorskip("pypdfium2")

import pypdfium2 as pdfium
from pdf_fixtures import PdfBuilder, encrypted_pdf, image_page, pdf_bytes, scanned_pdf, text

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base import content
from pc_knowledge_base.parser_contract import (
    ContentError,
    PageCheckpoint,
    PageLocator,
    ParsedDocument,
    read_parsed_document,
    serialize_parsed_document,
)
from pc_knowledge_base.pdf import ADAPTER


def parse_pdf(source) -> ParsedDocument:
    result = ADAPTER.parse_document(source)
    assert isinstance(result, ParsedDocument)
    assert result.schema_version == 1
    return result


def page_geometry(block):
    assert isinstance(block.locator, PageLocator)
    assert block.locator.region is not None
    return block.locator.region


def test_native_pdf_restores_reading_order_paragraphs_and_source_pages():
    # Deliberately reverse content-stream order and interleave columns.
    source = pdf_bytes([
        text("Right second.", 230, 350)
        + text("Left second.", 30, 350)
        + text("Right first.", 230, 370)
        + text("Left first.", 30, 370)
        + text("A document heading across both columns", 30, 450),
        "",
        text("Repeated phrase.", 30, 450) + text("Repeated phrase.", 30, 350),
    ])
    document = parse_pdf(source)
    values = [block.text for block in document.blocks]
    assert "\n".join(values) == (
        "A document heading across both columns\nLeft first.\nLeft second.\nRight first.\nRight second.\n"
        "Repeated phrase.\nRepeated phrase."
    )
    assert [page.method for page in document.pages] == ["native", "blank", "native"]
    assert document.pages[1].block_range.start == document.pages[1].block_range.end
    assert document.coverage.covered == document.coverage.total == 3
    assert read_parsed_document(serialize_parsed_document(document)) == document
    chunks = content.chunk_document(document, {"max_chars": 80, "overlap": 10})
    assert {chunk["source_locator"]["page"] for chunk in chunks} == {0, 2}
    assert all(0 <= v <= 1 for b in document.blocks for p in page_geometry(b).canonical_polygon for v in p)


@pytest.mark.parametrize(
    ("rotation", "display_start"),
    [(0, (0.075, 0.1)), (90, (0.9, 0.075)), (180, (0.925, 0.9)), (270, (0.1, 0.925))],
)
def test_page_rotation_preserves_native_paragraph_order_and_display_locator(rotation, display_start):
    commands = text("Second line", 30, 430) + text("First line", 30, 450)
    document = parse_pdf(pdf_bytes([commands], rotation=rotation))

    assert [block.text for block in document.blocks] == ["First line\nSecond line"]
    assert document.pages[0].method == "native" and document.coverage.covered == 1
    region = page_geometry(document.blocks[0])
    assert region.transform((30, 450)) == pytest.approx(display_start)
    assert min(y for _, y in region.native_polygon) <= 430 < 450 <= max(y for _, y in region.native_polygon)
    assert read_parsed_document(serialize_parsed_document(document)) == document


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("right_x", [92, 105])
def test_aligned_native_lines_preserve_a_narrow_column_gutter(right_x, rotation):
    commands = (
        text("Left item 1", 30, 370)
        + text("Right item 1", right_x, 370)
        + text("Left item 2", 30, 350)
        + text("Right item 2", right_x, 350)
    )
    document = parse_pdf(pdf_bytes([commands], rotation=rotation))
    assert [block.text for block in document.blocks] == ["Left item 1\nLeft item 2", "Right item 1\nRight item 2"]
    assert document.coverage.covered == 1


@pytest.mark.parametrize("offset", [556, 834, 835, 1000, 1500])
@pytest.mark.parametrize(("left", "right"), [("Left item ", "Right item "), ("Left item ", "R"), ("L", "R")])
def test_native_columns_keep_tj_offsets_after_trailing_spaces(offset, left, right):
    commands = (
        f"BT /F1 12 Tf 20 TL 30 370 Td [({left}1 ) -{offset} ({right}1)] TJ T* [({left}2 ) -{offset} ({right}2)] TJ ET"
    )
    document = parse_pdf(pdf_bytes([commands]))

    assert [block.text for block in document.blocks] == [f"{left}1\n{left}2", f"{right}1\n{right}2"]
    assert document.pages[0].method == "native" and document.coverage.covered == 1


@pytest.mark.parametrize(
    ("left", "indent", "offset"), [("L2", 0, 1001), ("L2", 0.1, 1000), ("LL2", 0, 444), ("LL2", 0, 445)]
)
def test_short_native_columns_tolerate_position_and_width_changes(left, indent, offset):
    # The extra Helvetica L advances by 556 units. -444 aligns the right column and -445 shifts it by 0.012 pt.
    commands = f"BT /F1 12 Tf 30 370 Td [(L1 ) -1000 (R1)] TJ {indent} -20 Td [({left} ) -{offset} (R2)] TJ ET"
    document = parse_pdf(pdf_bytes([commands]))

    assert [block.text for block in document.blocks] == [f"L1\n{left}", "R1\nR2"]


@pytest.mark.parametrize("padding", ["   ", "    ", "     "])
def test_aligned_spaces_within_native_lines_keep_labels_with_their_values(padding):
    commands = text(f"Status:{padding}Ready", 30, 370) + text(f"Status:{padding}Complete", 30, 350)
    document = parse_pdf(pdf_bytes([commands]))

    assert [block.text for block in document.blocks] == ["Status: Ready\nStatus: Complete"]


@pytest.mark.parametrize(
    ("second_label", "first_value", "second_value"),
    [
        ("Backup status", "Ready", "Complete"),
        ("Restore status", "Ready", "Complete"),
        ("Backup status", "In progress", "All done"),
        ("Restore status", "In progress", "All done"),
        ("System status", "In progress", "All done"),
    ],
)
def test_multi_word_labels_keep_their_aligned_values(second_label, first_value, second_value):
    commands = text(f"Backup status    {first_value}", 30, 370) + text(f"{second_label}    {second_value}", 30, 354)
    document = parse_pdf(pdf_bytes([commands]))
    restored = read_parsed_document(serialize_parsed_document(document))
    expected = f"Backup status {first_value}\n{second_label} {second_value}"

    assert [block.text for block in restored.blocks] == [expected]
    assert [chunk["text"] for chunk in content.chunk_document(restored, {"max_chars": 80, "overlap": 10})] == [expected]


@pytest.mark.parametrize(
    ("spacing", "first", "second"),
    [
        (7, "Stop writes now.", "Take backup first."),
        (7, "Stop writes.", "Take backup."),
        (18, "Stop writes now.", "Take backup first."),
    ],
)
def test_expanded_word_spacing_does_not_create_columns(spacing, first, second):
    commands = f"BT /F1 12 Tf {spacing} Tw 20 TL 30 370 Td ({first}) Tj T* ({second}) Tj ET"
    document = parse_pdf(pdf_bytes([commands]))

    assert [block.text for block in document.blocks] == [f"{first}\n{second}"]


@pytest.mark.parametrize("body_x", [None, 46, 50])
def test_aligned_spaces_keep_step_numbers_with_their_instructions(body_x):
    def step(marker, instruction, baseline):
        if body_x is not None:
            return text(marker, 30, baseline) + text(instruction, body_x, baseline)
        return text(f"{marker}   {instruction}", 30, baseline)

    commands = step("1.", "Stop writes.", 370) + step("2.", "Take backup.", 354) + step("3.", "Run upgrade.", 338)
    document = parse_pdf(pdf_bytes([commands]))

    assert [block.text for block in document.blocks] == ["1. Stop writes.\n2. Take backup.\n3. Run upgrade."]
    assert document.pages[0].method == "native" and document.coverage.covered == 1


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("leading", [13, 14])
def test_readable_native_lines_can_share_font_leading(leading, rotation):
    # Helvetica metrics vary by platform. At 13 pt even the narrower font
    # boxes overlap, while the rendered lines still have a clear gap.
    commands = (
        f"BT /F1 12 Tf {leading} TL 30 210 Td (Daily backups run at noon.) Tj T* (Restore the latest copy.) Tj ET"
    )
    document = parse_pdf(pdf_bytes([commands], rotation=rotation))

    assert [block.text for block in document.blocks] == ["Daily backups run at noon.\nRestore the latest copy."]
    assert document.pages[0].method == "native" and document.coverage.covered == 1
    assert read_parsed_document(serialize_parsed_document(document)) == document


@pytest.mark.parametrize("right_x", [185, 220])
def test_tightly_set_native_columns_survive_visual_verification_when_ocr_misses_them(monkeypatch, right_x):
    from pc_knowledge_base.pdf_ocr import PdfOcr

    monkeypatch.setattr(PdfOcr, "__call__", lambda self, image: ())
    source = pdf_bytes([
        f"BT /F1 12 Tf 13 TL {right_x} 210 Td (Manual review.) Tj T* (Extra runs.) Tj ET "
        "BT /F1 12 Tf 13 TL 30 210 Td (Daily backups run at noon.) Tj T* (Restore the latest copy.) Tj ET "
        "100 20 20 80 re f"
    ])

    document = parse_pdf(source)

    assert [block.text for block in document.blocks] == [
        "Daily backups run at noon.\nRestore the latest copy.",
        "Manual review.\nExtra runs.",
    ]
    assert {w.feature for w in document.pages[0].warnings} == {"pdf_visual_content"}


@pytest.mark.parametrize("paint,leading", [("", 7), ("1 Tr 5 w", 12)])
def test_distinct_baselines_do_not_make_overprinted_lines_readable(paint, leading):
    commands = f"BT /F1 12 Tf {paint} {leading} TL 30 210 Td (pppppp) Tj T* (HHHHHH) Tj ET"
    with pytest.raises(ContentError) as caught:
        parse_pdf(pdf_bytes([commands]))
    assert caught.value.report is not None and caught.value.report.code == "pdf_layout_ambiguous"


@pytest.mark.parametrize(("dx", "dy"), [(0, 0), (0, 3), (3.336, 0), (0, 7)])
def test_overprinted_digit_runs_cannot_be_interleaved_into_a_number(dx, dy):
    source = pdf_bytes([text("1234", 30, 210) + text("5678", 30 + dx, 210 - dy)])
    with pytest.raises(ContentError) as caught:
        parse_pdf(source)
    assert caught.value.report is not None and caught.value.report.code == "pdf_layout_ambiguous"


def test_repositioned_digits_in_one_text_object_cannot_fabricate_a_number():
    # Move back by four Helvetica digit advances before drawing the second run.
    source = pdf_bytes(["BT /F1 12 Tf 30 210 Td [(1234) 2224 (5678)] TJ ET"])
    with pytest.raises(ContentError) as caught:
        parse_pdf(source)
    assert caught.value.report is not None and caught.value.report.code == "pdf_layout_ambiguous"


@pytest.mark.parametrize(("x", "y", "expected"), [(56.4, 210, "12345678"), (30, 196, "1234\n5678")])
def test_readable_digit_runs_preserve_their_order(x, y, expected):
    # At x=56.4 the advances overlap slightly, but the digits are separate.
    document = parse_pdf(pdf_bytes([text("1234", 30, 210) + text("5678", x, y)]))
    assert [block.text for block in document.blocks] == [expected]
    assert document.pages[0].method == "native" and document.coverage.covered == 1


@pytest.mark.parametrize(
    ("commands", "expected"),
    [
        ("BT /F1 12 Tf 30 370 Td [(Hello) -278 (world)] TJ ET", "Hello world"),
        ("BT /F1 12 Tf 30 370 Td [(Hel) -50 (lo) -278 (world)] TJ ET", "Hello world"),
        ("BT /F1 12 Tf 30 370 Td [(Keep) -278 (a) -278 (copy)] TJ ET", "Keep a copy"),
        ("BT /F1 12 Tf 30 370 Td [(S) -150 (Q) -150 (L) -278 (query)] TJ ET", "SQL query"),
        (text("Hello", 30, 370) + text("world", 60.672, 370), "Hello world"),
    ],
)
def test_positioned_native_words_keep_their_separator(commands, expected):
    document = parse_pdf(pdf_bytes([commands]))

    assert [block.text for block in document.blocks] == [expected]
    assert document.pages[0].method == "native" and document.coverage.covered == 1


@pytest.mark.parametrize("value", ["123.45", "BACKUP", "Keep a copy", "20 mg"])
def test_uniform_character_spacing_preserves_words_and_numbers(value):
    # The tracked Helvetica space includes 150 units on each side of its 278-unit advance.
    tracked = " -578 ".join(" -150 ".join(f"({char})" for char in word) for word in value.split())
    document = parse_pdf(
        pdf_bytes([
            f"BT /F1 12 Tf 30 370 Td [{tracked}] TJ ET",
            f"BT /F1 12 Tf 30 370 Td 1.8 Tc ({value}) Tj ET",
        ])
    )

    assert [block.text for block in document.blocks] == [value, value]
    assert all(page.method == "native" for page in document.pages)


def test_native_run_can_fill_a_gap_in_another_text_object():
    commands = "BT /F1 12 Tf 30 210 Td [(AB) -3000 (CD)] TJ ET " + text("X", 60, 210)
    document = parse_pdf(pdf_bytes([commands]))
    assert [block.text for block in document.blocks] == ["AB X CD"]


@pytest.mark.parametrize(("top", "bottom"), [(1, 0), (2, 0), (0, 1), (0, 2), (2, 2)])
def test_spanning_headings_and_footers_stay_separate_from_widely_spaced_columns(top, bottom):
    headings = ["A document heading across both columns", "A second heading across both columns"][:top]
    footers = ["A document footer across both columns", "A second footer across both columns"][:bottom]
    header = "".join(text(line, 30, 450 + 30 * i, 16) for i, line in enumerate(reversed(headings)))
    footer = "".join(text(line, 30, 320 - 30 * i, 16) for i, line in enumerate(footers))
    body = text("R1", 230, 420) + text("L1", 30, 420) + text("R2", 230, 350) + text("L2", 30, 350)
    document = parse_pdf(pdf_bytes([footer + body + header]))
    assert [block.text for block in document.blocks] == [*headings, "L1", "L2", "R1", "R2", *footers]
    assert document.coverage.covered == 1


def test_spanning_lines_preserve_staggered_column_starts_and_ends():
    # The centered lines overlap the first left paragraph but not the short last one.
    heading = "Heading across both columns"
    footer = "Footer across both columns"
    body = text("R1", 230, 420) + text("Left paragraph", 30, 390) + text("R2", 230, 320) + text("L2", 30, 290)
    document = parse_pdf(pdf_bytes([text(heading, 80, 450, 16) + body + text(footer, 80, 260, 16)]))
    assert [block.text for block in document.blocks] == [heading, "Left paragraph", "L2", "R1", "R2", footer]
    assert document.coverage.covered == 1


def test_spanning_heading_stays_separate_when_the_columns_do_not_overlap_vertically():
    heading = "A document heading across both columns"
    body = text("L1", 30, 425) + text("L2", 30, 390) + text("R1", 230, 375) + text("R2", 230, 350)
    document = parse_pdf(pdf_bytes([text(heading, 30, 450, 16) + body]))
    assert document.blocks[0].text == heading
    assert "\n".join(block.text for block in document.blocks[1:]).splitlines() == ["L1", "L2", "R1", "R2"]
    assert document.coverage.covered == 1


def test_indented_right_column_stays_in_column_order_beneath_its_first_line():
    footer = "A document footer across the two columns"
    source = pdf_bytes([
        text("Right hand paragraph", 230, 450)
        + text("Left first", 30, 425)
        + text("R1", 230, 415)
        + text("Indented tail", 275, 390)
        + text("Left second", 30, 375)
        + text("R2", 230, 360)
        + text(footer, 30, 300, 16)
    ])
    document = parse_pdf(source)
    assert "\n".join(block.text for block in document.blocks).splitlines() == [
        "Left first",
        "Left second",
        "Right hand paragraph",
        "R1",
        "Indented tail",
        "R2",
        footer,
    ]
    assert document.coverage.covered == 1


@pytest.mark.parametrize("columns", [1, 2])
def test_centered_heading_stays_above_body_columns(columns):
    body = text("Left column", 30, 350)
    if columns == 2:
        body += text("Right column", 270, 355)
    document = parse_pdf(pdf_bytes([body + text("Heading", 180, 450)]))
    assert [block.text for block in document.blocks] == ["Heading", "Left column", "Right column"][: columns + 1]
    assert document.coverage.covered == 1


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_cropped_rotated_userunit_geometry_is_physical_points(rotation):
    builder = PdfBuilder()
    unit = builder.add(b"2.5")
    builder.page(
        text("Boundary", 60, 120), rotation=rotation, cropbox=(20, 30, 300, 400), extra=b"/UserUnit %d 0 R " % unit
    )
    document = parse_pdf(builder.build())
    assert document.blocks[0].text == "Boundary"
    geometry = page_geometry(document.blocks[0])
    assert geometry.bounds == (50, 75, 750, 1000)
    assert all(0 <= v <= 1 for p in geometry.canonical_polygon for v in p)
    assert geometry.native_polygon[0][0] >= 150
    assert read_parsed_document(serialize_parsed_document(document)) == document


@pytest.mark.parametrize(
    ("glyph", "cropbox"),
    [
        ("X", (0, 0, 300, 98)),  # Only the font's descent lies inside the page.
        ("O", (0, 0, 33, 102)),  # Even the tight box intersects, but only at an unpainted corner.
    ],
)
def test_cropbox_without_visible_glyphs_cannot_supply_document_text(glyph, cropbox):
    source = pdf_bytes([text(glyph, 30, 100, 24)], cropbox=cropbox)
    with closing(pdfium.PdfDocument(source)) as doc, closing(doc[0]) as page, closing(page.render(scale=3)) as bitmap:
        assert bitmap.to_numpy().min() == 255
    with pytest.raises(ContentError) as caught:
        parse_pdf(source)
    assert caught.value.report is not None
    assert caught.value.report.code == "pdf_no_content"


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_cropbox_excludes_only_the_invisible_character_from_a_native_line(rotation):
    # The left edge cuts through the advance of the I, between its ink and the V.
    source = pdf_bytes([text("IVisible", 30, 100, 24)], cropbox=(35, 20, 300, 119), rotation=rotation, unit=2)
    document = parse_pdf(source)
    assert [block.text for block in document.blocks] == ["Visible"]
    assert document.pages[0].method == "native"
    assert document.coverage.covered == 1
    region = page_geometry(document.blocks[0])
    assert min(x for x, _ in region.native_polygon) > region.bounds[0]


def test_cropbox_cannot_use_adjacent_ink_to_keep_an_invisible_glyph():
    # The bottom of X reaches the loose box of O in the same text object.
    source = pdf_bytes([text("XO", 30, 100, 24)], cropbox=(0, 0, 48, 102))
    assert [block.text for block in parse_pdf(source).blocks] == ["X"]


def test_cropbox_cannot_use_overlapping_glyph_ink_from_the_same_text_object(monkeypatch):
    from pc_knowledge_base.pdf_ocr import PdfOcr

    monkeypatch.setattr(PdfOcr, "__call__", lambda self, image: ())
    prefix = "BT /F1 24 Tf 30 100 Td -1.5 Tc "
    source = pdf_bytes([prefix + "(X) Tj ET", prefix + "(XO) Tj ET"], cropbox=(0, 0, 47, 102))
    with (
        closing(pdfium.PdfDocument(source)) as doc,
        closing(doc[0]) as control,
        closing(doc[1]) as overlapping,
        closing(control.render(scale=3)) as visible,
        closing(overlapping.render(scale=3)) as cropped,
    ):
        assert visible.to_numpy().min() < 255
        assert visible.to_numpy().tobytes() == cropped.to_numpy().tobytes()

    document = parse_pdf(source)
    assert document.blocks[0].text == "X"
    page = document.pages[1]
    text_on_page = "".join(block.text for block in document.blocks[page.block_range.start : page.block_range.end])
    assert text_on_page in ("X", "")
    if not text_on_page:
        assert page.coverage_state == "gap"


def test_cropbox_preserves_a_stroke_extending_past_the_fill_bounds():
    glyph = text("X", 30, 100, 24)
    source = pdf_bytes([glyph, "q 1 Tr 8 w " + glyph + " Q"], cropbox=(0, 0, 300, 98))
    document = parse_pdf(source)
    assert document.pages[0].method == "blank"
    assert [block.text for block in document.blocks] == ["X"]
    locator = document.blocks[0].locator
    assert isinstance(locator, PageLocator) and locator.page == 1


@pytest.mark.parametrize("mode,rotation", [(1, 0), (2, 90)])
def test_cropbox_preserves_visible_strokes_outside_the_character_advance(mode, rotation):
    glyph = text("X", 30, 100, 24)
    source = pdf_bytes(
        [text("Heading", 80, 250), f"q {mode} Tr 2 w {glyph} Q", f"q {mode} Tr 12 w {glyph} Q"],
        cropbox=(47, 0, 300, 300),
        rotation=rotation,
    )
    with (
        closing(pdfium.PdfDocument(source)) as doc,
        closing(doc[1]) as thin,
        closing(doc[2]) as thick,
        closing(thin.render(scale=3)) as empty,
        closing(thick.render(scale=3)) as visible,
    ):
        assert empty.to_numpy().min() == 255
        assert visible.to_numpy().min() < 255

    document = parse_pdf(source)

    assert document.pages[1].method == "blank"
    assert [block.text for block in document.blocks] == ["Heading", "X"]
    locator = document.blocks[1].locator
    assert isinstance(locator, PageLocator) and locator.page == 2
    assert min(x for x, _ in page_geometry(document.blocks[1]).native_polygon) == 47
    assert document.coverage.covered == 3


def test_cropbox_at_an_unpainted_stroke_corner_is_blank():
    # The stroke bounds reach the page, but the curve of the O does not.
    source = pdf_bytes(
        [text("Heading", 80, 50), "q 1 Tr 12 w " + text("O", 30, 100, 24) + " Q"], cropbox=(51, 0, 300, 96)
    )
    with closing(pdfium.PdfDocument(source)) as doc, closing(doc[1]) as page, closing(page.render(scale=3)) as bitmap:
        assert bitmap.to_numpy().min() == 255

    document = parse_pdf(source)

    assert [block.text for block in document.blocks] == ["Heading"]
    assert document.pages[1].method == "blank" and document.coverage.covered == 2


def test_cropped_stroke_shared_with_an_adjacent_glyph_leaves_a_gap_when_ocr_misses_it(monkeypatch):
    from pc_knowledge_base.pdf_ocr import PdfOcr

    monkeypatch.setattr(PdfOcr, "__call__", lambda self, image: ())
    commands = text("Heading", 80, 250) + "q 1 Tr 9 w " + text("XX", 30, 100, 24) + " Q"
    document = parse_pdf(pdf_bytes([commands], cropbox=(47, 0, 300, 300)))

    assert [block.text for block in document.blocks] == ["Heading"]
    assert document.coverage.covered == 0
    assert {w.feature for w in document.pages[0].warnings} == {"pdf_unrepresented_text"}


def test_cropbox_keeps_both_stroked_glyphs_with_separate_visible_ink(monkeypatch):
    from pc_knowledge_base.pdf_ocr import PdfOcr

    monkeypatch.setattr(PdfOcr, "__call__", lambda self, image: ())
    source = pdf_bytes(["q 1 Tr 8 w BT /F1 24 Tf 30 100 Td 10 Tc (XX) Tj ET Q"], cropbox=(0, 0, 300, 110))
    document = parse_pdf(source)
    assert [block.text for block in document.blocks] == ["X X"]


def test_compressed_page_dictionary_preserves_physical_bounds():
    builder = PdfBuilder()
    page = builder.page(text("Compressed page", 60, 120), unit=2.5, cropbox=(20, 30, 300, 400))
    document = parse_pdf(builder.build(compressed_page=page))
    assert document.blocks[0].text == "Compressed page"
    assert page_geometry(document.blocks[0]).bounds == (50, 75, 750, 1000)


def test_actual_page_and_input_boundaries_preserve_observations():
    thousand = pdf_bytes([text("First page", 30, 450), *([""] * 999)])
    assert ADAPTER.preflight(thousand).pages == 1000
    document = parse_pdf(thousand)
    assert len(document.pages) == document.coverage.covered == document.page_count == 1000
    too_many = pdf_bytes([text("First page", 30, 450), *([""] * 1000)])
    with pytest.raises(ContentError) as caught:
        parse_pdf(too_many)
    report = caught.value.report
    assert report is not None
    assert (report.code, report.page_count, report.stage) == ("pdf_page_limit", 1001, "preflight")
    assert report.limit_violation is not None
    assert report.limit_violation.observed == 1001
    source = pdf_bytes([text("At the byte limit", 30, 450)])
    before, after = source.rsplit(b"startxref", 1)
    at_limit = before + b" " * (50_000_001 - len(source) - 2) + b"\nstartxref" + after
    assert len(at_limit) == 50_000_000
    assert parse_pdf(at_limit).blocks[0].text == "At the byte limit"
    with pytest.raises(ContentError) as caught:
        parse_pdf(at_limit + b" ")
    assert caught.value.report is not None
    assert caught.value.report.code == "pdf_input_limit"
    assert caught.value.report is not None
    assert caught.value.report.limit_violation is not None
    assert caught.value.report.limit_violation.observed == 50_000_001


def test_adapter_preflight_preserves_pdf_input_limit_details():
    from dataclasses import replace

    source = pdf_bytes([text("Body", 30, 450)])
    limit = len(source) - 1
    limits = ADAPTER.capability.limits.model_copy(update={"input_bytes": limit})
    capability = ADAPTER.capability.model_copy(update={"limits": limits})
    adapter = replace(ADAPTER, capability=capability)
    with pytest.raises(ContentError) as caught:
        adapter.preflight(source)
    report = caught.value.report
    assert report is not None and report.code == "pdf_input_limit"
    assert report.limit_violation is not None
    assert (report.limit_violation.observed, report.limit_violation.limit) == (len(source), limit)


def test_underreported_page_count_cannot_hide_a_page():
    source = pdf_bytes([text("First page", 30, 450), text("Second page", 30, 450)]).replace(b"/Count 2", b"/Count 1")
    with pytest.raises(ContentError) as caught:
        parse_pdf(source)
    assert caught.value.report is not None
    assert (caught.value.report.code, caught.value.report.page_count) == ("pdf_invalid", 2)


@pytest.mark.parametrize(
    "case", ["corrupt", "encrypted", "encrypted-empty-password", "empty", "overlap", "invalid-unit"]
)
def test_deterministic_failures_are_structured(case):
    expected = {
        "corrupt": "pdf_invalid",
        "encrypted": "pdf_encrypted",
        "encrypted-empty-password": "pdf_encrypted",
        "empty": "pdf_no_content",
        "overlap": "pdf_layout_ambiguous",
        "invalid-unit": "pdf_invalid",
    }[case]
    if case == "corrupt":
        source = b"%PDF-1.7\ntruncated"
    elif case == "empty":
        source = pdf_bytes([""])
    elif case == "overlap":
        source = pdf_bytes([text("Overprinted", 30, 450) + text("Conflicting", 30, 450)])
    elif case == "invalid-unit":
        source = pdf_bytes([text("Invalid unit", 30, 450)], unit=0)
    else:
        source = encrypted_pdf(empty_password=case == "encrypted-empty-password")
    with pytest.raises(ContentError) as caught:
        parse_pdf(source)
    assert caught.value.report is not None
    assert caught.value.report.code == expected
    assert caught.value.report is not None
    assert caught.value.report.source_digest
    assert caught.value.report is not None
    assert "private-password" not in caught.value.report.model_dump_json()


def test_native_ligatures_preserve_all_characters_in_reading_order():
    # Helvetica StandardEncoding uses octal 256 and 257 for the fi and fl ligatures.
    source = pdf_bytes([r"BT /F1 12 Tf 30 450 Td (\256le \257ow) Tj ET"])
    document = read_parsed_document(serialize_parsed_document(parse_pdf(source)))

    assert [block.text for block in document.blocks] == ["file flow"]
    assert document.pages[0].method == "native" and document.coverage.covered == 1


def test_separate_overprinted_letters_are_not_a_ligature():
    # Move back by the advance of f and paint a separate i at the same origin.
    source = pdf_bytes(["BT /F1 12 Tf 30 450 Td [(f) 278 (i)] TJ ET"])
    with pytest.raises(ContentError) as caught:
        parse_pdf(source)
    assert caught.value.report is not None and caught.value.report.code == "pdf_layout_ambiguous"


def test_native_line_end_hyphen_preserves_visible_punctuation_and_line_break():
    source = pdf_bytes([text("A half-way hyphen-", 30, 450) + text("ation", 30, 430)])

    document = parse_pdf(source)

    assert [block.text for block in document.blocks] == ["A half-way hyphen-\nation"]
    assert document.pages[0].method == "native" and document.coverage.covered == 1
    assert read_parsed_document(serialize_parsed_document(document)) == document


def test_unmarked_control_character_is_not_a_line_end_hyphen():
    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def "
        b"/CMapName /Test def /CMapType 2 def 1 begincodespacerange <00> <FF> endcodespacerange "
        b"1 beginbfchar <58> <0002> endbfchar endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    with pytest.raises(ContentError) as caught:
        parse_pdf(pdf_bytes([text("AXB", 30, 450)], to_unicode=cmap))
    assert caught.value.report is not None and caught.value.report.code == "pdf_layout_ambiguous"


def test_utf16_pdfium_indices_do_not_drop_supplementary_unicode():
    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def "
        b"/CMapName /Test def /CMapType 2 def 1 begincodespacerange <00> <FF> endcodespacerange "
        b"4 beginbfchar <41> <0041> <42> <00E9> <43> <D83DDE00> <44> <4E2D> endbfchar "
        b"endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    result = parse_pdf(pdf_bytes(["BT /F1 12 Tf 30 450 Td <41424344> Tj ET"], to_unicode=cmap))
    assert result.blocks[0].text == "Aé😀中"
    assert read_parsed_document(serialize_parsed_document(result)) == result


def test_native_cjk_radicals_remain_searchable_without_normalizing_other_symbols(tmp_path):
    from pc_knowledge_base.store import Store

    from powercontext.builtin.plugins.storage import SQLitePluginStorage

    # The first two radicals stand for 用 and 人. The supplement also has
    # equivalents for 母 and 龟, but no unified ideograph for ⺀.
    value = "⽤于测试和⼈工智能，⺟⻳⺀²Ａ"  # noqa: RUF001 - intentionally full-width punctuation
    expected = "用于测试和人工智能，母龟⺀²Ａ"  # noqa: RUF001
    mapping = b" ".join(f"<{i:02X}> <{ord(char):04X}>".encode() for i, char in enumerate(value, 65))
    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def "
        b"/CMapName /Test def /CMapType 2 def 1 begincodespacerange <00> <FF> endcodespacerange "
        b"%d beginbfchar %s endbfchar endcmap CMapName currentdict /CMap defineresource pop end end"
        % (len(value), mapping)
    )
    source = pdf_bytes([text("ABCDEFGHIJKLMNOPQRSTUVWXYZ"[: len(value)], 30, 450)], to_unicode=cmap)
    document = read_parsed_document(serialize_parsed_document(parse_pdf(source)))
    chunks = content.chunk_document(document, {"max_chars": 80, "overlap": 0})

    async def search():
        storage = SQLitePluginStorage(tmp_path / "pdf.db")
        try:
            store = Store(storage, 2)
            await store.initialize()
            await store.prepare("scope", "doc", "result", chunks, [[1.0, 0.0]])
            for query in ("人工智能", "用于"):
                rows = await store.candidates(["scope"], query, [], "fts", 10)
                assert [row["text"] for row in rows] == [expected]
        finally:
            await storage.aclose()

    asyncio.run(search())


def native_and_scan(commands):
    with (
        closing(pdfium.PdfDocument(pdf_bytes([commands]))) as native,
        closing(pdfium.PdfDocument(scanned_pdf())) as scan,
        closing(pdfium.PdfDocument.new()) as combined,
    ):
        combined.import_pages(native)
        combined.import_pages(scan)
        output = io.BytesIO()
        combined.save(output)
        return output.getvalue()


def test_scanned_pdf_uses_real_bounded_ocr_and_page_coordinates():
    pytest.importorskip("rapidocr")
    source = scanned_pdf()
    result = parse_pdf(source)
    assert "Verify backups before restarting." in "\n".join(block.text for block in result.blocks)
    assert result.pages[0].method == "ocr"
    assert result.pages[0].raster_size is not None
    assert result.pages[0].raster_size.model_dump() == {"width": 1000, "height": 241}
    assert result.coverage.covered == result.coverage.total == 1
    assert not result.coverage.warnings
    region = page_geometry(result.blocks[0])
    assert all(0 <= v <= 1 for p in region.canonical_polygon for v in p)
    assert min(p[1] for p in region.canonical_polygon) == pytest.approx(40 / 240, abs=0.1)
    assert read_parsed_document(serialize_parsed_document(result)) == result


def test_rotated_ocr_locators_keep_raster_edge_on_crop_boundary(monkeypatch):
    from pc_knowledge_base.pdf_ocr import OcrRegion, PdfOcr

    def recognize(self, image):
        height, width = image.shape[:2]
        right = 0.05 * width
        return (
            OcrRegion(
                "Boundary line",
                0.99,
                ((0, 0.09 * height), (right, 0.09 * height), (right, 0.4 * height), (0, 0.4 * height)),
                "recognized",
            ),
            OcrRegion(
                "", 0.0, ((0, 0.6 * height), (right, 0.6 * height), (right, 0.95 * height), (0, 0.95 * height)), "empty"
            ),
        )

    monkeypatch.setattr(PdfOcr, "__call__", recognize)
    commands = (
        "q 20 30 100 50 re W n\n" + text("Boundary line", 50, 35) + "Q\n"
        "q 200 30 70 50 re W n\n" + text("Unrecognized", 210, 35) + "Q\n"
    )
    document = parse_pdf(pdf_bytes([commands], cropbox=(20, 30, 300, 400), rotation=90))
    assert [block.text for block in document.blocks] == ["Boundary line"]
    (warning,) = document.pages[0].warnings
    assert warning.feature == "pdf_ocr_empty"
    for region in (page_geometry(document.blocks[0]), page_geometry(warning)):
        assert region.bounds == (20, 30, 300, 400)
        assert min(y for _, y in region.native_polygon) == region.bounds[1]
    assert read_parsed_document(serialize_parsed_document(document)) == document


@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [(72000, 72000, (2000, 2000)), (72000, 36, (2000, 1)), (36, 72000, (1, 2000)), (0.1, 0.1, (1, 1))],
)
def test_full_page_raster_is_bounded_before_native_allocation(monkeypatch, width, height, expected):
    original = pdfium.PdfBitmap.new_native
    seen = []

    def allocate(w, h, *args, **kwargs):
        assert 1 <= w <= 2000 and 1 <= h <= 2000 and w * h <= 4_000_000
        seen.append((w, h))
        return original(w, h, *args, **kwargs)

    monkeypatch.setattr(pdfium.PdfBitmap, "new_native", allocate)
    source = pdf_bytes([f"0 0 0 rg 0 0 {width} {height} re f"], width=width, height=height)
    session = ADAPTER.open_session(source)
    try:
        page = session.parse_page(0)
        assert page.report.raster_size is not None
        assert (page.report.raster_size.width, page.report.raster_size.height) == expected
        assert seen == [expected]
        assert page.report.coverage_state == "gap"
        assert any(w.code == "no_text" for w in page.report.warnings)
    finally:
        session.close()


@pytest.mark.parametrize("status", [1, 2, 3, 0, 99])
def test_progressive_render_accepts_only_done_and_always_closes(monkeypatch, status):
    import pypdfium2.raw as raw

    start, close, proceed = raw.FPDF_RenderPageBitmap_Start, raw.FPDF_RenderPage_Close, raw.FPDF_RenderPage_Continue
    closed = []
    continued = []

    def begin(*args):
        actual = start(*args)
        while actual == raw.FPDF_RENDER_TOBECONTINUED:
            actual = proceed(args[1], args[-1])
        assert actual == raw.FPDF_RENDER_DONE
        return status

    def resume(*args):
        continued.append(True)
        return raw.FPDF_RENDER_DONE

    def end(*args):
        closed.append(True)
        return close(*args)

    monkeypatch.setattr(raw, "FPDF_RenderPageBitmap_Start", begin)
    monkeypatch.setattr(raw, "FPDF_RenderPage_Continue", resume)
    monkeypatch.setattr(raw, "FPDF_RenderPage_Close", end)
    if status in (1, 2):
        assert "backups" in parse_pdf(scanned_pdf()).blocks[0].text
        assert bool(continued) == (status == 1)
    else:
        with pytest.raises(ContentError) as caught:
            parse_pdf(scanned_pdf())
        assert caught.value.report is not None
        assert (caught.value.report.code, caught.value.report.stage, caught.value.report.failed_page) == (
            "pdf_render_failed",
            "render",
            0,
        )
    assert closed == [True]


def appearance_pdf(
    subtype="/Stamp", *, appearance=True, xfa=False, need_appearances=False, inherited_boxes=b"", cropbox=None
):
    builder = PdfBuilder(inherited_boxes=inherited_boxes)
    annotation = b"<< /Type /Annot /Subtype %s /Rect [30 200 370 300] /F 4 " % subtype.encode()
    if appearance:
        stream = builder.stream(
            b"1 1 1 rg 0 0 340 100 re f 0 0 0 rg BT /F1 24 Tf 10 40 Td (Appearance text) Tj ET",
            b"/Type /XObject /Subtype /Form /BBox [0 0 340 100] /Resources << /Font << /F1 %d 0 R >> >>" % builder.font,
        )
        annotation += b"/AP << /N %d 0 R >> " % stream
    if subtype == "/Widget":
        annotation += b"/FT /Tx /T (static-field) /V (Appearance text) "
    ref = builder.add(annotation + b">>")
    builder.page(annots=(ref,), cropbox=cropbox)
    catalog = b"/OpenAction << /S /JavaScript /JS (app.alert\\('must never execute'\\);) >> "
    if subtype == "/Widget" or xfa:
        form = b"<< /Fields [%d 0 R] /NeedAppearances %s " % (ref, b"true" if need_appearances else b"false")
        if xfa:
            form += b"/XFA (unsupported dynamic form) "
        catalog += b"/AcroForm %d 0 R " % builder.add(form + b">>")
    return builder.build(root_extra=catalog)


@pytest.mark.parametrize("subtype", ["/Stamp", "/Widget"])
def test_static_annotation_and_existing_form_appearance_are_visible_content(subtype):
    source = appearance_pdf(subtype)
    result = parse_pdf(source)
    assert "Appearance text" in "\n".join(b.text for b in result.blocks)
    assert result.pages[0].method == "ocr"
    assert result.coverage.covered == 1
    assert result.pages[0].raster_size is not None
    assert result.pages[0].raster_size.width <= 2000


def test_free_text_without_an_appearance_survives_alongside_native_content():
    builder = PdfBuilder()
    note = builder.add(
        b"<< /Type /Annot /Subtype /FreeText /Rect [30 200 370 300] /F 4 /DA (/F1 24 Tf 0 g) "
        b"/BS << /W 0 >> /Contents (Review note) >>"
    )
    link = builder.add(b"<< /Type /Annot /Subtype /Link /Rect [30 445 100 465] /Border [0 0 0] >>")
    builder.page(text("Ordinary text", 30, 450), annots=(note, link))

    document = parse_pdf(builder.build())

    assert [block.text for block in document.blocks] == ["Ordinary text", "Review note"]
    assert document.pages[0].method == "mixed" and document.coverage.covered == 1


def test_visible_stamp_without_a_renderable_appearance_cannot_report_complete_coverage():
    builder = PdfBuilder()
    stamp = builder.add(b"<< /Type /Annot /Subtype /Stamp /Rect [30 200 370 300] /Name /Approved >>")
    builder.page(text("Ordinary text", 30, 450), annots=(stamp,))

    with pytest.raises(ContentError) as caught:
        parse_pdf(builder.build())
    report = caught.value.report
    assert report is not None and report.code == "pdf_render_failed" and report.failed_page == 0
    assert report.coverage.covered == 0 and report.coverage.total == 1


@pytest.mark.parametrize("cropbox", [None, (20, 30, 300, 400)])
def test_annotated_page_inherits_boxes_for_ocr_and_checkpoint_recovery(cropbox):
    boxes = b"/MediaBox [0 0 400 500]"
    if cropbox is not None:
        boxes += b" /CropBox [%d %d %d %d]" % cropbox
    source = appearance_pdf(inherited_boxes=boxes)
    with closing(ADAPTER.open_session(source)) as session:
        page = session.parse_page(0)
        checkpoint = PageCheckpoint.from_page(page)
        fresh = session.finalize([page])
    saved = PageCheckpoint.model_validate_json(checkpoint.model_dump_json())
    with closing(ADAPTER.open_session(source, restored_pages=(saved,))) as resumed:
        assert resumed.finalize([resumed.parse_page(0)]) == fresh

    explicit = parse_pdf(appearance_pdf(cropbox=cropbox))
    assert fresh.pages[0].raster_size == explicit.pages[0].raster_size
    assert fresh.blocks == explicit.blocks
    assert [block.text for block in fresh.blocks] == ["Appearance text"]


def test_visible_stamp_does_not_expose_noview_text_to_ocr():
    builder = PdfBuilder()

    def stamp(label, bottom, flags):
        appearance = builder.stream(
            text(label, 10, 40, 24).encode(),
            b"/Type /XObject /Subtype /Form /BBox [0 0 340 100] /Resources << /Font << /F1 %d 0 R >> >>" % builder.font,
        )
        return builder.add(
            b"<< /Type /Annot /Subtype /Stamp /Rect [30 %d 370 %d] /F %d /AP << /N %d 0 R >> >>"
            % (bottom, bottom + 100, flags, appearance)
        )

    builder.page(annots=(stamp("Visible text", 300, 0), stamp("Hidden text", 100, pdfium.raw.FPDF_ANNOT_FLAG_NOVIEW)))
    result = parse_pdf(builder.build())
    assert [block.text for block in result.blocks] == ["Visible text"]
    assert result.coverage.covered == 1


@pytest.mark.parametrize(
    "kwargs",
    [{"xfa": True}, {"subtype": "/Widget", "appearance": False}, {"subtype": "/Widget", "need_appearances": True}],
)
def test_unreliable_forms_fail_instead_of_becoming_blank(kwargs):
    with pytest.raises(ContentError) as caught:
        parse_pdf(appearance_pdf(**kwargs))
    assert caught.value.report is not None
    assert caught.value.report.code == "pdf_unsupported_form"


@pytest.mark.parametrize("value,score,feature", [("", 0.0, "pdf_ocr_empty"), ("uncertain", 0.1, "pdf_ocr_low_score")])
def test_empty_and_low_recognition_are_page_facts_not_execution_errors(monkeypatch, value, score, feature):
    from rapidocr.ch_ppocr_rec.utils import CTCLabelDecode

    monkeypatch.setattr(CTCLabelDecode, "__call__", lambda self, *args, **kwargs: ([(value, score)], []))
    result = parse_pdf(native_and_scan(text("Reliable other page", 30, 450)))
    assert result.coverage.covered == 1 and result.coverage.total == 2
    assert result.pages[1].coverage_state == "gap"
    assert feature in {w.feature for w in result.pages[1].warnings}
    assert all(isinstance(w.locator, PageLocator) and w.locator.page == 1 for w in result.pages[1].warnings)
    assert result.blocks[0].text == "Reliable other page"
    assert read_parsed_document(serialize_parsed_document(result)) == result


def test_ocr_execution_failure_retains_completed_pages_without_content(monkeypatch):
    from rapidocr.inference_engine.onnxruntime import OrtInferSession

    def fail(*args, **kwargs):
        raise RuntimeError("private-provider-content")

    monkeypatch.setattr(OrtInferSession, "__call__", fail)
    with pytest.raises(ContentError) as caught:
        parse_pdf(native_and_scan(text("Private completed content", 30, 450)))
    report = caught.value.report
    assert report is not None
    assert (report.code, report.stage, report.failed_page, report.page_count) == ("pdf_ocr_failed", "ocr", 1, 2)
    assert report.completed_pages[0].block_count == 1
    assert report.coverage.covered == 1
    assert "Private completed content" not in report.model_dump_json()
    assert "private-provider-content" not in str(caught.value)


@pytest.mark.parametrize(
    "commands",
    ["q 0 0 1 1 re W n " + text("Clipped out text", 30, 450) + " Q", "1 1 1 rg " + text("White on white", 30, 450)],
)
def test_native_invisible_paint_cannot_be_published_as_visible_text(commands):
    with pytest.raises(ContentError) as caught:
        parse_pdf(pdf_bytes([commands]))
    assert caught.value.report is not None
    assert caught.value.report is not None
    assert caught.value.report.code == "pdf_no_content"


def composited_pdf(commands, *, mask_paint=None):
    builder = PdfBuilder()
    state = b"/BM /Screen"
    if mask_paint is not None:
        mask = builder.stream(
            mask_paint,
            b"/Type /XObject /Subtype /Form /BBox [0 0 400 500] /Group << /S /Transparency /CS /DeviceGray >>",
        )
        state = b"/SMask << /S /Luminosity /G %d 0 R >>" % mask
    builder.page(
        commands,
        resources=b"<< /Font << /F1 %d 0 R >> /ExtGState << /GS << %s >> >> >>" % (builder.font, state),
    )
    return builder.build()


@pytest.mark.parametrize("mask_paint", [None, b"0 g 0 0 400 500 re f"], ids=["screen", "soft-mask"])
def test_composited_text_invisible_on_white_cannot_supply_document_text(mask_paint):
    source = composited_pdf("/GS gs " + text("Layer text", 30, 300, 20), mask_paint=mask_paint)
    with (
        closing(pdfium.PdfDocument(source)) as doc,
        closing(doc[0]) as page,
        closing(page.render(scale=2, force_bitmap_format=pdfium.raw.FPDFBitmap_BGRA)) as bitmap,
    ):
        assert bitmap.to_numpy().min() == 255
    with pytest.raises(ContentError) as caught:
        parse_pdf(source)
    assert caught.value.report is not None and caught.value.report.code == "pdf_no_content"


def test_soft_mask_cannot_use_adjacent_ink_to_keep_a_hidden_suffix():
    # The mask ends between X and I, inside the advance of I.
    source = composited_pdf(
        text("Visible heading", 30, 450, 20) + "/GS gs " + text("XI", 30, 300, 20),
        mask_paint=b"0 g 0 0 400 500 re f 1 g 0 0 44 500 re f",
    )
    assert [block.text for block in parse_pdf(source).blocks] == ["Visible heading", "X"]


def test_composited_text_keeps_only_visible_lines():
    builder = PdfBuilder()
    builder.page(
        "/Dark gs " + text("Visible heading", 30, 450, 20) + "/Light gs " + text("Hidden line", 30, 300, 20),
        resources=b"<< /Font << /F1 %d 0 R >> /ExtGState << /Dark << /BM /Multiply >> /Light << /BM /Screen >> >> >>"
        % builder.font,
    )
    document = parse_pdf(builder.build())
    assert [block.text for block in document.blocks] == ["Visible heading"]
    assert document.coverage.covered == 1


def test_underline_and_whitespace_page_preserve_native_content():
    result = parse_pdf(
        pdf_bytes([
            text("Underlined text", 30, 450) + "0 0 0 RG 30 447 m 120 447 l S",
            text("   ", 30, 450),
        ])
    )
    assert result.blocks[0].text == "Underlined text"
    assert [page.method for page in result.pages] == ["native", "blank"]
    assert result.coverage.covered == 2


@pytest.mark.parametrize("supplied", ["empty", "duplicate", "foreign"])
def test_session_finalization_validates_supplied_page_set(supplied):
    session = ADAPTER.open_session(pdf_bytes([text("Body", 30, 450)]))
    try:
        page = session.parse_page(0)
        values = (
            []
            if supplied == "empty"
            else [page, page]
            if supplied == "duplicate"
            else [page.model_copy(update={"source_digest": "a" * 64})]
        )
        with pytest.raises(ContentError) as caught:
            session.finalize(values)
        assert caught.value.report is not None
        assert caught.value.report is not None
        assert caught.value.report.code in {"pdf_invalid", "pdf_profile_mismatch"}
    finally:
        session.close()


def test_thick_rule_covering_native_text_is_not_decoration():
    source = pdf_bytes([text("Obscured text", 30, 450) + "0 0 0 RG 100 w 0 450 m 400 450 l S"])
    with pytest.raises(ContentError) as caught:
        parse_pdf(source)
    assert caught.value.report is not None
    assert caught.value.report.code == "pdf_fusion_ambiguous"


@pytest.mark.parametrize("mode", [3, 7], ids=["invisible", "clip-only"])
def test_graphic_over_nonpainting_text_preserves_visible_heading(mode):
    footer = f"q BT /F1 12 Tf 30 60 Td {mode} Tr (Old OCR) Tj ET Q\n"
    source = pdf_bytes([text("Visible heading", 30, 450) + footer + "25 50 200 40 re f"])
    document = parse_pdf(source)

    assert [block.text for block in document.blocks] == ["Visible heading"]
    assert "pdf_visual_content" in {warning.feature for warning in document.pages[0].warnings}


def mixed_pdf(commands, *, scan_text="Scanned maintenance body.", scan_xy=(80, 330), to_unicode=None):
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (1000, 700), "white")
    ImageDraw.Draw(image).text(scan_xy, scan_text, font=ImageFont.truetype("DejaVuSans.ttf", 34), fill="black")
    return image_page(image, commands, to_unicode=to_unicode)


def test_mixed_page_preserves_native_title_and_real_scanned_body():
    document = parse_pdf(mixed_pdf(text("Native maintenance heading", 28.8, 210)))
    assert "\n".join(b.text for b in document.blocks) == "Native maintenance heading\nScanned maintenance body."
    assert document.pages[0].method == "mixed"
    assert document.coverage.covered == 1 and not document.coverage.warnings
    assert read_parsed_document(serialize_parsed_document(document)) == document


@pytest.mark.parametrize("rotation", [90, 180, 270])
def test_rotated_mixed_page_orders_scanned_and_native_columns_together(rotation):
    commands = text("Left item 1", 28.8, 210) + text("Left item 2", 28.8, 184)
    source = mixed_pdf(commands, scan_text="Right first\n\nRight next", scan_xy=(265, 84))
    buffer = io.BytesIO()
    with closing(pdfium.PdfDocument(source)) as pdf, closing(pdf[0]) as page:
        page.set_rotation(rotation)
        pdf.save(buffer)
    document = parse_pdf(buffer.getvalue())

    assert [block.text for block in document.blocks] == ["Left item 1\nLeft item 2", "Right first\nRight next"]
    assert document.pages[0].method == "mixed" and document.coverage.covered == 1


def test_same_line_mixed_sources_preserve_scan_suffix_and_multiple_native_fragments():
    commands = text("Native", 28.8, 180) + text("prefix", 70, 180)
    document = parse_pdf(mixed_pdf(commands, scan_text="scanned suffix.", scan_xy=(310, 170)))
    assert " ".join(" ".join(b.text for b in document.blocks).split()) == "Native prefix scanned suffix."
    assert document.coverage.covered == 1 and document.pages[0].method == "mixed"


def test_ocr_detector_padding_can_overlap_native_text_beside_the_scan():
    source = mixed_pdf(text("Hello world", 28.8, 210), scan_text="1234", scan_xy=(297, 96))
    document = parse_pdf(source)

    assert [block.text for block in document.blocks] == ["Hello world 1234"]
    assert document.coverage.covered == 1 and document.pages[0].method == "mixed"


@pytest.mark.parametrize("right_x", [265, 300])
def test_aligned_native_and_scanned_columns_preserve_a_narrow_gutter(right_x):
    commands = text("Left item 1", 28.8, 210) + text("Left item 2", 28.8, 184)
    document = parse_pdf(mixed_pdf(commands, scan_text="Right first\n\nRight next", scan_xy=(right_x, 84)))

    assert [block.text for block in document.blocks] == ["Left item 1\nLeft item 2", "Right first\nRight next"]
    left, right = (page_geometry(block).canonical_polygon for block in document.blocks)
    assert max(point[0] for point in left) < min(point[0] for point in right)
    assert document.pages[0].method == "mixed" and document.coverage.covered == 1


@pytest.mark.parametrize("layer", ["3 Tr", "1 1 1 rg"])
def test_hidden_old_ocr_does_not_override_fresh_scan_or_visible_native(layer):
    source = mixed_pdf(
        text("Visible heading", 28.8, 210) + "q " + layer + " " + text("Incorrect old OCR", 28.8, 120) + " Q"
    )
    document = parse_pdf(source)
    value = "\n".join(b.text for b in document.blocks)
    assert value == "Visible heading\nScanned maintenance body."
    assert document.pages[0].method == "mixed" and document.coverage.covered == 1


def test_same_position_native_duplicate_is_emitted_once_but_remote_duplicate_remains():
    source = mixed_pdf(text("Repeated phrase.", 28.8, 210), scan_text="Repeated phrase.")
    document = parse_pdf(source)
    assert "\n".join(b.text for b in document.blocks).count("Repeated phrase.") == 2
    assert document.coverage.covered == 1


def test_native_title_cannot_cover_nontext_picture_or_unknown_drawing():
    source = pdf_bytes([text("Chart caption", 30, 450) + "0 0 0 rg 50 200 30 100 re f 120 200 30 150 re f"])
    document = parse_pdf(source)
    assert document.blocks[0].text == "Chart caption"
    assert document.pages[0].method == "mixed"
    assert document.coverage.covered == 0
    assert "pdf_visual_content" in {w.feature for w in document.pages[0].warnings}
    assert all(isinstance(w.locator, PageLocator) and w.locator.region for w in document.pages[0].warnings)


@pytest.mark.parametrize("stage_state", ["low_score", "empty", "conflict", "partial", "ambiguous"])
def test_fusion_settles_stage_facts_after_native_reconciliation(monkeypatch, stage_state):
    from dataclasses import replace

    from pc_knowledge_base.pdf_ocr import PdfOcr

    original = PdfOcr.__call__

    def stages(self, image):
        facts = list(original(self, image))
        top = min(range(len(facts)), key=lambda i: min(p[1] for p in facts[i].polygon))
        fact = facts[top]
        if stage_state in {"low_score", "empty"}:
            facts[top] = replace(fact, text="" if stage_state == "empty" else fact.text, state=stage_state, score=0.1)
        elif stage_state == "conflict":
            facts[top] = replace(fact, text="Wrong OCR title")
        else:
            points = tuple((x + (100 if i in (1, 2) else 0), y) for i, (x, y) in enumerate(fact.polygon))
            facts[top] = replace(
                fact, polygon=points, characters=(), state="empty" if stage_state == "partial" else "recognized"
            )
        return tuple(facts)

    monkeypatch.setattr(PdfOcr, "__call__", stages)
    source = mixed_pdf(text("Visible heading", 28.8, 210))
    if stage_state == "ambiguous":
        with pytest.raises(ContentError) as caught:
            parse_pdf(source)
        assert caught.value.report is not None and caught.value.report.code == "pdf_fusion_ambiguous"
        return
    document = parse_pdf(source)
    assert document.blocks[0].text == "Visible heading"
    features = {w.feature for w in document.pages[0].warnings}
    if stage_state in {"low_score", "empty"}:
        assert not features and document.coverage.covered == 1
    elif stage_state == "conflict":
        assert features == {"pdf_native_ocr_conflict"}
    else:
        assert features == {"pdf_ocr_empty"}
        warning = document.pages[0].warnings[0]
        assert isinstance(warning.locator, PageLocator) and warning.locator.region
        assert min(p[0] for p in warning.locator.region.canonical_polygon) > 0.25


def test_partial_ocr_overlap_rejects_a_missing_final_character(monkeypatch):
    from pc_knowledge_base.pdf_ocr import OcrRegion, PdfOcr

    def box(left, right):
        return ((left, 86), (right, 86), (right, 124), (left, 124))

    source = mixed_pdf(text("A", 28.8, 210), scan_text="BC", scan_xy=(110, 84))
    characters = (("A", box(80, 102)), ("B", box(110, 133)))
    fact = OcrRegion("ABC", 0.99, box(80, 156), "recognized", characters)
    monkeypatch.setattr(PdfOcr, "__call__", lambda self, image: (fact,))

    with pytest.raises(ContentError) as caught:
        parse_pdf(source)

    assert caught.value.report is not None and caught.value.report.code == "pdf_fusion_ambiguous"


def test_unmatched_ocr_character_straddling_native_text_is_ambiguous(monkeypatch):
    from pc_knowledge_base.pdf_ocr import OcrRegion, PdfOcr

    source = mixed_pdf(text("Hello world", 28.8, 210), scan_text="1", scan_xy=(251, 84))
    box = ((239, 86), (274, 86), (274, 124), (239, 124))
    fact = OcrRegion("1", 0.99, box, "recognized", (("1", box),))
    monkeypatch.setattr(PdfOcr, "__call__", lambda self, image: (fact,))

    with pytest.raises(ContentError) as caught:
        parse_pdf(source)

    assert caught.value.report is not None and caught.value.report.code == "pdf_fusion_ambiguous"


@pytest.mark.parametrize("word", ["world", "Hello"])
@pytest.mark.parametrize("suffix", ["", "tail"])
def test_ocr_fragment_compares_only_the_native_word_at_its_position(monkeypatch, word, suffix):
    from pc_knowledge_base.pdf_ocr import OcrRegion, PdfOcr

    def box(left, right):
        return ((left, 86), (right, 86), (right, 124), (left, 124))

    source = mixed_pdf(text("Hello world", 28.8, 210), scan_text=suffix, scan_xy=(263, 84))
    characters = tuple((c, box(165 + 16 * i, 181 + 16 * i)) for i, c in enumerate(word))
    characters += tuple((c, box(265 + 15 * i, 280 + 15 * i)) for i, c in enumerate(suffix))
    fact = OcrRegion(word + suffix, 0.99, box(165, 325 if suffix else 245), "recognized", characters)
    monkeypatch.setattr(PdfOcr, "__call__", lambda self, image: (fact,))

    document = parse_pdf(source)

    assert [block.text for block in document.blocks] == ["Hello world tail" if suffix else "Hello world"]
    features = {warning.feature for warning in document.pages[0].warnings}
    assert features == (set() if word == "world" else {"pdf_native_ocr_conflict"})
    assert document.coverage.covered == (1 if word == "world" else 0)


@pytest.mark.parametrize("rotation", [90, 270])
def test_short_ocr_fragment_on_a_rotated_native_line_is_not_a_second_line(monkeypatch, rotation):
    from pc_knowledge_base.pdf_ocr import OcrRegion, PdfOcr

    commands = text("Hello world", 28.8, 210) + "BT /F1 12 Tf 30 160 Td 3 Tr (Hidden) Tj ET"
    source = pdf_bytes([commands], width=360, height=252, rotation=rotation)
    corners = ((207, 86), (245, 86), (245, 124), (207, 124))
    polygon = tuple((700 - y, x) if rotation == 90 else (y, 1000 - x) for x, y in corners)
    fact = OcrRegion("rld", 0.99, polygon, "recognized")
    monkeypatch.setattr(PdfOcr, "__call__", lambda self, image: (fact,))

    document = parse_pdf(source)

    assert [block.text for block in document.blocks] == ["Hello world"]
    assert document.coverage.covered == 1 and not document.pages[0].warnings


def test_rotated_partial_ocr_warning_excludes_the_native_line(monkeypatch):
    from pc_knowledge_base.pdf_ocr import OcrRegion, PdfOcr

    commands = text("Hello world", 28.8, 210) + "BT /F1 12 Tf 30 160 Td 3 Tr (Hidden) Tj ET"
    source = pdf_bytes([commands], width=360, height=252, rotation=90)
    # The detector extends past the end of the native line, down the rotated raster.
    fact = OcrRegion("", 0.0, ((576, 80), (614, 80), (614, 400), (576, 400)), "empty")
    monkeypatch.setattr(PdfOcr, "__call__", lambda self, image: (fact,))

    document = parse_pdf(source)

    (warning,) = document.pages[0].warnings
    assert warning.feature == "pdf_ocr_empty"
    native = page_geometry(document.blocks[0]).canonical_polygon
    gap = page_geometry(warning).canonical_polygon
    assert min(y for _, y in gap) > max(y for _, y in native)
    assert max(y for _, y in gap) == pytest.approx(0.4)


@pytest.mark.parametrize("mode,cropbox", [(3, None), (0, (0, 400, 400, 500)), (0, None)])
def test_only_visible_rtl_text_fails_native_direction_validation(mode, cropbox):
    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def "
        b"/CMapName /Test def /CMapType 2 def 1 begincodespacerange <00> <FF> endcodespacerange "
        b"1 beginbfchar <58> <05D0> endbfchar endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    commands = text("Visible heading", 30, 450) + f"BT /F1 12 Tf 30 360 Td {mode} Tr <58> Tj ET"
    source = pdf_bytes([commands], cropbox=cropbox, to_unicode=cmap)
    if mode == 0 and cropbox is None:
        with pytest.raises(ContentError) as caught:
            parse_pdf(source)
        assert caught.value.report is not None and caught.value.report.code == "pdf_layout_ambiguous"
        return

    document = parse_pdf(source)

    assert [block.text for block in document.blocks] == ["Visible heading"]
    assert document.coverage.covered == 1 and not document.pages[0].warnings


def test_table_grid_is_a_structure_gap_but_simple_border_is_decoration():
    body = text("Cell one", 40, 420) + text("Cell two", 220, 420)
    border = "20 380 350 90 re S\n"
    grid = "20 400 m 370 400 l S 195 380 m 195 470 l S"
    plain = parse_pdf(pdf_bytes([body + border]))
    assert plain.coverage.covered == 1 and plain.pages[0].method == "native"
    structured = parse_pdf(pdf_bytes([body + border + grid]))
    assert structured.coverage.covered == 0
    assert "pdf_table_structure" in {w.feature for w in structured.pages[0].warnings}


def test_disconnected_borders_are_decoration():
    borders = "".join(f"{x} 160 m {x + 80} 160 l {x + 80} 260 l {x} 260 l {x} 160 l S\n" for x in (20, 140, 260))
    document = parse_pdf(pdf_bytes([text("Visible heading", 30, 450) + borders]))

    assert [block.text for block in document.blocks] == ["Visible heading"]
    assert document.coverage.covered == 1 and not document.pages[0].warnings


@pytest.mark.parametrize("split", [100, 130], ids=["aligned", "staggered"])
def test_touching_cell_borders_form_a_table_grid(split):
    cells = f"20 160 80 50 re S 100 160 80 50 re S 20 210 {split - 20} 50 re S {split} 210 {180 - split} 50 re S"
    document = parse_pdf(pdf_bytes([text("Visible heading", 30, 450) + cells]))

    assert "pdf_table_structure" in {warning.feature for warning in document.pages[0].warnings}


@pytest.mark.parametrize("cropbox", [(0, 0, 100, 100), (0, 0, 275, 275)])
def test_grid_intersections_outside_cropbox_do_not_create_a_table_gap(cropbox):
    grid = "200 200 100 100 re S 200 250 m 300 250 l S 250 200 m 250 300 l S"
    document = parse_pdf(pdf_bytes([text("Visible", 10, 50) + grid], cropbox=cropbox))
    assert [block.text for block in document.blocks] == ["Visible"]
    assert document.coverage.covered == 1 and not document.pages[0].warnings


def test_one_ocr_line_can_bridge_two_native_fragments():
    commands = text("Start", 28.8, 180) + text("end.", 220, 180)
    document = parse_pdf(mixed_pdf(commands, scan_text="scanned middle", scan_xy=(230, 170)))
    assert " ".join(" ".join(b.text for b in document.blocks).split()) == "Start scanned middle end."
    assert document.coverage.covered == 1


def test_many_gap_pages_keep_regional_facts_and_bounded_document_summary(monkeypatch):
    from pc_knowledge_base.pdf_ocr import PdfOcr

    monkeypatch.setattr(PdfOcr, "__call__", lambda self, image: ())
    source = pdf_bytes([text("Useful page", 30, 450), *["0 0 0 rg 40 300 30 30 re f"] * 65], width=100, height=500)
    document = parse_pdf(source)
    assert document.coverage.covered == 1 and document.coverage.total == 66
    assert len(document.coverage.warnings) == 2
    assert all(len(page.warnings) == 2 for page in document.pages[1:])
    assert read_parsed_document(serialize_parsed_document(document)) == document


def test_page_fact_capacity_fails_without_truncation_or_content_in_failure(monkeypatch):
    from pc_knowledge_base.pdf_ocr import PdfOcr

    monkeypatch.setattr(PdfOcr, "__call__", lambda self, image: ())
    shapes = "\n".join(f"{10 + (i % 10) * 30} {100 + (i // 10) * 35} 10 10 re f" for i in range(65))
    with pytest.raises(ContentError) as caught:
        parse_pdf(pdf_bytes([text("Private body", 30, 450) + shapes]))
    report = caught.value.report
    assert report is not None and report.code == "pdf_output_limit"
    assert report.completed_pages == () and report.failed_page == 0
    assert "Private body" not in report.model_dump_json()


def test_cropped_visual_obligation_is_clipped_before_its_source_locator():
    source = pdf_bytes([text("Visible caption", 50, 400) + "0 0 0 rg 0 100 200 100 re f"], cropbox=(20, 0, 350, 500))
    document = parse_pdf(source)
    assert document.coverage.covered == 0
    for warning in document.pages[0].warnings:
        assert isinstance(warning.locator, PageLocator)
        if warning.locator.region:
            assert all(0 <= v <= 1 for p in warning.locator.region.canonical_polygon for v in p)


def test_scanned_formula_structure_is_a_known_gap_even_when_text_is_recognized():
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (1000, 300), "white")
    ImageDraw.Draw(image).text((30, 60), "∑ x = 100", font=ImageFont.truetype("DejaVuSans.ttf", 48), fill="black")
    buffer = io.BytesIO()
    image.save(buffer, format="PDF", resolution=200)
    document = parse_pdf(buffer.getvalue())
    assert "∑" in "".join(b.text for b in document.blocks)
    assert document.coverage.covered == 0
    assert "pdf_formula" in {w.feature for w in document.pages[0].warnings}


def test_aligned_ocr_region_spanning_native_and_scanned_lines_preserves_both(monkeypatch):
    from dataclasses import replace

    from pc_knowledge_base.pdf_ocr import PdfOcr

    original = PdfOcr.__call__

    def merged(self, image):
        facts = sorted(original(self, image), key=lambda fact: min(p[1] for p in fact.polygon))
        assert len(facts) == 2
        points = [p for fact in facts for p in fact.polygon]
        left, top, right, bottom = (
            min(p[0] for p in points),
            min(p[1] for p in points),
            max(p[0] for p in points),
            max(p[1] for p in points),
        )
        return (
            replace(
                facts[0],
                text=" ".join(f.text for f in facts),
                polygon=((left, top), (right, top), (right, bottom), (left, bottom)),
                characters=tuple(c for fact in facts for c in fact.characters),
            ),
        )

    monkeypatch.setattr(PdfOcr, "__call__", merged)
    document = parse_pdf(
        mixed_pdf(text("Visible maintenance heading", 28.8, 210), scan_text="Body.", scan_xy=(80, 330))
    )
    assert "\n".join(b.text for b in document.blocks) == "Visible maintenance heading\nBody."
    assert document.coverage.covered == 1


def test_narrow_visible_image_content_is_not_assumed_decorative():
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (1000, 700), "white")
    ImageDraw.Draw(image).rectangle((80, 330, 80, 360), fill="black")
    document = parse_pdf(image_page(image, text("Visible heading", 28.8, 210)))
    assert document.coverage.covered == 0 and document.pages[0].warnings


def test_aligned_ocr_between_separated_native_lines_cannot_be_dropped(monkeypatch):
    from dataclasses import replace

    from pc_knowledge_base.pdf_ocr import PdfOcr

    original = PdfOcr.__call__

    def merged(self, image):
        facts = sorted(original(self, image), key=lambda fact: min(p[1] for p in fact.polygon))
        assert len(facts) == 3
        points = [p for f in facts for p in f.polygon]
        left, top, right, bottom = (
            min(p[0] for p in points),
            min(p[1] for p in points),
            max(p[0] for p in points),
            max(p[1] for p in points),
        )
        return (
            replace(
                facts[0],
                text=" ".join(f.text for f in facts),
                polygon=((left, top), (right, top), (right, bottom), (left, bottom)),
                characters=tuple(c for fact in facts for c in fact.characters),
            ),
        )

    monkeypatch.setattr(PdfOcr, "__call__", merged)
    source = mixed_pdf(
        text("Visible maintenance heading", 28.8, 210) + text("Visible maintenance heading", 28.8, 90),
        scan_text="Body.",
        scan_xy=(80, 330),
    )
    document = parse_pdf(source)
    assert (
        "\n".join(b.text for b in document.blocks) == "Visible maintenance heading\nBody.\nVisible maintenance heading"
    )
    assert document.coverage.covered == 1


def test_broken_native_character_mapping_does_not_suppress_scanned_text():
    cmap = b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def /CMapName /Test def /CMapType 2 def 1 begincodespacerange <00> <FF> endcodespacerange 1 beginbfchar <58> <FFFD> endbfchar endcmap CMapName currentdict /CMap defineresource pop end end"
    source = mixed_pdf(text("Visible heading", 28.8, 210) + text("XXXXX", 28.8, 160), to_unicode=cmap)
    result = parse_pdf(source)
    value = "\n".join(b.text for b in result.blocks)
    assert "Visible heading" in value and "Scanned maintenance body." in value
    assert "�" not in value


@pytest.mark.parametrize("drawing", ["", "100 200 20 80 re f"], ids=["native", "mixed"])
def test_printable_unmapped_code_invalidates_only_its_own_text_object(monkeypatch, drawing):
    from pc_knowledge_base.pdf_ocr import PdfOcr

    monkeypatch.setattr(PdfOcr, "__call__", lambda self, image: ())
    builder = PdfBuilder()
    font = builder.add(
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
        b"/Encoding << /Type /Encoding /BaseEncoding /WinAnsiEncoding /Differences [67 /nosuchglyph] >> >>"
    )
    builder.page(
        text("Visible heading", 30, 450) + "BT /F2 18 Tf 30 350 Td (ABCDE) Tj ET\n" + drawing,
        resources=b"<< /Font << /F1 %d 0 R /F2 %d 0 R >> >>" % (builder.font, font),
    )

    document = parse_pdf(builder.build())

    assert [block.text for block in document.blocks] == ["Visible heading"]
    assert document.coverage.covered == 0
    assert "pdf_unrepresented_text" in {w.feature for w in document.pages[0].warnings}


def test_partially_broken_native_object_cannot_override_complete_real_ocr():
    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def "
        b"/CMapName /Test def /CMapType 2 def 1 begincodespacerange <00> <FF> endcodespacerange "
        b"1 beginbfchar <43> <FFFD> endbfchar endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    document = parse_pdf(pdf_bytes([text("ABCDE", 30, 450) + "100 200 20 80 re f"], to_unicode=cmap))
    assert [block.text for block in document.blocks] == ["ABCDE"]
    features = {warning.feature for warning in document.pages[0].warnings}
    assert "pdf_native_ocr_conflict" not in features and "pdf_visual_content" in features
    assert read_parsed_document(serialize_parsed_document(document)) == document


def test_ocr_candidate_over_solid_vector_keeps_a_graphics_gap(monkeypatch):
    from pc_knowledge_base.pdf_ocr import OcrRegion, PdfOcr

    def recognize(self, image):
        height, width = image.shape[:2]
        polygon = tuple((x * width, y * height) for x, y in ((0.24, 0.43), (0.31, 0.43), (0.31, 0.61), (0.24, 0.61)))
        return (OcrRegion("_", 0.99, polygon, "recognized"),)

    monkeypatch.setattr(PdfOcr, "__call__", recognize)
    document = parse_pdf(pdf_bytes([text("Caption", 30, 450) + "100 200 20 80 re f"]))
    assert [block.text for block in document.blocks] == ["Caption"]
    assert document.coverage.covered == 0
    assert {warning.feature for warning in document.pages[0].warnings} == {"pdf_visual_content"}


def test_many_native_columns_do_not_depend_on_python_recursion_limit():
    source = pdf_bytes(
        ["".join(f"BT /F1 2 Tf {30 + index * 12} 450 Td (X) Tj ET\n" for index in range(1100))],
        width=14000,
    )
    document = parse_pdf(source)
    assert [block.text for block in document.blocks] == ["X"] * 1100
    assert document.pages[0].method == "native" and document.coverage.covered == 1
    assert [min(p[0] for p in page_geometry(block).canonical_polygon) for block in document.blocks] == sorted(
        min(p[0] for p in page_geometry(block).canonical_polygon) for block in document.blocks
    )


def test_whitespace_table_grid_is_an_empty_gap_page_without_failing_document():
    grid = "20 380 350 90 re S\n20 400 m 370 400 l S 195 380 m 195 470 l S"
    document = parse_pdf(pdf_bytes([text("Visible content", 30, 450), text(" ", 40, 420) + grid]))
    assert [block.text for block in document.blocks] == ["Visible content"]
    page = document.pages[1]
    assert page.method != "blank" and page.coverage_state == "gap"
    assert page.block_range.start == page.block_range.end == 1
    assert "pdf_table_structure" in {warning.feature for warning in page.warnings}
    assert (document.coverage.covered, document.coverage.total) == (1, 2)
    assert read_parsed_document(serialize_parsed_document(document)) == document


@pytest.mark.parametrize("clip_small_line", [False, True])
def test_clipped_page_retains_coverage_obligation_for_visible_text_missed_by_real_ocr(clip_small_line):
    source = pdf_bytes([
        "q 0 0 95 500 re W n\n"
        + text("Visible heading", 30, 450)
        + ("q 0 0 35 500 re W n\n" if clip_small_line else "")
        + "BT /F1 1 Tf 30 300 Td (Missing small line) Tj ET\n"
        + ("Q\n" if clip_small_line else "")
        + "Q"
    ])
    document = parse_pdf(source)
    assert "Visible" in " ".join(block.text for block in document.blocks)
    if "Missing small line" not in " ".join(block.text for block in document.blocks):
        assert document.coverage.covered == 0
        assert any(
            warning.code == "unreadable_region" and isinstance(warning.locator, PageLocator) and warning.locator.region
            for warning in document.pages[0].warnings
        )
    if clip_small_line:
        assert "pdf_unrepresented_text" in {warning.feature for warning in document.pages[0].warnings}
    assert read_parsed_document(serialize_parsed_document(document)) == document


def test_blank_separator_in_layered_document_counts_as_covered():
    builder = PdfBuilder()
    group = builder.add(b"<< /Type /OCG /Name (Layer) >>")
    builder.page(text("Visible heading", 30, 450))
    builder.page()
    source = builder.build(root_extra=b"/OCProperties << /OCGs [%d 0 R] /D << /BaseState /ON >> >>" % group)
    document = read_parsed_document(serialize_parsed_document(parse_pdf(source)))

    assert [block.text for block in document.blocks] == ["Visible heading"]
    assert document.pages[1].method == "blank" and not document.pages[1].warnings
    assert document.coverage.covered == document.coverage.total == 2


def optional_content_pdf(commands, enabled, *, decoration=""):
    builder = PdfBuilder()
    group = builder.add(b"<< /Type /OCG /Name (Layer) >>")
    builder.page(
        text("Visible heading", 30, 450) + decoration + "/OC /Layer BDC\n" + commands + "\nEMC",
        resources=b"<< /Font << /F1 %d 0 R >> /Properties << /Layer %d 0 R >> >>" % (builder.font, group),
    )
    hidden = b"" if enabled else b"%d 0 R" % group
    catalog = b"/OCProperties << /OCGs [%d 0 R] /D << /BaseState /ON /OFF [%s] >> >> " % (group, hidden)
    return builder.build(root_extra=catalog)


@pytest.mark.parametrize("enabled", [False, True])
def test_optional_content_text_follows_rendered_layer_visibility(enabled):
    document = parse_pdf(optional_content_pdf(text("Layer body", 30, 360), enabled))
    assert "\n".join(block.text for block in document.blocks) == (
        "Visible heading\nLayer body" if enabled else "Visible heading"
    )
    assert document.coverage.covered == 1 and not document.pages[0].warnings


@pytest.mark.parametrize(
    ("commands", "decoration"),
    [
        ("0 g 25 350 200 40 re f", ""),
        # A visible underline cannot establish that the overlapping rectangle was painted.
        ("0 g 25 430 200 40 re f", "30 442 m 120 442 l S\n"),
        ("20 380 350 90 re S 20 400 m 370 400 l S 195 380 m 195 470 l S", ""),
    ],
    ids=["rectangle", "over-heading", "grid"],
)
def test_hidden_paths_do_not_obscure_text_or_leave_coverage_gaps(commands, decoration):
    source = optional_content_pdf(commands, enabled=False, decoration=decoration)
    document = parse_pdf(source)

    assert [block.text for block in document.blocks] == ["Visible heading"]
    assert document.coverage.covered == 1 and not document.pages[0].warnings


def test_visible_optional_path_leaves_a_coverage_gap():
    document = parse_pdf(optional_content_pdf("0 g 25 350 200 40 re f", enabled=True))

    assert document.coverage.covered == 0
    assert "pdf_visual_content" in {warning.feature for warning in document.pages[0].warnings}


@pytest.mark.parametrize("color", ["0 0 0", "0.2 0.6 0.2"])
def test_same_color_text_on_painted_background_is_not_published(color):
    source = pdf_bytes([
        text("Visible heading", 30, 450) + f"{color} rg 25 350 200 40 re f\n" + text("Invisible secret", 30, 360)
    ])
    document = parse_pdf(source)
    value = "\n".join(block.text for block in document.blocks)
    assert "Visible heading" in value
    assert "Invisible" not in value and "secret" not in value
    assert document.coverage.covered == 0  # The visible filled rectangle remains an unexplained graphic.
    assert read_parsed_document(serialize_parsed_document(document)) == document


def test_hidden_form_text_cannot_borrow_visible_text_at_the_same_location():
    builder = PdfBuilder()
    group = builder.add(b"<< /Type /OCG /Name (Hidden) >>")
    form = builder.stream(
        text("XXXXX", 30, 360).encode(),
        b"/Type /XObject /Subtype /Form /BBox [0 0 400 500] /Resources << /Font << /F1 %d 0 R >> >> /OC %d 0 R"
        % (builder.font, group),
    )
    builder.page(
        text("Visible heading", 30, 450) + text("ABCDE", 30, 360) + "q /Hidden Do Q",
        resources=b"<< /Font << /F1 %d 0 R >> /XObject << /Hidden %d 0 R >> >>" % (builder.font, form),
    )
    catalog = b"/OCProperties << /OCGs [%d 0 R] /D << /OFF [%d 0 R] >> >> " % (group, group)
    document = parse_pdf(builder.build(root_extra=catalog))
    assert [block.text for block in document.blocks] == ["Visible heading", "ABCDE"]
    assert not document.coverage.warnings and document.coverage.covered == 1


def test_same_color_text_cannot_borrow_overlapping_contrasting_text_pixels():
    source = pdf_bytes([
        text("Visible heading", 30, 450)
        + "0 0 0 rg 25 350 200 40 re f\n"
        + text("XXXXX", 30, 360)
        + "1 1 1 rg\n"
        + text("ABCDE", 30, 360)
    ])
    document = parse_pdf(source)
    value = "\n".join(block.text for block in document.blocks)
    assert "ABCDE" in value and "XXXXX" not in value


def test_invisible_text_cannot_borrow_adjacent_glyph_pixels():
    source = pdf_bytes([
        text("Visible heading", 30, 450)
        + "0 0 0 rg 25 350 200 40 re f\n"
        + text("X", 30, 360)
        + "1 1 1 rg BT /F1 2 Tf 37.7 360 Td (I) Tj ET"
    ])
    document = parse_pdf(source)
    assert "X" not in "\n".join(block.text for block in document.blocks)
    assert document.coverage.covered == 0


def test_invisible_overlapping_text_does_not_make_visible_native_text_ambiguous():
    source = pdf_bytes([text("ABCDE", 30, 450) + "q 3 Tr " + text("XXXXX", 30, 450) + " Q"])
    document = parse_pdf(source)
    assert [block.text for block in document.blocks] == ["ABCDE"]
    assert document.coverage.covered == 1 and not document.pages[0].warnings
