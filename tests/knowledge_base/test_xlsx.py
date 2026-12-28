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

"""Observable XLSX content, coverage, and resource-limit behavior."""

from __future__ import annotations

import io
import sys
from pathlib import Path
from typing import cast
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

pytest.importorskip("defusedxml")

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.content import chunk_document
from pc_knowledge_base.parser_contract import ContentError, ParsedDocument, SheetLocator, Span, context_locator
from pc_knowledge_base.xlsx import ADAPTER, LIMITS, MAX_SHEETS, parse_workbook

from evaluation.knowledge_base.__main__ import score_parse
from evaluation.knowledge_base.fixtures import OFFICE, SCHEMAS, generate, office, relationships, xlsx

NS = f"{SCHEMAS}/spreadsheetml/2006/main"
CONTENT_TYPES_NS = f"{SCHEMAS}/package/2006/content-types"
XLSX_MAIN_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
PPTX_MAIN_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"


def _workbook(
    worksheets: list[str],
    *,
    hidden: set[int] | None = None,
    extra: dict[str, tuple[str, str | bytes]] | None = None,
    relations: list[tuple[str, str]] | None = None,
    date1904: bool = False,
) -> bytes:
    hidden = hidden or set()
    sheet_tags = "".join(
        f'<sheet name="Sheet {i + 1}" sheetId="{i + 1}" r:id="rId{i + 1}"'
        + (' state="hidden"' if i in hidden else "")
        + "/>"
        for i in range(len(worksheets))
    )
    properties = '<workbookPr date1904="1"/>' if date1904 else ""
    workbook = f'<workbook xmlns="{NS}" xmlns:r="{OFFICE}">{properties}<sheets>{sheet_tags}</sheets></workbook>'
    parts: dict[str, tuple[str, str | bytes]] = {
        "xl/workbook.xml": ("spreadsheetml.sheet.main", workbook),
        "xl/_rels/workbook.xml.rels": (
            "",
            relationships(
                [("worksheet", f"worksheets/sheet{i + 1}.xml") for i in range(len(worksheets))] + (relations or [])
            ),
        ),
    }
    parts.update({
        f"xl/worksheets/sheet{i + 1}.xml": ("spreadsheetml.worksheet", body) for i, body in enumerate(worksheets)
    })
    parts.update(extra or {})
    # The fixture writer forwards bodies to ZipFile.writestr, which also accepts bytes.
    return office(cast("dict[str, tuple[str, str]]", parts), "xl/workbook.xml")


def _sheet(rows: str, after: str = "") -> str:
    return f'<worksheet xmlns="{NS}" xmlns:r="{OFFICE}"><sheetData>{rows}</sheetData>{after}</worksheet>'


def _row(number: int, cells: str) -> str:
    return f'<row r="{number}">{cells}</row>'


def _cell(reference: str, value: str, *, kind: str = "inlineStr", style: int | None = None) -> str:
    style_attr = f' s="{style}"' if style is not None else ""
    body = f"<is><t>{value}</t></is>" if kind == "inlineStr" else f"<v>{value}</v>"
    return f'<c r="{reference}" t="{kind}"{style_attr}>{body}</c>'


def _span(sheet: int, row: int, column: int) -> SheetLocator:
    return SheetLocator(sheet=sheet, rows=Span(start=row, end=row + 1), columns=Span(start=column, end=column + 1))


def test_frozen_workbook_is_serializable_and_chunkable():
    files, expected = generate()
    assert files["stock.xlsx"] == xlsx()
    document = ADAPTER.parse_document(files["stock.xlsx"])
    assert score_parse({"stock.xlsx": document}, expected)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("Copper inventory", _span(0, 0, 0)),
        ("17", _span(0, 0, 1)),
    ]
    assert document.coverage.unit == "sheet"
    assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())
    assert ParsedDocument.model_validate_json(document.model_dump_json()) == document
    chunks = chunk_document(document, {"max_chars": 80, "overlap": 10})
    assert [chunk["text"] for chunk in chunks] == ["Copper inventory", "17"]
    assert [chunk["source_locator"] for chunk in chunks] == [
        block.locator.model_dump(mode="json") for block in document.blocks
    ]
    assert [context_locator(block.locator) for block in document.blocks] == [
        {"kind": "sheet", "sheet": 0, "rows": {"start": 0, "end": 1}, "columns": {"start": 0, "end": 1}},
        {"kind": "sheet", "sheet": 0, "rows": {"start": 0, "end": 1}, "columns": {"start": 1, "end": 2}},
    ]


