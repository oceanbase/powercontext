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

"""Bounded XLSX cell extraction for the knowledge-base parser contract."""

from __future__ import annotations

import io
import posixpath
import re
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from importlib.metadata import version
from xml.etree.ElementTree import ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, LargeZipFile, ZipFile, ZipInfo

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring, iterparse

from pc_knowledge_base.models import identity
from pc_knowledge_base.parser_contract import (
    ContentError,
    Coverage,
    FormatCapability,
    ParsedBlock,
    ParserAdapter,
    ParserOutput,
    ParserProfile,
    ParseWarning,
    ResourceLimits,
    SheetLocator,
    Span,
)

SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
CONTENT_TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"
DRAWING = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"
MIME_TCHAR = r"[a-z0-9!#$%&'*+.^_`{|}~-]"
WORKBOOK_CONTENT_TYPE = re.compile(
    r"application/vnd\.openxmlformats-officedocument\.spreadsheetml\.sheet\.main\+xml"
    rf'(?:[ \t]*;[ \t]*charset=(?:{MIME_TCHAR}+|"(?:\\?{MIME_TCHAR})+"))?',
    re.IGNORECASE | re.ASCII,
)

# These limits apply to one workbook. Rows and columns bound source coordinates as well
# as the number of row elements; cells count all declared cells, including empty ones.
LIMITS = ResourceLimits(
    input_bytes=16 * 1024 * 1024,
    expanded_bytes=32 * 1024 * 1024,
    rows=65_536,
    columns=1_024,
    cells=20_000,
    extracted_chars=2_000_000,
)
MAX_SHEETS = 128
MAX_MEMBERS = 2_048
MAX_XML_DEPTH = 64
MAX_METADATA_BYTES = 2 * 1024 * 1024
MAX_SHARED_STRINGS = 50_000
MAX_WARNINGS = 64
ASCII_LOWERCASE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
CAPABILITY = FormatCapability(format="xlsx", extensions=(".xlsx",), limits=LIMITS)


@dataclass(frozen=True)
class XlsxFacts:
    """Exact counts for the inspected package and declared worksheet coordinates."""

    input_bytes: int
    expanded_bytes: int
    read_bytes: int
    members: int
    sheets: int
    rows: int
    columns: int
    cells: int
    extracted_chars: int


@dataclass
class _Counts:
    read_bytes: int = 0
    rows: int = 0
    columns: int = 0
    cells: int = 0
    extracted_chars: int = 0


class _BudgetedStream:
    def __init__(self, stream, counts: _Counts, limit: int):
        self.stream = stream
        self.counts = counts
        self.limit = limit

    def read(self, size: int = -1) -> bytes:
        # ElementTree reads in chunks; also cap a caller that asks for the whole part.
        data = self.stream.read(min(size, 65_536) if size >= 0 else 65_536)
        self.counts.read_bytes += len(data)
        if self.counts.read_bytes > self.limit:
            raise ContentError("XLSX exceeds the expanded byte limit")  # noqa: TRY003
        return data


class _Warnings:
    def __init__(self):
        self.items: list[ParseWarning] = []
        self.partial_sheets: set[int] = set()
        self.omitted = 0

    def add(self, feature: str, locator: SheetLocator | None = None, *, sheet: int | None = None) -> None:
        if sheet is not None:
            self.partial_sheets.add(sheet)
        if len(self.items) < MAX_WARNINGS - 1:
            self.items.append(ParseWarning(code="unsupported_content", feature=feature, locator=locator))
        else:
            self.omitted += 1

    def result(self) -> tuple[ParseWarning, ...]:
        if self.omitted:
            return (
                *self.items,
                ParseWarning(code="coverage_unknown", feature=f"additional_unsupported_content_{self.omitted}"),
            )
        return tuple(self.items)


def profile() -> ParserProfile:
    return ParserProfile(
        parser="xlsx-xml",
        version="1",
        config_digest=identity(
            "xlsx-cached-values-v1",
            version("defusedxml"),
            LIMITS.model_dump(mode="json"),
            MAX_SHEETS,
            MAX_MEMBERS,
            MAX_XML_DEPTH,
            MAX_METADATA_BYTES,
            MAX_SHARED_STRINGS,
            MAX_WARNINGS,
        ),
    )


