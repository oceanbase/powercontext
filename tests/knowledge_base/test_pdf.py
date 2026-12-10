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

import io
import sys
from pathlib import Path

import pytest

pytest.importorskip("pypdf")
pytest.importorskip("pypdfium2")
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base import content
from pc_knowledge_base.parser_contract import (
    ContentError,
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


def font_dictionary(page):
    resources = page["/Resources"]
    assert isinstance(resources, DictionaryObject)
    fonts = resources["/Font"]
    assert isinstance(fonts, DictionaryObject)
    font = fonts["/F1"]
    assert isinstance(font, DictionaryObject)
    return font


def pdf_bytes(pages, *, width=400, height=500, rotation=0, unit=1):
    writer = PdfWriter()
    font = writer._add_object(
        DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
    )
    for commands in pages:
        page = writer.add_blank_page(width, height)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
        })
        stream = DecodedStreamObject()
        stream.set_data(commands.encode() if isinstance(commands, str) else commands)
        page[NameObject("/Contents")] = writer._add_object(stream)
        page[NameObject("/Rotate")] = NumberObject(rotation)
        page[NameObject("/UserUnit")] = NumberObject(unit)
    result = io.BytesIO()
    writer.write(result)
    return result.getvalue()


def text(value, x, y):
    return f"BT /F1 12 Tf {x} {y} Td ({value}) Tj ET\n"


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


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_cropped_rotated_userunit_geometry_is_physical_points(rotation):
    from pypdf import PdfReader
    from pypdf.generic import FloatObject, RectangleObject

    source = pdf_bytes([text("Boundary", 60, 120)], rotation=rotation, unit=2)
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(source)))
    page = writer.pages[0]
    page[NameObject("/CropBox")] = RectangleObject((20, 30, 300, 400))
    page[NameObject("/UserUnit")] = writer._add_object(FloatObject(2.5))
    output = io.BytesIO()
    writer.write(output)
    document = parse_pdf(output.getvalue())
    assert document.blocks[0].text == "Boundary"
    geometry = page_geometry(document.blocks[0])
    assert geometry.bounds == (50, 75, 750, 1000)
    assert all(0 <= v <= 1 for p in geometry.canonical_polygon for v in p)
    assert geometry.native_polygon[0][0] >= 150
    assert read_parsed_document(serialize_parsed_document(document)) == document


def test_actual_page_and_input_boundaries_preserve_observations():
    thousand = pdf_bytes([text("First page", 30, 450), *([""] * 999)])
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


@pytest.mark.parametrize("case", ["corrupt", "encrypted", "empty", "overlap", "invalid-unit"])
def test_deterministic_failures_are_structured(case):
    source = pdf_bytes([text("Visible text", 30, 450)])
    expected = {
        "corrupt": "pdf_invalid",
        "encrypted": "pdf_encrypted",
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
        from pypdf import PdfReader

        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(source)))
        writer.encrypt("private-password")
        output = io.BytesIO()
        writer.write(output)
        source = output.getvalue()
    with pytest.raises(ContentError) as caught:
        parse_pdf(source)
    assert caught.value.report is not None
    assert caught.value.report.code == expected
    assert caught.value.report is not None
    assert caught.value.report.source_digest
    assert caught.value.report is not None
    assert "private-password" not in caught.value.report.model_dump_json()


def test_utf16_pdfium_indices_do_not_drop_supplementary_unicode():
    from pypdf import PdfReader

    source = pdf_bytes(["BT /F1 12 Tf 30 450 Td <41424344> Tj ET"])
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(source)))
    cmap = DecodedStreamObject()
    cmap.set_data(
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def "
        b"/CMapName /Test def /CMapType 2 def 1 begincodespacerange <00> <FF> endcodespacerange "
        b"4 beginbfchar <41> <0041> <42> <00E9> <43> <D83DDE00> <44> <4E2D> endbfchar "
        b"endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    font = font_dictionary(writer.pages[0])
    font[NameObject("/ToUnicode")] = writer._add_object(cmap)
    output = io.BytesIO()
    writer.write(output)
    result = parse_pdf(output.getvalue())
    assert result.blocks[0].text == "Aé😀中"
    assert read_parsed_document(serialize_parsed_document(result)) == result


def scanned_pdf(value="Verify backups before restarting.", size=(1000, 240)):
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", size, "white")
    ImageDraw.Draw(image).text((30, 40), value, font=ImageFont.load_default(size=36), fill="black")
    buffer = io.BytesIO()
    image.save(buffer, format="PDF", resolution=200)
    return buffer.getvalue()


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


@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [(72000, 72000, (2000, 2000)), (72000, 36, (2000, 1)), (36, 72000, (1, 2000)), (0.1, 0.1, (1, 1))],
)
def test_full_page_raster_is_bounded_before_native_allocation(monkeypatch, width, height, expected):
    import pypdfium2 as pdfium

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