def test_all_sheets_and_cell_types_keep_source_order_and_gaps():
    first = _sheet(
        _row(1, _cell("A1", "文字😀") + _cell("C1", "2", kind="s"))
        + _row(3, _cell("B3", "17", kind="n") + _cell("D3", "", kind="inlineStr") + _cell("E3", "1", kind="s"))
    )
    second = _sheet(_row(2, _cell("C2", "1", kind="b") + _cell("D2", "44562", kind="n", style=1)))
    strings = f'<sst xmlns="{NS}"><si><t>zero</t></si><si><r><t>rich</t></r><r><t> text</t></r><rPh><t>guide</t></rPh></si><si><t>共享</t></si></sst>'
    styles = f'<styleSheet xmlns="{NS}"><cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>'
    source = _workbook(
        [first, second],
        hidden={1},
        relations=[("sharedStrings", "sharedStrings.xml"), ("styles", "styles.xml")],
        extra={
            "xl/sharedStrings.xml": ("spreadsheetml.sharedStrings", strings),
            "xl/styles.xml": ("spreadsheetml.styles", styles),
        },
    )
    output, facts = parse_workbook(source)
    assert [(block.text, block.locator) for block in output.blocks] == [
        ("文字😀", _span(0, 0, 0)),
        ("共享", _span(0, 0, 2)),
        ("17", _span(0, 2, 1)),
        ("rich text", _span(0, 2, 4)),
        ("TRUE", _span(1, 1, 2)),
        ("2022-01-01", _span(1, 1, 3)),
    ]
    assert output.coverage.covered == output.coverage.total == 2
    assert facts.sheets == 2 and facts.rows == 3 and facts.cells == 7 and facts.columns == 5
    assert facts.extracted_chars == sum(len(block.text) for block in output.blocks)


@pytest.mark.parametrize(("omit_row", "omit_cell"), [(True, False), (False, True), (True, True)])
def test_missing_first_row_and_cell_references_keep_the_same_locators(omit_row: bool, omit_cell: bool):
    first = _cell("A1", "first")
    if omit_cell:
        first = first.replace(' r="A1"', "")
    row = _row(1, first + _cell("B1", "second"))
    if omit_row:
        row = row.replace(' r="1"', "")
    blocks = ADAPTER.parse_document(_workbook([_sheet(row)])).blocks
    assert [(block.text, block.locator) for block in blocks] == [
        ("first", _span(0, 0, 0)),
        ("second", _span(0, 0, 1)),
    ]


def test_missing_references_follow_explicit_positions_and_keep_limits():
    rows = (
        _row(1, _cell("C1", "explicit") + _cell("D1", "inferred").replace(' r="D1"', ""))
        + _row(3, _cell("B3", "gap"))
        + _row(4, _cell("A4", "next").replace(' r="A4"', "")).replace(' r="4"', "")
    )
    blocks = ADAPTER.parse_document(_workbook([_sheet(rows)])).blocks
    assert [(block.text, block.locator) for block in blocks] == [
        ("explicit", _span(0, 0, 2)),
        ("inferred", _span(0, 0, 3)),
        ("gap", _span(0, 2, 1)),
        ("next", _span(0, 3, 0)),
    ]
    row_limit = LIMITS.rows
    assert row_limit is not None
    with pytest.raises(ContentError, match="row limit"):
        ADAPTER.parse_document(_workbook([_sheet(_row(row_limit, "") + "<row/>")]))
    overflow_cells = _cell("AMJ1", "last") + _cell("A1", "overflow").replace(' r="A1"', "")
    with pytest.raises(ContentError, match="column limit"):
        ADAPTER.parse_document(_workbook([_sheet(_row(1, overflow_cells))]))
    duplicate_cells = _cell("B1", "first") + _cell("A1", "second") + _cell("A1", "again").replace(' r="A1"', "")
    with pytest.raises(ContentError, match="duplicate cell"):
        ADAPTER.parse_document(_workbook([_sheet(_row(1, duplicate_cells))]))


def test_package_part_names_match_ascii_case_and_reject_ambiguous_duplicates():
    worksheet = _sheet(_row(1, _cell("A1", "value")))
    source = _workbook([worksheet])
    renamed = io.BytesIO()
    with ZipFile(io.BytesIO(source)) as archive, ZipFile(renamed, "w", compression=ZIP_DEFLATED) as target:
        for info in archive.infolist():
            name = "xl/worksheets/Sheet1.XML" if info.filename == "xl/worksheets/sheet1.xml" else info.filename
            target.writestr(name, archive.read(info))
    assert [(block.text, block.locator) for block in ADAPTER.parse_document(renamed.getvalue()).blocks] == [
        ("value", _span(0, 0, 0))
    ]
    with pytest.raises(ContentError, match="duplicate ZIP members"):
        ADAPTER.parse_document(
            _workbook([worksheet], extra={"xl/worksheets/Sheet1.XML": ("spreadsheetml.worksheet", worksheet)})
        )


def test_empty_extension_list_preserves_full_coverage():
    worksheet = _row(1, _cell("A1", "value"))
    empty = ADAPTER.parse_document(_workbook([_sheet(worksheet, "<extLst/>")]))
    assert [(block.text, block.locator) for block in empty.blocks] == [("value", _span(0, 0, 0))]
    assert (empty.coverage.covered, empty.coverage.total, empty.coverage.warnings) == (1, 1, ())

    populated = ADAPTER.parse_document(_workbook([_sheet(worksheet, '<extLst><ext uri="unsupported"/></extLst>')]))
    assert (populated.coverage.covered, populated.coverage.total) == (0, 1)
    assert [warning.feature for warning in populated.coverage.warnings] == ["extLst"]