def _member_name(name: str) -> str:
    if not name or "\\" in name or "\x00" in name or name.startswith("/"):
        raise ContentError("XLSX contains an invalid package path")  # noqa: TRY003
    normalized = posixpath.normpath(name)
    if normalized != name or name == ".." or name.startswith("../"):
        raise ContentError("XLSX contains an invalid package path")  # noqa: TRY003
    return name


def _part_key(name: str) -> str:
    return name.translate(ASCII_LOWERCASE)


def _target(source: str, target: str) -> str:
    if not target or "\\" in target or "\x00" in target or ":" in target:
        raise ContentError("XLSX contains an invalid relationship target")  # noqa: TRY003
    path = posixpath.normpath(
        target.lstrip("/") if target.startswith("/") else posixpath.join(posixpath.dirname(source), target)
    )
    return _member_name(path)


def _rels_path(source: str) -> str:
    if not source:
        return "_rels/.rels"
    directory, name = posixpath.split(source)
    return posixpath.join(directory, "_rels", f"{name}.rels")


def _part(members: dict[str, ZipInfo], name: str) -> ZipInfo:
    try:
        return members[_part_key(name)]
    except KeyError:
        raise ContentError("XLSX is missing a required package part") from None  # noqa: TRY003


def _unsigned(value: str, description: str) -> int:
    if not value.isascii() or not value.isdecimal() or len(value) > 10:
        raise ContentError(f"XLSX contains an invalid {description}")  # noqa: TRY003
    return int(value)


def _read_xml(archive: ZipFile, members: dict[str, ZipInfo], name: str, counts: _Counts, limit: int):
    info = _part(members, name)
    if info.file_size > MAX_METADATA_BYTES:
        raise ContentError("XLSX metadata exceeds its byte limit")  # noqa: TRY003
    with archive.open(info) as raw:
        stream = _BudgetedStream(raw, counts, limit)
        chunks = []
        size = 0
        while chunk := stream.read():
            size += len(chunk)
            if size > MAX_METADATA_BYTES:
                raise ContentError("XLSX metadata exceeds its byte limit")  # noqa: TRY003
            chunks.append(chunk)
    try:
        return fromstring(b"".join(chunks))
    except (ContentError, DefusedXmlException):
        raise
    except (LookupError, ValueError) as error:
        raise ContentError("XLSX XML has an unsupported encoding") from error  # noqa: TRY003


def _xml_events(stream: _BudgetedStream):
    try:
        yield from iterparse(stream, events=("start", "end"))
    except (ContentError, DefusedXmlException):
        raise
    except (LookupError, ValueError) as error:
        raise ContentError("XLSX XML has an unsupported encoding") from error  # noqa: TRY003


def _relationships(archive: ZipFile, members: dict[str, ZipInfo], source: str, counts: _Counts, limit: int):
    path = _rels_path(source)
    root = _read_xml(archive, members, path, counts, limit)
    if root.tag != f"{PACKAGE_REL}Relationships":
        raise ContentError("XLSX has invalid relationships")  # noqa: TRY003
    relationships = {}
    for element in root:
        if element.tag != f"{PACKAGE_REL}Relationship":
            continue
        rid = element.get("Id")
        if not rid or rid in relationships:
            raise ContentError("XLSX has duplicate or missing relationship IDs")  # noqa: TRY003
        relationships[rid] = (
            element.get("Type", "").rsplit("/", 1)[-1],
            element.get("Target", ""),
            element.get("TargetMode") == "External",
        )
    return relationships


