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

import hashlib
import io
import struct
import sys
import zlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

pytest.importorskip("defusedxml")

from evaluation.knowledge_base.__main__ import score_parse
from evaluation.knowledge_base.fixtures import generate, office

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.content import chunk_document
from pc_knowledge_base.docx import DOCX_CAPABILITY, DOCX_MAX_TEXT_DEPTH, create_docx_adapter, docx_profile, parse_docx
from pc_knowledge_base.parser_contract import (
    ContentError,
    ParagraphLocator,
    ParsedDocument,
    Span,
    TableLocator,
)

MAIN = "word/document.xml"
KIND = "wordprocessingml.document.main"
SCHEMA = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


class StubRenderer:
    def __init__(self, marker="one"):
        self.marker = marker
        self.calls = 0

    def identity(self):
        return {"renderer": "protocol-stub", "marker": self.marker}

    def count_pages(self, data):
        self.calls += 1
        return 1


def package(body, *, styles=None, extra=None, document=None):
    parts = {
        MAIN: (
            KIND,
            document
            if document is not None
            else f'<w:document xmlns:w="{SCHEMA}"><w:body>{body}</w:body></w:document>',
        )
    }
    if styles is not None:
        parts["word/styles.xml"] = ("wordprocessingml.styles", styles)
    parts.update(extra or {})
    return office(parts, MAIN)


def paragraph(text="", *, style=None, suffix=""):
    properties = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{properties}<w:r><w:t>{text}</w:t>{suffix}</w:r></w:p>"


def deflated_package():
    original = package(paragraph("Visible"), extra={"word/padding.bin": ("", "A" * 10000)})
    output = io.BytesIO()
    with ZipFile(io.BytesIO(original)) as source, ZipFile(output, "w", compression=ZIP_DEFLATED) as target:
        for info in source.infolist():
            target.writestr(info, source.read(info), compress_type=ZIP_DEFLATED)
    return bytearray(output.getvalue())


def central_member(data, name):
    offset = data.index(b"PK\x01\x02")
    while True:
        fields = struct.unpack_from("<4s6H3L5H2L", data, offset)
        name_size, extra_size, comment_size = fields[10:13]
        if data[offset + 46 : offset + 46 + name_size] == name.encode():
            return offset
        offset += 46 + name_size + extra_size + comment_size


def short_prefix_deflated_package():
    data = deflated_package()
    prefix_size = 100
    prefix_crc = zlib.crc32(b"A" * prefix_size)
    with ZipFile(io.BytesIO(data)) as archive:
        local = archive.getinfo("word/padding.bin").header_offset
    struct.pack_into("<L", data, local + 14, prefix_crc)
    struct.pack_into("<L", data, local + 22, prefix_size)
    central = central_member(data, "word/padding.bin")
    struct.pack_into("<L", data, central + 16, prefix_crc)
    struct.pack_into("<L", data, central + 24, prefix_size)
    return bytes(data)


def corrupt_deflated_package():
    data = deflated_package()
    with ZipFile(io.BytesIO(data)) as archive:
        info = archive.getinfo("word/padding.bin")
    fields = struct.unpack_from("<4s5H3L2H", data, info.header_offset)
    payload = info.header_offset + 30 + fields[-2] + fields[-1]
    data[payload] ^= 0xFF
    return bytes(data)


def rename_part(data, old, new, *, update_xml=False):
    output = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as source, ZipFile(output, "w") as target:
        for info in source.infolist():
            payload = source.read(info)
            original_name = info.filename
            if original_name == old:
                info.filename = new
            if update_xml and original_name in {"[Content_Types].xml", "_rels/.rels", "word/_rels/document.xml.rels"}:
                payload = payload.replace(old.encode(), new.encode())
            target.writestr(info, payload)
    return output.getvalue()


def test_frozen_docx_matches_independent_expected_output_and_chunks():
    files, expected = generate()
    adapter = create_docx_adapter(StubRenderer())
    document = adapter.parse_document(files["seal.docx"])

    assert score_parse({"seal.docx": document}, expected)
    assert ParsedDocument.model_validate_json(document.model_dump_json()) == document
    assert document.source_digest == hashlib.sha256(files["seal.docx"]).hexdigest()
    assert adapter.preflight(files["seal.docx"]).pages == 1
    chunks = chunk_document(document, {"max_chars": 80, "overlap": 10})
    assert [chunk["text"] for chunk in chunks] == ["Replace the valve seal", "Gasket"]
    assert chunks[0]["source_locator"] == {"kind": "paragraph", "paragraph": 0}
    assert chunks[1]["source_locator"] == {
        "kind": "table",
        "table": 0,
        "rows": {"start": 0, "end": 1},
        "columns": {"start": 0, "end": 1},
    }