def test_formula_cache_and_drawing_gaps_are_reported_at_cells():
    drawing = (
        f'<xdr:wsDr xmlns:xdr="{SCHEMAS}/drawingml/2006/spreadsheetDrawing">'
        "<xdr:oneCellAnchor><xdr:from><xdr:col>3</xdr:col><xdr:row>4</xdr:row></xdr:from>"
        "<xdr:pic/></xdr:oneCellAnchor></xdr:wsDr>"
    )
    cells = '<c r="A1"><f>1+1</f><v>2</v></c><c r="B1"><f>1+2</f><v></v></c>'
    source = _workbook(
        [_sheet(_row(1, cells), '<drawing r:id="rId1"/>')],
        extra={
            "xl/worksheets/_rels/sheet1.xml.rels": ("", relationships([("drawing", "../drawings/drawing1.xml")])),
            "xl/drawings/drawing1.xml": ("drawing", drawing),
            "xl/vbaProject.bin": ("", b"synthetic macro bytes; never executed"),
        },
    )
    output, _ = parse_workbook(source)
    assert [(block.text, block.locator) for block in output.blocks] == [("2", _span(0, 0, 0))]
    assert output.coverage.covered == 0 and output.coverage.total == 1
    assert [(warning.feature, warning.locator) for warning in output.coverage.warnings] == [
        ("formula_not_recalculated", _span(0, 0, 0)),
        ("formula_without_cache", _span(0, 0, 1)),
        ("image", _span(0, 4, 3)),
        ("macro", None),
    ]


def test_chart_and_1904_date_styles_are_reported_and_read():
    chart = (
        f'<xdr:wsDr xmlns:xdr="{SCHEMAS}/drawingml/2006/spreadsheetDrawing" '
        f'xmlns:c="{SCHEMAS}/drawingml/2006/chart">'
        "<xdr:oneCellAnchor><xdr:from><xdr:col>2</xdr:col><xdr:row>3</xdr:row></xdr:from>"
        "<xdr:graphicFrame><c:chart/></xdr:graphicFrame></xdr:oneCellAnchor></xdr:wsDr>"
    )
    styles = (
        f'<styleSheet xmlns="{NS}"><numFmts><numFmt numFmtId="164" formatCode="yyyy-mm-dd"/>'
        '</numFmts><cellXfs><xf numFmtId="164"/></cellXfs></styleSheet>'
    )
    source = _workbook(
        [_sheet(_row(1, _cell("A1", "1", kind="n", style=0)), '<drawing r:id="rId1"/>')],
        date1904=True,
        relations=[("styles", "styles.xml")],
        extra={
            "xl/styles.xml": ("spreadsheetml.styles", styles),
            "xl/worksheets/_rels/sheet1.xml.rels": ("", relationships([("drawing", "../drawings/chart.xml")])),
            "xl/drawings/chart.xml": ("drawing", chart),
        },
    )
    output, _ = parse_workbook(source)
    assert output.blocks[0].text == "1904-01-02"
    assert [(warning.feature, warning.locator) for warning in output.coverage.warnings] == [("chart", _span(0, 3, 2))]


def test_builtin_time_and_datetime_styles_preserve_stored_time():
    formats = (14, 18, 19, 20, 21, 22)
    styles = (
        f'<styleSheet xmlns="{NS}"><cellXfs>'
        + "".join(f'<xf numFmtId="{number}"/>' for number in formats)
        + "</cellXfs></styleSheet>"
    )
    time_serial = "0.5242592592592593"
    datetime_serial = "46359.52425925926"
    cells = "".join(
        _cell(f"{column}1", datetime_serial if index in {0, 5} else time_serial, kind="n", style=index)
        for index, column in enumerate("ABCDEF")
    )
    source = _workbook(
        [_sheet(_row(1, cells))],
        relations=[("styles", "styles.xml")],
        extra={"xl/styles.xml": ("spreadsheetml.styles", styles)},
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("2026-12-03", _span(0, 0, 0)),
        ("12:34:56", _span(0, 0, 1)),
        ("12:34:56", _span(0, 0, 2)),
        ("12:34:56", _span(0, 0, 3)),
        ("12:34:56", _span(0, 0, 4)),
        ("2026-12-03 12:34:56", _span(0, 0, 5)),
    ]
    assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())


def test_builtin_time_formats_32_and_33_preserve_noon():
    styles = f'<styleSheet xmlns="{NS}"><cellXfs><xf numFmtId="21"/><xf numFmtId="32"/><xf numFmtId="33"/></cellXfs></styleSheet>'
    cells = "".join(_cell(f"{column}1", "0.5", kind="n", style=index) for index, column in enumerate("ABC"))
    source = _workbook(
        [_sheet(_row(1, cells))],
        relations=[("styles", "styles.xml")],
        extra={"xl/styles.xml": ("spreadsheetml.styles", styles)},
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("12:00:00", _span(0, 0, 0)),
        ("12:00:00", _span(0, 0, 1)),
        ("12:00:00", _span(0, 0, 2)),
    ]
    assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())


@pytest.mark.parametrize("format_id", (34, 35, 52, 53, 55, 56))
def test_locale_dependent_builtin_format_without_definition_preserves_number(format_id: int):
    styles = f'<styleSheet xmlns="{NS}"><cellXfs><xf numFmtId="{format_id}"/></cellXfs></styleSheet>'
    source = _workbook(
        [_sheet(_row(1, _cell("A1", "0.5", kind="n", style=0)))],
        relations=[("styles", "styles.xml")],
        extra={"xl/styles.xml": ("spreadsheetml.styles", styles)},
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [("0.5", _span(0, 0, 0))]
    assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())