def _validate_workbook_content_type(
    archive: ZipFile, members: dict[str, ZipInfo], name: str, counts: _Counts, limit: int
) -> None:
    root = _read_xml(archive, members, "[Content_Types].xml", counts, limit)
    if root.tag != f"{CONTENT_TYPES}Types":
        raise ContentError("XLSX has invalid content types")  # noqa: TRY003
    part = _part_key(f"/{name}")
    declarations = [
        item for item in root.findall(f"{CONTENT_TYPES}Override") if _part_key(item.get("PartName", "")) == part
    ]
    if not declarations:
        _, dot, extension = posixpath.basename(name).rpartition(".")
        if dot:
            declarations = [
                item
                for item in root.findall(f"{CONTENT_TYPES}Default")
                if _part_key(item.get("Extension", "")) == _part_key(extension)
            ]
    if len(declarations) != 1 or WORKBOOK_CONTENT_TYPE.fullmatch(declarations[0].get("ContentType", "")) is None:
        raise ContentError("XLSX has an invalid workbook content type")  # noqa: TRY003


def _related(source: str, relation: tuple[str, str, bool], expected: str) -> str:
    kind, target, external = relation
    if kind != expected or external:
        raise ContentError("XLSX has an unsupported required relationship")  # noqa: TRY003
    return _target(source, target)


def _decode_xstring(value: str) -> str:
    if "_x" not in value:
        return value
    decoded = re.sub(r"_x([0-9A-Fa-f]{4})_", lambda match: chr(int(match.group(1), 16)), value)
    try:
        return decoded.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeDecodeError as error:
        raise ContentError("XLSX contains invalid escaped text") from error  # noqa: TRY003


def _text_nodes(element) -> str:
    # Phonetic guides (rPh) are annotations, not part of the stored cell string.
    parts = []

    def visit(node) -> None:
        if node.tag == f"{SHEET}rPh":
            return
        if node.tag == f"{SHEET}t":
            parts.append(_decode_xstring(node.text or ""))
        for child in node:
            visit(child)

    visit(element)
    return "".join(parts)


def _shared_strings(
    archive: ZipFile, members: dict[str, ZipInfo], name: str, counts: _Counts, limit: int, char_limit: int
) -> list[str]:
    strings = []
    total_chars = 0
    with archive.open(_part(members, name)) as raw:
        stream = _BudgetedStream(raw, counts, limit)
        root = None
        depth = 0
        for event, element in _xml_events(stream):
            if event == "start":
                depth += 1
                if depth > MAX_XML_DEPTH:
                    raise ContentError("XLSX XML nesting exceeds its limit")  # noqa: TRY003
                if root is None:
                    root = element
                    if root.tag != f"{SHEET}sst":
                        raise ContentError("XLSX has an invalid shared strings part")  # noqa: TRY003
                continue
            if element.tag == f"{SHEET}si":
                strings.append(_text_nodes(element))
                total_chars += len(strings[-1])
                if len(strings) > MAX_SHARED_STRINGS or total_chars > char_limit:
                    raise ContentError("XLSX shared strings exceed their limit")  # noqa: TRY003
                element.clear()
                if root is not None:
                    root.clear()
            depth -= 1
    return strings


def _date_kind(format_code: str) -> str | None:
    code = re.sub(r'"(?:[^"]|"")*"|\\.|_.|\*.', "", format_code.lower())
    kinds: set[str | None] = set()
    for section in code.split(";")[:3]:
        if re.search(r"\[(?:h+|m+|s+)\]", section):
            kinds.add("duration")
            continue
        section = re.sub(r"\[[^]]*\]", "", section)
        meridiem = bool(re.search(r"am/pm|a/p", section))
        section = re.sub(r"am/pm|a/p", "", section)
        tokens = re.findall(r"y+|d+|h+|m+|s+", section)
        has_date = any(token[0] in "yd" for token in tokens)
        has_time = meridiem or any(token[0] in "hs" for token in tokens)
        for index, token in enumerate(tokens):
            if token[0] != "m":
                continue
            # m/mm denotes minutes beside an hour or second token; longer runs denote months.
            minute = len(token) <= 2 and (
                (index > 0 and tokens[index - 1][0] == "h") or (index + 1 < len(tokens) and tokens[index + 1][0] == "s")
            )
            has_time |= minute
            has_date |= not minute
        if has_date and has_time:
            kinds.add("datetime")
        elif has_date:
            kinds.add("date")
        elif has_time:
            kinds.add("time")
        else:
            kinds.add(None)
    # A mixed format needs per-cell section selection; retain the stored number if that is ambiguous.
    return kinds.pop() if len(kinds) == 1 else None