def appearance_pdf(subtype="/Stamp", *, appearance=True, xfa=False, need_appearances=False):
    from pypdf import PdfReader
    from pypdf.generic import ArrayObject, BooleanObject, RectangleObject, TextStringObject

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes([""]))))
    page = writer.pages[0]
    font = font_dictionary(page)
    annotation = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject(subtype),
        NameObject("/Rect"): RectangleObject((30, 200, 370, 300)),
        NameObject("/F"): NumberObject(4),
    })
    if appearance:
        stream = DecodedStreamObject()
        stream.set_data(b"1 1 1 rg 0 0 340 100 re f 0 0 0 rg BT /F1 24 Tf 10 40 Td (Appearance text) Tj ET")
        stream.update({
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): RectangleObject((0, 0, 340, 100)),
            NameObject("/Resources"): DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
            }),
        })
        annotation[NameObject("/AP")] = DictionaryObject({NameObject("/N"): writer._add_object(stream)})
    if subtype == "/Widget":
        annotation[NameObject("/FT")] = NameObject("/Tx")
        annotation[NameObject("/T")] = TextStringObject("static-field")
        annotation[NameObject("/V")] = TextStringObject("Appearance text")
    ref = writer._add_object(annotation)
    page[NameObject("/Annots")] = ArrayObject([ref])
    if subtype == "/Widget" or xfa:
        form = DictionaryObject({
            NameObject("/Fields"): ArrayObject([ref]),
            NameObject("/NeedAppearances"): BooleanObject(need_appearances),
        })
        if xfa:
            form[NameObject("/XFA")] = TextStringObject("unsupported dynamic form")
        writer._root_object[NameObject("/AcroForm")] = writer._add_object(form)
    writer._root_object[NameObject("/OpenAction")] = DictionaryObject({
        NameObject("/S"): NameObject("/JavaScript"),
        NameObject("/JS"): TextStringObject("app.alert('must never execute');"),
    })
    result = io.BytesIO()
    writer.write(result)
    return result.getvalue()


@pytest.mark.parametrize("subtype", ["/Stamp", "/Widget"])
def test_static_annotation_and_existing_form_appearance_are_visible_content(subtype):
    source = appearance_pdf(subtype)
    result = parse_pdf(source)
    assert "Appearance text" in "\n".join(b.text for b in result.blocks)
    assert result.pages[0].method == "ocr"
    assert result.coverage.covered == 1
    assert result.pages[0].raster_size is not None
    assert result.pages[0].raster_size.width <= 2000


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
    from pypdf import PdfReader
    from rapidocr.ch_ppocr_rec.utils import CTCLabelDecode

    monkeypatch.setattr(CTCLabelDecode, "__call__", lambda self, *args, **kwargs: ([(value, score)], []))
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes([text("Reliable other page", 30, 450)]))))
    writer.add_page(PdfReader(io.BytesIO(scanned_pdf())).pages[0])
    output = io.BytesIO()
    writer.write(output)
    result = parse_pdf(output.getvalue())
    assert result.coverage.covered == 1 and result.coverage.total == 2
    assert result.pages[1].coverage_state == "gap"
    assert feature in {w.feature for w in result.pages[1].warnings}
    assert all(isinstance(w.locator, PageLocator) and w.locator.page == 1 for w in result.pages[1].warnings)
    assert result.blocks[0].text == "Reliable other page"
    assert read_parsed_document(serialize_parsed_document(result)) == result


def test_ocr_execution_failure_retains_completed_pages_without_content(monkeypatch):
    from pypdf import PdfReader
    from rapidocr.inference_engine.onnxruntime import OrtInferSession

    def fail(*args, **kwargs):
        raise RuntimeError("private-provider-content")

    monkeypatch.setattr(OrtInferSession, "__call__", fail)
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes([text("Private completed content", 30, 450)]))))
    writer.add_page(PdfReader(io.BytesIO(scanned_pdf())).pages[0])
    output = io.BytesIO()
    writer.write(output)
    with pytest.raises(ContentError) as caught:
        parse_pdf(output.getvalue())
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