def test_headings_tables_empty_cells_and_source_order():
    styles = (
        '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:style w:type="paragraph" w:styleId="Base"><w:name w:val="Normal"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="heading 1"/>'
        '<w:basedOn w:val="Base"/></w:style></w:styles>'
    )
    table = (
        "<w:tbl>"
        '<w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr>' + paragraph("Wide") + "</w:tc>"
        "<w:tc>" + paragraph("Right") + "</w:tc></w:tr>"
        "<w:tr><w:tc>" + paragraph("") + "</w:tc><w:tc>" + paragraph("Last") + "</w:tc></w:tr>"
        "</w:tbl>"
    )
    data = package(
        paragraph("Heading", style="Title") + paragraph("Before") + table + paragraph("After"), styles=styles
    )
    output = parse_docx(data, DOCX_CAPABILITY.limits)

    assert [block.text for block in output.blocks] == ["Heading", "Before", "Wide", "Right", "Last", "After"]
    assert all(block.heading_path == ("Heading",) for block in output.blocks)
    assert output.blocks[0].locator == ParagraphLocator(paragraph=0)
    assert output.blocks[2].locator == TableLocator(table=0, rows=Span(start=0, end=1), columns=Span(start=0, end=2))
    assert output.blocks[3].locator == TableLocator(table=0, rows=Span(start=0, end=1), columns=Span(start=2, end=3))
    assert output.blocks[4].locator == TableLocator(table=0, rows=Span(start=1, end=2), columns=Span(start=1, end=2))
    assert output.blocks[-1].locator == ParagraphLocator(paragraph=2)
    assert output.coverage.covered == 6
    assert output.coverage.total == 7
    assert output.coverage.warnings[0].code == "no_text"


def test_unsupported_content_returns_bounded_coverage_warnings():
    drawing = '<w:drawing><wp:inline xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"/></w:drawing>'
    data = package(paragraph("Visible", suffix=drawing) + paragraph(""))
    output = parse_docx(data, DOCX_CAPABILITY.limits)

    assert len(output.blocks) == 1
    assert output.coverage.total is None
    assert {warning.code for warning in output.coverage.warnings} == {"unsupported_content", "no_text"}
    assert len(output.coverage.warnings) <= 64


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"not a docx", "valid ZIP"),
        (package("", document="<broken"), "invalid XML"),
        (package(""), "no extractable text"),
    ],
)
def test_invalid_encrypted_and_empty_documents_fail_deterministically(data, message):
    with pytest.raises(ContentError, match=message):
        parse_docx(data, DOCX_CAPABILITY.limits)


def test_expanded_size_and_extracted_text_are_bounded_before_completion():
    data = bytearray(package(paragraph("text"), extra={"word/padding.bin": ("", "padding")}))
    central = data.index(b"PK\x01\x02")
    expanded_limit = DOCX_CAPABILITY.limits.expanded_bytes
    assert expanded_limit is not None
    struct.pack_into("<L", data, central + 24, expanded_limit + 1)
    with pytest.raises(ContentError, match="expanded byte limit"):
        parse_docx(bytes(data), DOCX_CAPABILITY.limits)

    limited = DOCX_CAPABILITY.limits.model_copy(update={"extracted_chars": 3})
    with pytest.raises(ContentError, match="extracted character limit"):
        parse_docx(package(paragraph("four")), limited)


def test_exact_input_size_boundary_and_missing_renderer():
    base = package(paragraph("bounded"), extra={"word/padding.bin": ("", "")})
    padding = 50_000_000 - len(base)
    assert padding > 0
    largest = package(paragraph("bounded"), extra={"word/padding.bin": ("", "x" * padding)})
    assert len(largest) == 50_000_000
    assert parse_docx(largest, DOCX_CAPABILITY.limits).blocks[0].text == "bounded"

    adapter = create_docx_adapter(None)
    adapter.check_input_size(largest)
    with pytest.raises(ContentError, match="File exceeds 50000000 bytes"):
        adapter.check_input_size(b"x" * 50_000_001)
    with pytest.raises(ContentError, match="configured renderer"):
        adapter.preflight(largest)
    with pytest.raises(ContentError, match="configured renderer"):
        adapter.parse_document(package(paragraph("text")))


def test_docx_profile_tracks_renderer_identity():
    first = docx_profile(StubRenderer("one"))
    assert docx_profile(StubRenderer("one")) == first
    assert docx_profile(StubRenderer("two")).config_digest != first.config_digest
    assert docx_profile(None).config_digest != first.config_digest