def _styles(archive: ZipFile, members: dict[str, ZipInfo], name: str, counts: _Counts, limit: int) -> list[str | None]:
    root = _read_xml(archive, members, name, counts, limit)
    if root.tag != f"{SHEET}styleSheet":
        raise ContentError("XLSX has an invalid styles part")  # noqa: TRY003
    custom = {
        _unsigned(item.get("numFmtId", ""), "number format ID"): item.get("formatCode", "")
        for item in root.findall(f"{SHEET}numFmts/{SHEET}numFmt")
    }
    # IDs 34/35/52/53/55/56 vary between date and time by locale; use only explicit format codes for those.
    built_in = {
        **dict.fromkeys((*range(14, 18), *range(27, 32), 36, 50, 51, 54, 57, 58), "date"),
        **dict.fromkeys((*range(18, 22), 32, 33, 45, 47), "time"),
        46: "duration",
        22: "datetime",
    }
    return [
        _date_kind(custom[num_fmt]) if num_fmt in custom else built_in.get(num_fmt)
        for item in root.findall(f"{SHEET}cellXfs/{SHEET}xf")
        for num_fmt in [_unsigned(item.get("numFmtId", "0"), "number format ID")]
    ]


def _microseconds(serial: Decimal) -> int:
    return int((serial * 86_400_000_000).to_integral_value(rounding=ROUND_HALF_UP))


def _elapsed_time(serial: Decimal) -> str:
    total = _microseconds(abs(serial))
    sign = "-" if serial < 0 and total else ""
    hours, remainder = divmod(total, 3_600_000_000)
    minutes, remainder = divmod(remainder, 60_000_000)
    seconds, micros = divmod(remainder, 1_000_000)
    value = f"{sign}{hours:02}:{minutes:02}:{seconds:02}"
    return f"{value}.{micros:06}".rstrip("0") if micros else value


def _excel_date(value: str, kind: str, *, epoch_1904: bool) -> str:
    try:
        serial = Decimal(value)
    except InvalidOperation as error:
        raise ContentError("XLSX contains an invalid date value") from error  # noqa: TRY003
    # Reject huge exponents before converting to int: that conversion alone can exhaust memory.
    if (
        not serial.is_finite()
        or serial >= 3_000_000
        or serial <= -3_000_000
        or (serial < 0 and (kind not in {"duration", "time"} or not epoch_1904))
        or (kind in {"date", "datetime"} and not epoch_1904 and 60 <= serial < 61)
    ):
        raise ContentError("XLSX contains an invalid date value")  # noqa: TRY003
    if kind == "duration":
        return _elapsed_time(serial)
    if kind == "time" and serial < 0:
        # A negative clock value has no unambiguous wall-clock rendering; retain its stored number.
        return value
    try:
        days = int(serial)
        micros = _microseconds(serial - days)
        # Excel serial dates are timezone-free wall-clock values.
        base = datetime(1904, 1, 1) if epoch_1904 else datetime(1899, 12, 30)  # noqa: DTZ001
        parsed = base + timedelta(days=days + (not epoch_1904 and 0 < serial < 60), microseconds=micros)
    except (ValueError, OverflowError) as error:
        raise ContentError("XLSX contains an invalid date value") from error  # noqa: TRY003
    if kind == "date":
        return parsed.date().isoformat()
    if kind == "time":
        return parsed.time().isoformat()
    return parsed.isoformat(sep=" ")


def _coordinates(reference: str, limits: ResourceLimits) -> tuple[int, int]:
    match = re.fullmatch(r"([A-Z]+)([1-9][0-9]*)", reference)
    if match is None:
        raise ContentError("XLSX contains an invalid cell reference")  # noqa: TRY003
    column = 0
    for letter in match.group(1):
        column = column * 26 + ord(letter) - ord("A") + 1
        if limits.columns is not None and column > limits.columns:
            raise ContentError("XLSX exceeds the column limit")  # noqa: TRY003
    if len(match.group(2)) > 9:
        raise ContentError("XLSX exceeds the row limit")  # noqa: TRY003
    row = int(match.group(2))
    if limits.rows is not None and row > limits.rows:
        raise ContentError("XLSX exceeds the row limit")  # noqa: TRY003
    return row - 1, column - 1