@pytest.mark.parametrize(
    ("format_code", "expected"),
    (
        ("[$-804]h:mm", "12:00:00"),
        ("[$-404]h:mm", "12:00:00"),
        ("[$-412]yyyy/mm/dd", "1899-12-31"),
    ),
)
def test_locale_dependent_format_55_uses_explicit_format_code(format_code: str, expected: str):
    styles = (
        f'<styleSheet xmlns="{NS}"><numFmts><numFmt numFmtId="55" formatCode="{format_code}"/>'
        '</numFmts><cellXfs><xf numFmtId="55"/></cellXfs></styleSheet>'
    )
    source = _workbook(
        [_sheet(_row(1, _cell("A1", "0.5", kind="n", style=0)))],
        relations=[("styles", "styles.xml")],
        extra={"xl/styles.xml": ("spreadsheetml.styles", styles)},
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [(expected, _span(0, 0, 0))]
    assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())


def test_custom_month_tokens_keep_calendar_date_alongside_clock_time():
    formats = ("mmm h:mm", "m h:mm", "h:mm", "mm:ss", "h:mm AM/PM")
    styles = (
        f'<styleSheet xmlns="{NS}"><numFmts>'
        + "".join(f'<numFmt numFmtId="{164 + index}" formatCode="{code}"/>' for index, code in enumerate(formats))
        + "</numFmts><cellXfs>"
        + "".join(f'<xf numFmtId="{164 + index}"/>' for index in range(len(formats)))
        + "</cellXfs></styleSheet>"
    )
    cells = "".join(_cell(f"{column}1", "46359.5", kind="n", style=index) for index, column in enumerate("ABCDE"))
    source = _workbook(
        [_sheet(_row(1, cells))],
        relations=[("styles", "styles.xml")],
        extra={"xl/styles.xml": ("spreadsheetml.styles", styles)},
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("2026-12-03 12:00:00", _span(0, 0, 0)),
        ("2026-12-03 12:00:00", _span(0, 0, 1)),
        ("12:00:00", _span(0, 0, 2)),
        ("12:00:00", _span(0, 0, 3)),
        ("12:00:00", _span(0, 0, 4)),
    ]
    assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())


def test_clock_time_accepts_serial_60_while_dates_still_reject_it():
    cells = _cell("A1", "60.5", kind="n", style=0)
    time_styles = f'<styleSheet xmlns="{NS}"><cellXfs><xf numFmtId="21"/></cellXfs></styleSheet>'
    document = ADAPTER.parse_document(
        _workbook(
            [_sheet(_row(1, cells))],
            relations=[("styles", "styles.xml")],
            extra={"xl/styles.xml": ("spreadsheetml.styles", time_styles)},
        )
    )
    assert [(block.text, block.locator) for block in document.blocks] == [("12:00:00", _span(0, 0, 0))]
    assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())
    for format_id in (14, 22):
        date_styles = f'<styleSheet xmlns="{NS}"><cellXfs><xf numFmtId="{format_id}"/></cellXfs></styleSheet>'
        source = _workbook(
            [_sheet(_row(1, cells))],
            relations=[("styles", "styles.xml")],
            extra={"xl/styles.xml": ("spreadsheetml.styles", date_styles)},
        )
        with pytest.raises(ContentError, match="invalid date value"):
            ADAPTER.parse_document(source)


def test_wall_clock_times_round_fractional_microseconds_and_carry():
    styles = f'<styleSheet xmlns="{NS}"><cellXfs><xf numFmtId="21"/><xf numFmtId="22"/></cellXfs></styleSheet>'
    cells = (
        _cell("A1", "0.3333333333333333", kind="n", style=0)
        + _cell("B1", "46359.3333333333333333", kind="n", style=1)
        + _cell("C1", "46359.9999999999999999", kind="n", style=1)
    )
    source = _workbook(
        [_sheet(_row(1, cells))],
        relations=[("styles", "styles.xml")],
        extra={"xl/styles.xml": ("spreadsheetml.styles", styles)},
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("08:00:00", _span(0, 0, 0)),
        ("2026-12-03 08:00:00", _span(0, 0, 1)),
        ("2026-12-04 00:00:00", _span(0, 0, 2)),
    ]
    assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())


def test_workbook_content_type_accepts_ascii_case_and_override_precedence():
    worksheet = _sheet(_row(1, _cell("A1", "value")))
    declarations = [
        f'<Default Extension="XML" ContentType="{PPTX_MAIN_TYPE}"/>'
        f'<Override PartName="/XL/WORKBOOK.XML" ContentType="{XLSX_MAIN_TYPE.upper()}"/>',
        f'<Default Extension="XML" ContentType="{XLSX_MAIN_TYPE}"/>',
    ]
    for declaration in declarations:
        content_types = f'<Types xmlns="{CONTENT_TYPES_NS}">{declaration}</Types>'
        source = _workbook([worksheet], extra={"[Content_Types].xml": ("", content_types)})
        document = ADAPTER.parse_document(source)
        assert [(block.text, block.locator) for block in document.blocks] == [("value", _span(0, 0, 0))]
        assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())