def mixed_pdf(commands, *, scan_text="Scanned maintenance body.", scan_xy=(80, 330)):
    from PIL import Image, ImageDraw, ImageFont
    from pypdf import PdfReader
    from pypdf.generic import ArrayObject

    image = Image.new("RGB", (1000, 700), "white")
    ImageDraw.Draw(image).text(scan_xy, scan_text, font=ImageFont.truetype("DejaVuSans.ttf", 34), fill="black")
    buffer = io.BytesIO()
    image.save(buffer, format="PDF", resolution=200)
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(buffer.getvalue())))
    page = writer.pages[0]
    resources = page["/Resources"]
    assert isinstance(resources, DictionaryObject)
    native = PdfReader(io.BytesIO(pdf_bytes([commands])))
    native_resources = native.pages[0]["/Resources"]
    assert isinstance(native_resources, DictionaryObject)
    resources[NameObject("/Font")] = native_resources["/Font"]
    stream = DecodedStreamObject()
    stream.set_data(commands.encode())
    page[NameObject("/Contents")] = ArrayObject([page.raw_get("/Contents"), writer._add_object(stream)])
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def test_mixed_page_preserves_native_title_and_real_scanned_body():
    document = parse_pdf(mixed_pdf(text("Native maintenance heading", 28.8, 210)))
    assert "\n".join(b.text for b in document.blocks) == "Native maintenance heading\nScanned maintenance body."
    assert document.pages[0].method == "mixed"
    assert document.coverage.covered == 1 and not document.coverage.warnings
    assert read_parsed_document(serialize_parsed_document(document)) == document


def test_same_line_mixed_sources_preserve_scan_suffix_and_multiple_native_fragments():
    commands = text("Native", 28.8, 180) + text("prefix", 70, 180)
    document = parse_pdf(mixed_pdf(commands, scan_text="scanned suffix.", scan_xy=(310, 170)))
    assert " ".join(" ".join(b.text for b in document.blocks).split()) == "Native prefix scanned suffix."
    assert document.coverage.covered == 1 and document.pages[0].method == "mixed"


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