def _cell_value(cell, shared: list[str], styles: list[str | None], epoch_1904: bool) -> str | None:  # noqa: C901
    kind = cell.get("t", "n")
    value = cell.findtext(f"{SHEET}v")
    if kind == "inlineStr":
        inline = cell.find(f"{SHEET}is")
        return _text_nodes(inline) if inline is not None else None
    if value is None or value == "":
        return None
    if kind == "s":
        try:
            index = _unsigned(value, "shared string index")
            return shared[index]
        except (ValueError, IndexError) as error:
            raise ContentError("XLSX contains an invalid shared string index") from error  # noqa: TRY003
    if kind == "b":
        if value not in {"0", "1"}:
            raise ContentError("XLSX contains an invalid boolean value")  # noqa: TRY003
        return "TRUE" if value == "1" else "FALSE"
    if kind not in {"n", "str", "e", "d"}:
        raise ContentError("XLSX contains an unsupported cell value type")  # noqa: TRY003
    if kind == "str":
        return _decode_xstring(value)
    if kind == "n":
        try:
            number = Decimal(value)
        except InvalidOperation as error:
            raise ContentError("XLSX contains an invalid numeric value") from error  # noqa: TRY003
        if not number.is_finite():
            raise ContentError("XLSX contains an invalid numeric value")  # noqa: TRY003
        style_index = _unsigned(cell.get("s", "0"), "cell style")
        if style_index < 0 or (style_index >= len(styles) and style_index != 0):
            raise ContentError("XLSX contains an invalid cell style")  # noqa: TRY003
        date_kind = styles[style_index] if style_index < len(styles) else None
        if date_kind is not None:
            return _excel_date(value, date_kind, epoch_1904=epoch_1904)
    return value


def _drawing_warnings(  # noqa: C901
    archive: ZipFile,
    members: dict[str, ZipInfo],
    name: str,
    sheet: int,
    warnings: _Warnings,
    counts: _Counts,
    limits: ResourceLimits,
) -> None:
    expanded_limit, row_limit, column_limit = limits.expanded_bytes, limits.rows, limits.columns
    if expanded_limit is None or row_limit is None or column_limit is None:
        raise ContentError("XLSX requires bounded drawing resources")  # noqa: TRY003
    root = _read_xml(archive, members, name, counts, expanded_limit)
    if root.tag != f"{DRAWING}wsDr":
        raise ContentError("XLSX has an invalid drawing part")  # noqa: TRY003
    anchored = False
    for anchor in root:
        if anchor.tag not in {f"{DRAWING}oneCellAnchor", f"{DRAWING}twoCellAnchor", f"{DRAWING}absoluteAnchor"}:
            continue
        start = anchor.find(f"{DRAWING}from")
        locator = None
        if start is not None:
            row_text, column_text = start.findtext(f"{DRAWING}row"), start.findtext(f"{DRAWING}col")
            if row_text is not None and column_text is not None:
                row, column = _unsigned(row_text, "drawing row"), _unsigned(column_text, "drawing column")
                if row >= row_limit or column >= column_limit:
                    raise ContentError("XLSX drawing anchor exceeds the grid limit")  # noqa: TRY003
                locator = SheetLocator(
                    sheet=sheet, rows=Span(start=row, end=row + 1), columns=Span(start=column, end=column + 1)
                )
        if anchor.find(f"{DRAWING}pic") is not None:
            feature = "image"
        elif any(child.tag.endswith("}chart") for child in anchor.iter()):
            feature = "chart"
        else:
            feature = "drawing"
        warnings.add(feature, locator, sheet=sheet)
        anchored = True
    if not anchored:
        warnings.add("drawing", sheet=sheet)