@pytest.mark.parametrize(
    "declarations",
    [
        f'<Override PartName="/xl/workbook.xml" ContentType="{PPTX_MAIN_TYPE}"/>',
        f'<Default Extension="xml" ContentType="{XLSX_MAIN_TYPE}"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{PPTX_MAIN_TYPE}"/>',
        f'<Override PartName="/xl/workbook.xml" ContentType="{XLSX_MAIN_TYPE}"/>'
        f'<Override PartName="/XL/WORKBOOK.XML" ContentType="{XLSX_MAIN_TYPE}"/>',
        f'<Default Extension="xml" ContentType="{XLSX_MAIN_TYPE}"/>'
        f'<Default Extension="XML" ContentType="{XLSX_MAIN_TYPE}"/>',
        '<Override PartName="/xl/other.xml" ContentType="application/xml"/>',
        "",
    ],
)
def test_workbook_content_type_rejects_wrong_or_ambiguous_declarations(declarations: str):
    content_types = f'<Types xmlns="{CONTENT_TYPES_NS}">{declarations}</Types>'
    source = _workbook(
        [_sheet(_row(1, _cell("A1", "value")))],
        extra={"[Content_Types].xml": ("", content_types)},
    )
    with pytest.raises(ContentError, match="content type"):
        ADAPTER.parse_document(source)


def test_workbook_requires_content_types_manifest():
    source = _workbook([_sheet(_row(1, _cell("A1", "value")))])
    missing = io.BytesIO()
    with ZipFile(io.BytesIO(source)) as archive, ZipFile(missing, "w", compression=ZIP_DEFLATED) as target:
        for info in archive.infolist():
            if info.filename != "[Content_Types].xml":
                target.writestr(info.filename, archive.read(info))
    with pytest.raises(ContentError, match="required package part"):
        ADAPTER.parse_document(missing.getvalue())


def test_elapsed_duration_formats_preserve_whole_days():
    styles = (
        f'<styleSheet xmlns="{NS}"><numFmts><numFmt numFmtId="164" formatCode="[h]:mm:ss"/>'
        '<numFmt numFmtId="165" formatCode="mm:ss"/><numFmt numFmtId="166" formatCode="mmss.0"/>'
        '</numFmts><cellXfs><xf numFmtId="45"/><xf numFmtId="46"/><xf numFmtId="47"/>'
        '<xf numFmtId="164"/><xf numFmtId="21"/><xf numFmtId="165"/><xf numFmtId="166"/>'
        "</cellXfs></styleSheet>"
    )
    cells = "".join(_cell(f"{column}1", "1.5", kind="n", style=index) for index, column in enumerate("ABCDEFG"))
    source = _workbook(
        [_sheet(_row(1, cells))],
        relations=[("styles", "styles.xml")],
        extra={"xl/styles.xml": ("spreadsheetml.styles", styles)},
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("12:00:00", _span(0, 0, 0)),
        ("36:00:00", _span(0, 0, 1)),
        ("12:00:00", _span(0, 0, 2)),
        ("36:00:00", _span(0, 0, 3)),
        ("12:00:00", _span(0, 0, 4)),
        ("12:00:00", _span(0, 0, 5)),
        ("12:00:00", _span(0, 0, 6)),
    ]
    assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())


def test_1904_workbook_preserves_signed_elapsed_durations_and_other_cells():
    styles = (
        f'<styleSheet xmlns="{NS}"><numFmts><numFmt numFmtId="164" formatCode="[h]:mm:ss"/>'
        '</numFmts><cellXfs><xf numFmtId="46"/><xf numFmtId="164"/></cellXfs></styleSheet>'
    )
    cells = (
        _cell("A1", "-0.5", kind="n", style=0) + _cell("B1", "-1.5", kind="n", style=1) + _cell("C1", "Other content")
    )
    sheet = _sheet(_row(1, cells))
    document = ADAPTER.parse_document(
        _workbook(
            [sheet],
            date1904=True,
            relations=[("styles", "styles.xml")],
            extra={"xl/styles.xml": ("spreadsheetml.styles", styles)},
        )
    )
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("-12:00:00", _span(0, 0, 0)),
        ("-36:00:00", _span(0, 0, 1)),
        ("Other content", _span(0, 0, 2)),
    ]
    assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())
    with pytest.raises(ContentError, match="invalid date value"):
        ADAPTER.parse_document(
            _workbook(
                [sheet],
                relations=[("styles", "styles.xml")],
                extra={"xl/styles.xml": ("spreadsheetml.styles", styles)},
            )
        )


@pytest.mark.parametrize("format_id", [21, 164])
def test_1904_negative_clock_formula_cache_keeps_raw_number_and_other_cells(format_id: int):
    styles = (
        f'<styleSheet xmlns="{NS}"><numFmts><numFmt numFmtId="164" formatCode="hh:mm:ss"/>'
        f'</numFmts><cellXfs><xf numFmtId="0"/><xf numFmtId="{format_id}"/></cellXfs></styleSheet>'
    )
    cells = (
        _cell("A2", "0.25", kind="n")
        + _cell("B2", "0.75", kind="n")
        + '<c r="C2" t="n" s="1"><f>A2-B2</f><v>-0.5</v></c>'
    )
    source = _workbook(
        [_sheet(_row(2, cells))],
        date1904=True,
        relations=[("styles", "styles.xml")],
        extra={"xl/styles.xml": ("spreadsheetml.styles", styles)},
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("0.25", _span(0, 1, 0)),
        ("0.75", _span(0, 1, 1)),
        ("-0.5", _span(0, 1, 2)),
    ]
    assert [(warning.feature, warning.locator) for warning in document.coverage.warnings] == [
        ("formula_not_recalculated", _span(0, 1, 2))
    ]