def test_table_grid_is_a_structure_gap_but_simple_border_is_decoration():
    body = text("Cell one", 40, 420) + text("Cell two", 220, 420)
    border = "20 380 350 90 re S\n"
    grid = "20 400 m 370 400 l S 195 380 m 195 470 l S"
    plain = parse_pdf(pdf_bytes([body + border]))
    assert plain.coverage.covered == 1 and plain.pages[0].method == "native"
    structured = parse_pdf(pdf_bytes([body + border + grid]))
    assert structured.coverage.covered == 0
    assert "pdf_table_structure" in {w.feature for w in structured.pages[0].warnings}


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
    from pypdf import PdfReader
    from pypdf.generic import RectangleObject

    source = pdf_bytes([text("Visible caption", 50, 400) + "0 0 0 rg 0 100 200 100 re f"])
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(source)))
    writer.pages[0][NameObject("/CropBox")] = RectangleObject((20, 0, 350, 500))
    buffer = io.BytesIO()
    writer.write(buffer)
    document = parse_pdf(buffer.getvalue())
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
    from pypdf import PdfReader
    from pypdf.generic import ArrayObject

    image = Image.new("RGB", (1000, 700), "white")
    ImageDraw.Draw(image).rectangle((80, 330, 80, 360), fill="black")
    buffer = io.BytesIO()
    image.save(buffer, format="PDF", resolution=200)
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(buffer.getvalue())))
    page = writer.pages[0]
    resources = page["/Resources"]
    assert isinstance(resources, DictionaryObject)
    native = PdfReader(io.BytesIO(pdf_bytes([""])))
    native_resources = native.pages[0]["/Resources"]
    assert isinstance(native_resources, DictionaryObject)
    resources[NameObject("/Font")] = native_resources["/Font"]
    stream = DecodedStreamObject()
    stream.set_data(text("Visible heading", 28.8, 210).encode())
    page[NameObject("/Contents")] = ArrayObject([page.raw_get("/Contents"), writer._add_object(stream)])
    buffer = io.BytesIO()
    writer.write(buffer)
    document = parse_pdf(buffer.getvalue())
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
    from pypdf import PdfReader

    source = mixed_pdf(text("Visible heading", 28.8, 210) + text("XXXXX", 28.8, 160))
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(source)))
    cmap = DecodedStreamObject()
    cmap.set_data(
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def /CMapName /Test def /CMapType 2 def 1 begincodespacerange <00> <FF> endcodespacerange 1 beginbfchar <58> <FFFD> endbfchar endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    font_dictionary(writer.pages[0])[NameObject("/ToUnicode")] = writer._add_object(cmap)
    output = io.BytesIO()
    writer.write(output)
    result = parse_pdf(output.getvalue())
    value = "\n".join(b.text for b in result.blocks)
    assert "Visible heading" in value and "Scanned maintenance body." in value
    assert "�" not in value


def test_partially_broken_native_object_cannot_override_complete_real_ocr():
    from pypdf import PdfReader

    source = pdf_bytes([text("ABCDE", 30, 450) + "100 200 20 80 re f"])
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(source)))
    cmap = DecodedStreamObject()
    cmap.set_data(
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def "
        b"/CMapName /Test def /CMapType 2 def 1 begincodespacerange <00> <FF> endcodespacerange "
        b"1 beginbfchar <43> <FFFD> endbfchar endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    font_dictionary(writer.pages[0])[NameObject("/ToUnicode")] = writer._add_object(cmap)
    output = io.BytesIO()
    writer.write(output)
    document = parse_pdf(output.getvalue())
    assert [block.text for block in document.blocks] == ["ABCDE"]
    assert "pdf_native_ocr_conflict" not in {warning.feature for warning in document.pages[0].warnings}
    assert read_parsed_document(serialize_parsed_document(document)) == document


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


@pytest.mark.parametrize("enabled", [False, True])
def test_optional_content_text_follows_rendered_layer_visibility(enabled):
    from pypdf import PdfReader
    from pypdf.generic import ArrayObject, TextStringObject

    source = pdf_bytes([text("Visible heading", 30, 450) + "/OC /Layer BDC\n" + text("Layer body", 30, 360) + "EMC"])
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(source)))
    group = writer._add_object(
        DictionaryObject({NameObject("/Type"): NameObject("/OCG"), NameObject("/Name"): TextStringObject("Layer")})
    )
    resources = writer.pages[0]["/Resources"]
    assert isinstance(resources, DictionaryObject)
    resources[NameObject("/Properties")] = DictionaryObject({NameObject("/Layer"): group})
    writer.root_object[NameObject("/OCProperties")] = DictionaryObject({
        NameObject("/OCGs"): ArrayObject([group]),
        NameObject("/D"): DictionaryObject({
            NameObject("/BaseState"): NameObject("/ON"),
            NameObject("/OFF"): ArrayObject([] if enabled else [group]),
        }),
    })
    output = io.BytesIO()
    writer.write(output)
    document = parse_pdf(output.getvalue())
    assert "\n".join(block.text for block in document.blocks) == (
        "Visible heading\nLayer body" if enabled else "Visible heading"
    )
    assert document.coverage.covered == 1 and not document.pages[0].warnings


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
    from pypdf import PdfReader
    from pypdf.generic import ArrayObject, RectangleObject, TextStringObject

    source = pdf_bytes([text("Visible heading", 30, 450) + text("ABCDE", 30, 360) + "q /Hidden Do Q"])
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(source)))
    group = writer._add_object(
        DictionaryObject({NameObject("/Type"): NameObject("/OCG"), NameObject("/Name"): TextStringObject("Hidden")})
    )
    resources = writer.pages[0]["/Resources"]
    assert isinstance(resources, DictionaryObject)
    form = DecodedStreamObject()
    form.set_data(text("XXXXX", 30, 360).encode())
    form.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Form"),
        NameObject("/BBox"): RectangleObject((0, 0, 400, 500)),
        NameObject("/Resources"): resources,
        NameObject("/OC"): group,
    })
    resources[NameObject("/XObject")] = DictionaryObject({NameObject("/Hidden"): writer._add_object(form)})
    writer.root_object[NameObject("/OCProperties")] = DictionaryObject({
        NameObject("/OCGs"): ArrayObject([group]),
        NameObject("/D"): DictionaryObject({NameObject("/OFF"): ArrayObject([group])}),
    })
    output = io.BytesIO()
    writer.write(output)
    document = parse_pdf(output.getvalue())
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