def _worksheet(  # noqa: C901
    archive: ZipFile,
    members: dict[str, ZipInfo],
    name: str,
    sheet: int,
    shared: list[str],
    styles: list[str | None],
    epoch_1904: bool,
    limits: ResourceLimits,
    counts: _Counts,
    warnings: _Warnings,
) -> list[ParsedBlock]:
    expanded_limit, column_limit = limits.expanded_bytes, limits.columns
    if expanded_limit is None or column_limit is None:
        raise ContentError("XLSX requires bounded worksheet resources")  # noqa: TRY003
    blocks = []
    drawing_ids = []
    seen_cells = set()
    root = None
    parents = []
    row_number = None
    next_row_number = 1
    next_column = 0
    row_span = None
    column_spans: dict[int, Span] = {}
    with archive.open(_part(members, name)) as raw:
        stream = _BudgetedStream(raw, counts, expanded_limit)
        for event, element in _xml_events(stream):
            if event == "start":
                parents.append(element.tag)
                if len(parents) > MAX_XML_DEPTH:
                    raise ContentError("XLSX XML nesting exceeds its limit")  # noqa: TRY003
                if root is None:
                    root = element
                    if root.tag != f"{SHEET}worksheet":
                        raise ContentError("XLSX has an invalid worksheet part")  # noqa: TRY003
                if element.tag == f"{SHEET}row" and len(parents) >= 2 and parents[-2] == f"{SHEET}sheetData":
                    raw_number = element.get("r")
                    row_number = _unsigned(raw_number, "row reference") if raw_number is not None else next_row_number
                    if row_number == 0:
                        raise ContentError("XLSX contains an invalid row reference")  # noqa: TRY003
                    if limits.rows is not None and row_number > limits.rows:
                        raise ContentError("XLSX exceeds the row limit")  # noqa: TRY003
                    row_span = None
                    next_column = 0
                continue
            if element.tag == f"{SHEET}row":
                counts.rows += 1
                if row_number is None or (limits.rows is not None and counts.rows > limits.rows):
                    raise ContentError("XLSX exceeds the row limit")  # noqa: TRY003
                next_row_number = row_number + 1
                row_number = None
                element.clear()
                if root is not None:
                    root.clear()
            elif element.tag == f"{SHEET}dimension":
                reference = element.get("ref", "")
                for coordinate in reference.split(":"):
                    _coordinates(coordinate, limits)
                element.clear()
            elif element.tag == f"{SHEET}col" and len(parents) >= 2 and parents[-2] == f"{SHEET}cols":
                first = _unsigned(element.get("min", ""), "column range")
                last = _unsigned(element.get("max", ""), "column range")
                if first < 1 or first > last or last > column_limit:
                    raise ContentError("XLSX exceeds the column limit")  # noqa: TRY003
                counts.columns = max(counts.columns, last)
                element.clear()
            elif element.tag == f"{SHEET}c":
                if len(parents) < 3 or parents[-2:] != [f"{SHEET}row", f"{SHEET}c"]:
                    raise ContentError("XLSX contains a cell outside a row")  # noqa: TRY003
                counts.cells += 1
                if limits.cells is not None and counts.cells > limits.cells:
                    raise ContentError("XLSX exceeds the cell limit")  # noqa: TRY003
                if row_number is None:
                    raise ContentError("XLSX cell and row references disagree")  # noqa: TRY003
                reference = element.get("r")
                if reference is None:
                    row, column = row_number - 1, next_column
                    if column >= column_limit:
                        raise ContentError("XLSX exceeds the column limit")  # noqa: TRY003
                else:
                    row, column = _coordinates(reference, limits)
                if row + 1 != row_number:
                    raise ContentError("XLSX cell and row references disagree")  # noqa: TRY003
                if (row, column) in seen_cells:
                    raise ContentError("XLSX contains duplicate cell references")  # noqa: TRY003
                seen_cells.add((row, column))
                next_column = column + 1
                counts.columns = max(counts.columns, column + 1)
                if row_span is None:
                    row_span = Span(start=row, end=row + 1)
                column_span = column_spans.get(column)
                if column_span is None:
                    column_span = Span(start=column, end=column + 1)
                    column_spans[column] = column_span
                locator = SheetLocator(sheet=sheet, rows=row_span, columns=column_span)
                text = _cell_value(element, shared, styles, epoch_1904)
                if element.find(f"{SHEET}f") is not None:
                    warnings.add("formula_not_recalculated" if text else "formula_without_cache", locator, sheet=sheet)
                if element.get("t") == "e":
                    warnings.add("cell_error", locator, sheet=sheet)
                if text:
                    counts.extracted_chars += len(text)
                    if limits.extracted_chars is not None and counts.extracted_chars > limits.extracted_chars:
                        raise ContentError("XLSX exceeds the extracted character limit")  # noqa: TRY003
                    blocks.append(ParsedBlock(text=text, locator=locator))
                element.clear()
            elif element.tag in {f"{SHEET}drawing", f"{SHEET}legacyDrawing"}:
                drawing_ids.append(element.get(f"{REL}id"))
                element.clear()
            elif element.tag in {f"{SHEET}picture", f"{SHEET}legacyDrawingHF"} and len(parents) == 2:
                warnings.add("image", sheet=sheet)
                element.clear()
            elif element.tag in {f"{SHEET}oleObjects", f"{SHEET}controls", f"{SHEET}extLst"}:
                if element.tag != f"{SHEET}extLst" or len(element):
                    warnings.add(element.tag.rsplit("}", 1)[-1], sheet=sheet)
                element.clear()
            parents.pop()
    if drawing_ids:
        relations = _relationships(archive, members, name, counts, expanded_limit)
        for rid in drawing_ids:
            relation = relations.get(rid)
            if relation is None or relation[2] or relation[0] != "drawing":
                warnings.add("drawing", sheet=sheet)
                continue
            _drawing_warnings(archive, members, _target(name, relation[1]), sheet, warnings, counts, limits)
    return blocks