def test_mixed_conditional_number_format_preserves_numeric_values():
    styles = (
        f'<styleSheet xmlns="{NS}"><numFmts><numFmt numFmtId="164" formatCode="[>=1]0.00;hh:mm"/>'
        '</numFmts><cellXfs><xf numFmtId="164"/></cellXfs></styleSheet>'
    )
    cells = "".join(
        _cell(f"{column}1", value, kind="n", style=0) for column, value in zip("ABC", ("42", "43", "0.5"), strict=True)
    )
    source = _workbook(
        [_sheet(_row(1, cells))],
        relations=[("styles", "styles.xml")],
        extra={"xl/styles.xml": ("spreadsheetml.styles", styles)},
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("42", _span(0, 0, 0)),
        ("43", _span(0, 0, 1)),
        ("0.5", _span(0, 0, 2)),
    ]
    assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())


def test_excel_text_escapes_decode_once_in_shared_and_inline_strings():
    strings = f'<sst xmlns="{NS}"><si><t>A_x000D_B</t></si><si><t>Literal _x005F_x0041_</t></si></sst>'
    cells = (
        _cell("A1", "0", kind="s")
        + _cell("B1", "1", kind="s")
        + _cell("C1", "A_x000D_B")
        + _cell("D1", "Literal _x005F_x0041_")
        + _cell("E1", "_xD83D__xDE00_")
    )
    source = _workbook(
        [_sheet(_row(1, cells))],
        relations=[("sharedStrings", "sharedStrings.xml")],
        extra={"xl/sharedStrings.xml": ("spreadsheetml.sharedStrings", strings)},
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("A\rB", _span(0, 0, 0)),
        ("Literal _x0041_", _span(0, 0, 1)),
        ("A\rB", _span(0, 0, 2)),
        ("Literal _x0041_", _span(0, 0, 3)),
        ("😀", _span(0, 0, 4)),
    ]
    assert (document.coverage.covered, document.coverage.total, document.coverage.warnings) == (1, 1, ())


def test_excel_text_escapes_decode_once_in_cached_formula_strings():
    cells = (
        '<c r="A1" t="str"><f>formula</f><v>A_x000D_B</v></c>'
        + _cell("B1", "A_x000D_B")
        + '<c r="C1" t="str"><f>formula</f><v>Literal _x005F_x0041_</v></c>'
        + _cell("D1", "Literal _x005F_x0041_")
    )
    document = ADAPTER.parse_document(_workbook([_sheet(_row(1, cells))]))
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("A\rB", _span(0, 0, 0)),
        ("A\rB", _span(0, 0, 1)),
        ("Literal _x0041_", _span(0, 0, 2)),
        ("Literal _x0041_", _span(0, 0, 3)),
    ]
    assert (document.coverage.covered, document.coverage.total) == (0, 1)
    assert [warning.feature for warning in document.coverage.warnings] == [
        "formula_not_recalculated",
        "formula_not_recalculated",
    ]


def test_background_image_reduces_coverage_only_for_its_worksheet():
    first = _sheet(_row(1, _cell("A1", "Title")), '<picture r:id="rId1"/>')
    second = _sheet(_row(1, _cell("A1", "Other")))
    source = _workbook(
        [first, second],
        extra={
            "xl/worksheets/_rels/sheet1.xml.rels": ("", relationships([("image", "../media/background.png")])),
            "xl/media/background.png": ("", b"PNG image bytes are not decoded by this parser"),
        },
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("Title", _span(0, 0, 0)),
        ("Other", _span(1, 0, 0)),
    ]
    assert (document.coverage.covered, document.coverage.total) == (1, 2)
    assert [(warning.code, warning.feature) for warning in document.coverage.warnings] == [
        ("unsupported_content", "image")
    ]


def test_header_image_reduces_coverage_only_for_its_worksheet():
    first = _sheet(_row(1, _cell("A1", "Title")))
    second = _sheet(_row(1, _cell("A1", "Other")), '<legacyDrawingHF r:id="rId1"/>')
    source = _workbook(
        [first, second],
        extra={
            "xl/worksheets/_rels/sheet2.xml.rels": ("", relationships([("vmlDrawing", "../drawings/header.vml")])),
            "xl/drawings/header.vml": ("", "<xml/>"),
            "xl/media/header.png": ("", b"PNG image bytes are not decoded by this parser"),
        },
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("Title", _span(0, 0, 0)),
        ("Other", _span(1, 0, 0)),
    ]
    assert (document.coverage.covered, document.coverage.total) == (1, 2)
    assert [(warning.code, warning.feature) for warning in document.coverage.warnings] == [
        ("unsupported_content", "image")
    ]


@pytest.mark.parametrize("path", ("externalReferences/externalReference1.xml", "externalLinks/externalLink1.xml"))
def test_external_link_relationship_emits_warning_at_any_valid_part_path(path: str):
    workbook = (
        f'<workbook xmlns="{NS}" xmlns:r="{OFFICE}"><sheets>'
        '<sheet name="Sheet 1" sheetId="1" r:id="rId1"/></sheets>'
        '<externalReferences><externalReference r:id="rId2"/></externalReferences></workbook>'
    )
    external_link = f'<externalLink xmlns="{NS}" xmlns:r="{OFFICE}"><externalBook r:id="rId1"/></externalLink>'
    external_relation = (
        f'<Relationships xmlns="{SCHEMAS}/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{OFFICE}/externalLinkPath"'
        ' Target="https://example.test/linked.xlsx" TargetMode="External"/></Relationships>'
    )
    directory, filename = path.rsplit("/", 1)
    source = _workbook(
        [_sheet(_row(1, _cell("A1", "Local value")))],
        relations=[("externalLink", path)],
        extra={
            "xl/workbook.xml": ("spreadsheetml.sheet.main", workbook),
            f"xl/{path}": ("spreadsheetml.externalLink", external_link),
            f"xl/{directory}/_rels/{filename}.rels": ("", external_relation),
        },
    )
    document = ADAPTER.parse_document(source)
    assert [(block.text, block.locator) for block in document.blocks] == [("Local value", _span(0, 0, 0))]
    assert (document.coverage.covered, document.coverage.total) == (1, 1)
    assert [(warning.code, warning.feature) for warning in document.coverage.warnings] == [
        ("unsupported_content", "external_link")
    ]