def test_member_crc_and_actual_sizes_are_checked_before_extraction():
    data = bytearray(package(paragraph("text"), extra={"word/padding.bin": ("", "UNIQUE-CRC-PAYLOAD")}))
    payload = data.index(b"UNIQUE-CRC-PAYLOAD")
    data[payload] ^= 1
    with pytest.raises(ContentError, match="corrupt or unsupported"):
        parse_docx(bytes(data), DOCX_CAPABILITY.limits)


def test_excessive_text_nesting_is_a_deterministic_content_error():
    depth = DOCX_MAX_TEXT_DEPTH + 1
    body = "<w:p>" + "<w:ins>" * depth + "<w:r><w:t>deep</w:t></w:r>" + "</w:ins>" * depth + "</w:p>"
    with pytest.raises(ContentError, match="nested text depth"):
        parse_docx(package(body), DOCX_CAPABILITY.limits)


def test_renderer_rejects_external_assets_but_allows_hyperlinks():
    external = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
        'Target="https://example.invalid/image.png" TargetMode="External"/></Relationships>'
    )
    renderer = StubRenderer()
    adapter = create_docx_adapter(renderer)
    data = package(paragraph("text"), extra={"word/_rels/document.xml.rels": ("", external)})
    with pytest.raises(ContentError, match="external assets"):
        adapter.preflight(data)
    assert renderer.calls == 0

    hyperlink = external.replace("/image", "/hyperlink").replace(
        "https://example.invalid/image.png", "https://example.invalid"
    )
    data = package(paragraph("text"), extra={"word/_rels/document.xml.rels": ("", hyperlink)})
    assert adapter.preflight(data).pages == 1


# Public fixture: https://github.com/nolze/msoffcrypto-tool/blob/master/tests/inputs/example_password.docx
# MIT License, Copyright (c) 2015 nolze.
# Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
# documentation files (the "Software"), to deal in the Software without restriction, including without limitation
# the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and
# to permit persons to whom the Software is furnished to do so, subject to the following conditions: the above
# copyright notice and this permission notice shall be included in all copies or substantial portions of the
# Software. THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT
# LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT
# SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
# OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
# DEALINGS IN THE SOFTWARE.
def test_real_encrypted_docx_is_rejected_without_calling_renderer():
    data = (Path(__file__).parent / "fixtures" / "encrypted.docx").read_bytes()
    assert hashlib.sha256(data).hexdigest() == "0605624697328060fdc75ca9929ea20b9d63ebed9387ff1a97aaf9979757234a"
    assert data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    renderer = StubRenderer()
    with pytest.raises(ContentError, match="encrypted"):
        create_docx_adapter(renderer).preflight(data)
    assert renderer.calls == 0


def test_row_level_content_control_preserves_table_order_and_coverage():
    row = "<w:tr><w:tc>" + paragraph("Before") + "</w:tc></w:tr>"
    controlled = "<w:sdt><w:sdtContent><w:tr><w:tc>" + paragraph("Controlled") + "</w:tc></w:tr></w:sdtContent></w:sdt>"
    after = "<w:tr><w:tc>" + paragraph("After") + "</w:tc></w:tr>"
    output = parse_docx(package("<w:tbl>" + row + controlled + after + "</w:tbl>"), DOCX_CAPABILITY.limits)

    assert [block.text for block in output.blocks] == ["Before", "Controlled", "After"]
    assert [block.locator for block in output.blocks] == [
        TableLocator(table=0, rows=Span(start=index, end=index + 1), columns=Span(start=0, end=1)) for index in range(3)
    ]
    assert output.coverage.covered == output.coverage.total == 3
    assert output.coverage.warnings == ()


def test_cell_level_content_control_preserves_columns_and_coverage():
    before = "<w:tc>" + paragraph("Before") + "</w:tc>"
    controlled = "<w:sdt><w:sdtContent><w:tc>" + paragraph("Controlled") + "</w:tc></w:sdtContent></w:sdt>"
    after = "<w:tc>" + paragraph("After") + "</w:tc>"
    data = package("<w:tbl><w:tr>" + before + controlled + after + "</w:tr></w:tbl>")
    output = parse_docx(data, DOCX_CAPABILITY.limits)

    assert [block.text for block in output.blocks] == ["Before", "Controlled", "After"]
    assert [block.locator for block in output.blocks] == [
        TableLocator(table=0, rows=Span(start=0, end=1), columns=Span(start=index, end=index + 1)) for index in range(3)
    ]
    assert output.coverage.covered == output.coverage.total == 3
    assert output.coverage.warnings == ()