def parse_workbook(data: bytes, limits: ResourceLimits = LIMITS) -> tuple[ParserOutput, XlsxFacts]:  # noqa: C901
    """Parse cells and return the bounded resource facts used for preflight evidence."""
    for field in ("input_bytes", "expanded_bytes", "rows", "columns", "cells", "extracted_chars"):
        value, maximum = getattr(limits, field), getattr(LIMITS, field)
        if value is None or value > maximum:
            raise ContentError(f"XLSX requires a bounded {field} budget")  # noqa: TRY003
    expanded_limit, char_limit = limits.expanded_bytes, limits.extracted_chars
    if expanded_limit is None or char_limit is None:
        raise ContentError("XLSX requires bounded expansion and extraction budgets")  # noqa: TRY003
    if len(data) > limits.input_bytes:
        raise ContentError("XLSX exceeds the input byte limit")  # noqa: TRY003
    counts = _Counts()
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_MEMBERS:
                raise ContentError("XLSX exceeds the ZIP member limit")  # noqa: TRY003
            members = {}
            seen_members = set()
            expanded = 0
            for info in infos:
                name = _member_name(info.filename.rstrip("/") if info.is_dir() else info.filename)
                key = _part_key(name)
                if key in seen_members:
                    raise ContentError("XLSX contains duplicate ZIP members")  # noqa: TRY003
                seen_members.add(key)
                if info.flag_bits & 1:
                    raise ContentError("Encrypted XLSX packages are unsupported")  # noqa: TRY003
                if info.compress_type not in {ZIP_STORED, ZIP_DEFLATED}:
                    raise ContentError("XLSX uses an unsupported ZIP compression method")  # noqa: TRY003
                if not info.is_dir():
                    members[key] = info
                expanded += info.file_size
                if expanded > expanded_limit:
                    raise ContentError("XLSX exceeds the expanded byte limit")  # noqa: TRY003
            # Verify every payload, including parts ignored by extraction, within the same expansion cap.
            verified = 0
            for info in members.values():
                with archive.open(info) as member:
                    while chunk := member.read(64 * 1024):
                        verified += len(chunk)
                        if verified > expanded_limit:
                            raise ContentError("XLSX exceeds the expanded byte limit")  # noqa: TRY003
            root_relations = _relationships(archive, members, "", counts, expanded_limit)
            main = next((relation for relation in root_relations.values() if relation[0] == "officeDocument"), None)
            if main is None:
                raise ContentError("XLSX has no workbook part")  # noqa: TRY003
            workbook_path = _related("", main, "officeDocument")
            _validate_workbook_content_type(archive, members, workbook_path, counts, expanded_limit)
            workbook = _read_xml(archive, members, workbook_path, counts, expanded_limit)
            if workbook.tag != f"{SHEET}workbook":
                raise ContentError("XLSX has an invalid workbook part")  # noqa: TRY003
            sheets = workbook.findall(f"{SHEET}sheets/{SHEET}sheet")
            if not sheets or len(sheets) > MAX_SHEETS:
                raise ContentError("XLSX has no sheets or exceeds the sheet limit")  # noqa: TRY003
            epoch_1904 = workbook.find(f"{SHEET}workbookPr") is not None and workbook.find(f"{SHEET}workbookPr").get(
                "date1904"
            ) in {"1", "true", "TRUE"}
            relations = _relationships(archive, members, workbook_path, counts, expanded_limit)
            shared = []
            styles = []
            for relation in relations.values():
                if relation[2]:
                    continue
                if relation[0] == "sharedStrings":
                    shared = _shared_strings(
                        archive,
                        members,
                        _target(workbook_path, relation[1]),
                        counts,
                        expanded_limit,
                        char_limit,
                    )
                elif relation[0] == "styles":
                    styles = _styles(archive, members, _target(workbook_path, relation[1]), counts, expanded_limit)
            warnings = _Warnings()
            blocks = []
            for index, sheet in enumerate(sheets):
                relation = relations.get(sheet.get(f"{REL}id"))
                if relation is None:
                    raise ContentError("XLSX sheet has no relationship")  # noqa: TRY003
                if relation[0] != "worksheet":
                    warnings.add("unsupported_sheet", sheet=index)
                    continue
                path = _related(workbook_path, relation, "worksheet")
                blocks.extend(
                    _worksheet(archive, members, path, index, shared, styles, epoch_1904, limits, counts, warnings)
                )
            for prefix, feature in (
                ("xl/charts/", "chart"),
                ("xl/media/", "image"),
                ("xl/embeddings/", "embedded_object"),
            ):
                if any(name.startswith(_part_key(prefix)) for name in members) and not any(
                    warning.feature == feature for warning in warnings.items
                ):
                    warnings.add(feature)
            if any(relation[0] == "externalLink" for relation in relations.values()) or any(
                name.startswith(_part_key("xl/externalLinks/")) for name in members
            ):
                warnings.add("external_link")
            if any(name.endswith("/vbaproject.bin") for name in members):
                warnings.add("macro")
            if not blocks:
                raise ContentError("XLSX contains no usable cell content")  # noqa: TRY003
            coverage = Coverage(
                unit="sheet",
                covered=len(sheets) - len(warnings.partial_sheets),
                total=len(sheets),
                warnings=warnings.result(),
            )
            facts = XlsxFacts(
                input_bytes=len(data),
                expanded_bytes=expanded,
                read_bytes=verified + counts.read_bytes,
                members=len(infos),
                sheets=len(sheets),
                rows=counts.rows,
                columns=counts.columns,
                cells=counts.cells,
                extracted_chars=counts.extracted_chars,
            )
            return ParserOutput(blocks=tuple(blocks), coverage=coverage), facts
    except (BadZipFile, LargeZipFile, ParseError, DefusedXmlException, OSError, RuntimeError, zlib.error) as error:
        raise ContentError("XLSX package is invalid or unreadable") from error  # noqa: TRY003


def parse_xlsx(data: bytes, limits: ResourceLimits) -> ParserOutput:
    return parse_workbook(data, limits)[0]


ADAPTER = ParserAdapter(capability=CAPABILITY, profile=profile, parse=parse_xlsx)