def test_empty_or_unreadable_workbook_fails_deterministically():
    with pytest.raises(ContentError, match="no usable cell content"):
        ADAPTER.parse_document(_workbook([_sheet(_row(1, '<c r="A1"><f>1+1</f></c>'))]))
    with pytest.raises(ContentError, match="invalid or unreadable"):
        ADAPTER.parse_document(b"not a ZIP archive")
    with pytest.raises(ContentError, match="duplicate cell"):
        ADAPTER.parse_document(_workbook([_sheet(_row(1, _cell("A1", "one") + _cell("A1", "two")))]))


@pytest.mark.parametrize("part", ["xl/workbook.xml", "xl/worksheets/sheet1.xml"])
@pytest.mark.parametrize("encoding", ["GBK", "Shift_JIS", "unknown-xlsx-encoding"])
def test_unsupported_multibyte_xml_encoding_is_content_error(part: str, encoding: str):
    worksheet = _sheet(_row(1, _cell("A1", "readable")))
    workbook = (
        f'<workbook xmlns="{NS}" xmlns:r="{OFFICE}"><sheets>'
        '<sheet name="Sheet 1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    body = workbook if part == "xl/workbook.xml" else worksheet
    source = _workbook(
        [worksheet],
        extra={
            part: (
                "spreadsheetml.sheet.main" if part.endswith("workbook.xml") else "spreadsheetml.worksheet",
                f'<?xml version="1.0" encoding="{encoding}"?>{body}',
            )
        },
    )
    with pytest.raises(ContentError, match=r"XML.*encoding"):
        ADAPTER.parse_document(source)


def test_corrupt_unused_zip_member_is_rejected():
    source = _workbook(
        [_sheet(_row(1, _cell("A1", "readable")))],
        extra={"xl/theme/theme1.xml": ("spreadsheetml.theme", "<theme>unused</theme>")},
    )
    output, facts = parse_workbook(source)
    assert output.blocks[0].text == "readable"
    assert facts.expanded_bytes < facts.read_bytes <= 2 * facts.expanded_bytes
    package = bytearray(source)
    with ZipFile(io.BytesIO(source)) as archive:
        info = archive.getinfo("xl/theme/theme1.xml")
        header = info.header_offset
        name_length = int.from_bytes(package[header + 26 : header + 28], "little")
        extra_length = int.from_bytes(package[header + 28 : header + 30], "little")
        package[header + 30 + name_length + extra_length] ^= 1
    with pytest.raises(ContentError, match="invalid or unreadable"):
        ADAPTER.parse_document(bytes(package))


def test_encrypted_zip_flag_fails_before_extraction():
    package = bytearray(xlsx())
    central = package.find(b"PK\x01\x02")
    assert central > 0
    package[central + 8] |= 1
    with pytest.raises(ContentError, match="Encrypted XLSX"):
        ADAPTER.parse_document(bytes(package))


def test_untrusted_xml_and_package_paths_fail():
    entity = '<!DOCTYPE worksheet [<!ENTITY boom "expanded">]>' + _sheet(_row(1, _cell("A1", "x"))).replace(
        "<t>x</t>", "<t>&boom;</t>"
    )
    with pytest.raises(ContentError, match="invalid or unreadable"):
        ADAPTER.parse_document(_workbook([entity]))
    with pytest.raises(ContentError, match="invalid package path"):
        ADAPTER.parse_document(
            _workbook([_sheet(_row(1, _cell("A1", "x")))], extra={"../outside.bin": ("", b"ignored")})
        )


def test_warning_overflow_is_bounded_and_explicit():
    # Keep the source positions explicit; no formula is evaluated by the parser.
    rows = "".join(_row(row, f'<c r="A{row}"><f>1+1</f><v>2</v></c>') for row in range(1, 71))
    output, _ = parse_workbook(_workbook([_sheet(rows)]))
    assert len(output.blocks) == 70
    assert len(output.coverage.warnings) == 64
    assert output.coverage.warnings[-1].feature == "additional_unsupported_content_7"


def test_source_coordinate_and_sheet_boundaries():
    row_limit = LIMITS.rows
    assert row_limit is not None
    valid = _workbook([_sheet(_row(row_limit, _cell(f"A{row_limit}", "last")))])
    locator = ADAPTER.parse_document(valid).blocks[0].locator
    assert isinstance(locator, SheetLocator)
    assert locator.rows.end == row_limit
    invalid = _workbook([_sheet(_row(row_limit + 1, _cell(f"A{row_limit + 1}", "too far")))])
    with pytest.raises(ContentError, match="row limit"):
        ADAPTER.parse_document(invalid)
    assert parse_workbook(_workbook([_sheet(_row(1, _cell("AMJ1", "last")))]))[1].columns == LIMITS.columns
    with pytest.raises(ContentError, match="column limit"):
        ADAPTER.parse_document(_workbook([_sheet(_row(1, _cell("AMK1", "too far")))]))
    sheets = [_sheet(_row(1, _cell("A1", "text")))] + [_sheet("")] * (MAX_SHEETS - 1)
    assert parse_workbook(_workbook(sheets))[1].sheets == MAX_SHEETS
    with pytest.raises(ContentError, match="sheet limit"):
        ADAPTER.parse_document(_workbook([*sheets, _sheet("")]))


def test_declared_grid_and_malformed_stored_values_fail():
    declared = _sheet(_row(1, _cell("A1", "x")))
    declared = declared.replace("<sheetData>", '<dimension ref="A1:AMK1"/><sheetData>')
    with pytest.raises(ContentError, match="column limit"):
        ADAPTER.parse_document(_workbook([declared]))
    columns = _sheet(_row(1, _cell("A1", "x"))).replace(
        "<sheetData>", '<cols><col min="1" max="1025"/></cols><sheetData>'
    )
    with pytest.raises(ContentError, match="column limit"):
        ADAPTER.parse_document(_workbook([columns]))
    with pytest.raises(ContentError, match="invalid numeric value"):
        ADAPTER.parse_document(_workbook([_sheet(_row(1, _cell("A1", "not a number", kind="n")))]))
    with pytest.raises(ContentError, match="invalid shared string index"):
        ADAPTER.parse_document(_workbook([_sheet(_row(1, _cell("A1", "0", kind="s")))]))


@pytest.mark.parametrize(
    ("format_id", "value", "date1904"),
    ((14, "1e100000000", False), (46, "-1e100000000", True)),
)
def test_huge_temporal_serial_is_a_content_error(format_id: int, value: str, date1904: bool):
    styles = f'<styleSheet xmlns="{NS}"><cellXfs><xf numFmtId="{format_id}"/></cellXfs></styleSheet>'
    source = _workbook(
        [_sheet(_row(1, _cell("A1", value, kind="n", style=0)))],
        relations=[("styles", "styles.xml")],
        extra={"xl/styles.xml": ("spreadsheetml.styles", styles)},
        date1904=date1904,
    )
    with pytest.raises(ContentError, match="invalid date value"):
        ADAPTER.parse_document(source)


def test_actual_cell_and_character_limits():
    cell_limit, char_limit = LIMITS.cells, LIMITS.extracted_chars
    assert cell_limit is not None and char_limit is not None
    cells = "".join(_row(row, f'<c r="A{row}"/>') for row in range(2, cell_limit + 1))
    valid = _workbook([_sheet(_row(1, _cell("A1", "x")) + cells)])
    assert parse_workbook(valid)[1].cells == cell_limit
    invalid = _workbook([
        _sheet(_row(1, _cell("A1", "x")) + cells + _row(cell_limit + 1, f'<c r="A{cell_limit + 1}"/>'))
    ])
    with pytest.raises(ContentError, match="cell limit"):
        ADAPTER.parse_document(invalid)
    valid_text = "x" * char_limit
    assert parse_workbook(_workbook([_sheet(_row(1, _cell("A1", valid_text)))]))[1].extracted_chars == len(valid_text)
    with pytest.raises(ContentError, match="character limit"):
        ADAPTER.parse_document(_workbook([_sheet(_row(1, _cell("A1", valid_text + "x")))]))


def test_actual_input_and_expanded_byte_limits():
    expanded_limit = LIMITS.expanded_bytes
    assert expanded_limit is not None
    base = _workbook([_sheet(_row(1, _cell("A1", "x")))], extra={"xl/unused.bin": ("", b"")})
    exact = _workbook(
        [_sheet(_row(1, _cell("A1", "x")))],
        extra={"xl/unused.bin": ("", b"x" * (LIMITS.input_bytes - len(base)))},
    )
    assert len(exact) == LIMITS.input_bytes
    assert ADAPTER.parse_document(exact).blocks[0].text == "x"
    with pytest.raises(ContentError, match="16 MiB"):
        ADAPTER.parse_document(exact + b"x")

    source = _workbook([_sheet(_row(1, _cell("A1", "x")))])
    with ZipFile(io.BytesIO(source)) as archive:
        expanded = sum(info.file_size for info in archive.infolist())

    def package_with_filler(size: int) -> bytes:
        result = io.BytesIO()
        with ZipFile(io.BytesIO(source)) as original, ZipFile(result, "w", compression=ZIP_DEFLATED) as target:
            for info in original.infolist():
                target.writestr(info.filename, original.read(info))
            target.writestr("xl/unused.bin", b"x" * size)
        return result.getvalue()

    exact_expanded = package_with_filler(expanded_limit - expanded)
    assert parse_workbook(exact_expanded)[1].expanded_bytes == expanded_limit
    with pytest.raises(ContentError, match="expanded byte limit"):
        ADAPTER.parse_document(package_with_filler(expanded_limit - expanded + 1))


def test_low_counting_limits_use_the_same_parser_path():
    data = _workbook([_sheet(_row(1, _cell("A1", "one") + _cell("B1", "two")))])
    with pytest.raises(ContentError, match="cell limit"):
        parse_workbook(data, LIMITS.model_copy(update={"cells": 1}))