def test_outline_level_nine_is_body_text_and_overrides_heading_inheritance():
    styles = (
        f'<w:styles xmlns:w="{SCHEMA}">'
        '<w:style w:type="paragraph" w:styleId="Heading"><w:name w:val="heading 1"/>'
        '<w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Body"><w:name w:val="heading 1"/><w:basedOn w:val="Heading"/>'
        '<w:pPr><w:outlineLvl w:val="9"/></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Unused"><w:name w:val="heading 1"/>'
        '<w:pPr><w:outlineLvl w:val="9"/></w:pPr></w:style></w:styles>'
    )
    direct = (
        '<w:p><w:pPr><w:pStyle w:val="Heading"/><w:outlineLvl w:val="9"/></w:pPr>'
        "<w:r><w:t>Direct body</w:t></w:r></w:p>"
    )
    body = paragraph("Heading", style="Heading") + paragraph("Styled body", style="Body") + direct
    output = parse_docx(package(body, styles=styles), DOCX_CAPABILITY.limits)

    assert [block.text for block in output.blocks] == ["Heading", "Styled body", "Direct body"]
    assert [block.heading_path for block in output.blocks] == [("Heading",)] * 3

    invalid = direct.replace('w:val="9"', 'w:val="10"')
    with pytest.raises(ContentError, match="invalid outline level"):
        parse_docx(package(invalid), DOCX_CAPABILITY.limits)


def test_referenced_headers_and_footers_report_coverage_gaps():
    relationships = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>'
        "</Relationships>"
    )
    header = f'<w:hdr xmlns:w="{SCHEMA}"><w:p><w:r><w:t>Header</w:t></w:r></w:p></w:hdr>'
    footer = f'<w:ftr xmlns:w="{SCHEMA}"><w:p><w:r><w:t>Footer</w:t></w:r></w:p></w:ftr>'
    document = (
        f'<w:document xmlns:w="{SCHEMA}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<w:body>" + paragraph("Visible") + '<w:sectPr><w:headerReference w:type="default" r:id="rId1"/>'
        '<w:footerReference w:type="default" r:id="rId2"/></w:sectPr></w:body></w:document>'
    )
    output = parse_docx(
        package(
            "",
            document=document,
            extra={
                "word/_rels/document.xml.rels": ("", relationships),
                "word/header1.xml": ("wordprocessingml.header", header),
                "word/footer1.xml": ("wordprocessingml.footer", footer),
            },
        ),
        DOCX_CAPABILITY.limits,
    )

    assert [block.text for block in output.blocks] == ["Visible"]
    assert output.coverage.total is None
    assert {(warning.code, warning.feature) for warning in output.coverage.warnings} == {
        ("unsupported_content", "header_content"),
        ("unsupported_content", "footer_content"),
    }


def test_additional_content_warnings_stay_within_the_contract_budget():
    body = paragraph("Visible") + "".join(f"<w:unknown{index}/>" for index in range(70))
    output = parse_docx(package(body), DOCX_CAPABILITY.limits)

    assert output.coverage.total is None
    assert len(output.coverage.warnings) == 64
    assert output.coverage.warnings[-1].feature == "additional_content_gaps"


def test_deflated_package_rejects_short_declared_prefix_before_renderer():
    renderer = StubRenderer()
    with pytest.raises(ContentError, match=r"corrupt or unsupported|declared|central directory"):
        create_docx_adapter(renderer).preflight(short_prefix_deflated_package())
    assert renderer.calls == 0


def test_deflated_package_normalizes_zlib_failures():
    with pytest.raises(ContentError, match="corrupt or unsupported"):
        parse_docx(corrupt_deflated_package(), DOCX_CAPABILITY.limits)


def test_valid_deflated_package_remains_readable():
    output = parse_docx(deflated_package(), DOCX_CAPABILITY.limits)
    assert [block.text for block in output.blocks] == ["Visible"]
    assert output.coverage.covered == output.coverage.total == 1


def test_opc_part_lookup_is_ascii_case_insensitive():
    data = rename_part(package(paragraph("Visible")), "word/document.xml", "Word/Document.xml")
    output = parse_docx(data, DOCX_CAPABILITY.limits)
    assert [block.text for block in output.blocks] == ["Visible"]


def test_opc_rejects_case_insensitive_duplicate_parts():
    original = package(paragraph("Visible"))
    output = io.BytesIO()
    with ZipFile(io.BytesIO(original)) as source, ZipFile(output, "w") as target:
        for info in source.infolist():
            target.writestr(info, source.read(info))
        target.writestr("Word/Document.xml", source.read("word/document.xml"))
    with pytest.raises(ContentError, match="unsafe or duplicate part name"):
        parse_docx(output.getvalue(), DOCX_CAPABILITY.limits)


def test_styles_part_is_resolved_from_main_document_relationships():
    styles = (
        f'<w:styles xmlns:w="{SCHEMA}">'
        '<w:style w:type="paragraph" w:styleId="Heading"><w:name w:val="heading 1"/></w:style></w:styles>'
    )
    relationships = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="formatting.xml"/></Relationships>'
    )
    data = rename_part(
        package(
            paragraph("Budget", style="Heading") + paragraph("Following"),
            styles=styles,
            extra={"word/_rels/document.xml.rels": ("", relationships)},
        ),
        "word/styles.xml",
        "word/formatting.xml",
        update_xml=True,
    )
    output = parse_docx(data, DOCX_CAPABILITY.limits)
    assert [block.heading_path for block in output.blocks] == [("Budget",), ("Budget",)]


def test_alternate_content_selects_one_supported_branch():
    alternate = (
        '<w:p><mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        '<mc:Choice Requires="w"><w:r><w:t>Choice</w:t></w:r></mc:Choice>'
        "<mc:Fallback><w:r><w:t>Fallback</w:t></w:r></mc:Fallback></mc:AlternateContent></w:p>"
    )
    output = parse_docx(package(alternate), DOCX_CAPABILITY.limits)
    assert [block.text for block in output.blocks] == ["Choice"]

    unsupported = alternate.replace('Requires="w"', 'Requires="wps"')
    output = parse_docx(package(unsupported), DOCX_CAPABILITY.limits)
    assert [block.text for block in output.blocks] == ["Fallback"]


def test_alternate_content_without_supported_branch_or_fallback_reports_coverage():
    alternate = (
        '<w:p><mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        '<mc:Choice Requires="wps"><w:r><w:t>Unsupported</w:t></w:r></mc:Choice></mc:AlternateContent></w:p>'
    )
    output = parse_docx(package(alternate + paragraph("Visible")), DOCX_CAPABILITY.limits)
    assert [block.text for block in output.blocks] == ["Visible"]
    assert output.coverage.total is None
    assert output.coverage.warnings[0].feature == "alternate_content"


def test_formatting_property_tabs_do_not_become_text():
    body = (
        '<w:p><w:pPr><w:tabs><w:tab w:val="left" w:pos="720"/></w:tabs></w:pPr>'
        "<w:r><w:t>Budget</w:t><w:tab/><w:t>Next</w:t></w:r></w:p>"
    )
    output = parse_docx(package(body), DOCX_CAPABILITY.limits)
    assert [block.text for block in output.blocks] == ["Budget\tNext"]


def test_alternate_content_preserves_selected_branch_inside_table_cell():
    alternate = (
        '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        '<mc:Choice Requires="wps"><w:p><w:r><w:t>Choice</w:t></w:r></w:p></mc:Choice>'
        "<mc:Fallback><w:p><w:r><w:t>Fallback</w:t></w:r></w:p></mc:Fallback></mc:AlternateContent>"
    )
    table = "<w:tbl><w:tr><w:tc>" + paragraph("Visible") + alternate + "</w:tc></w:tr></w:tbl>"
    output = parse_docx(package(table), DOCX_CAPABILITY.limits)

    assert [block.text for block in output.blocks] == ["Visible\nFallback"]
    assert output.blocks[0].locator == TableLocator(table=0, rows=Span(start=0, end=1), columns=Span(start=0, end=1))
    assert output.coverage.covered == output.coverage.total == 1
    assert output.coverage.warnings == ()


def test_office_math_reports_anchored_coverage_gap():
    body = (
        "<w:p><w:r><w:t>Ratio = </w:t></w:r>"
        '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
        "<m:f><m:num><m:r><m:t>1</m:t></m:r></m:num><m:den><m:r><m:t>2</m:t></m:r></m:den></m:f>"
        "</m:oMath></w:p>"
    )
    output = parse_docx(package(body), DOCX_CAPABILITY.limits)

    assert [block.text for block in output.blocks] == ["Ratio = "]
    assert output.coverage.total is None
    assert len(output.coverage.warnings) == 1
    warning = output.coverage.warnings[0]
    assert warning.code == "unsupported_content"
    assert warning.feature == "office_math"
    assert warning.locator == ParagraphLocator(paragraph=0)
