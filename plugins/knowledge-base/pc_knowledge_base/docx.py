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

"""Bounded DOCX parsing independent of the public parser registry."""

from __future__ import annotations

import copy
import io
import posixpath
import re
import struct
import zlib
from dataclasses import dataclass, field
from importlib.metadata import version
from inspect import getsource
from typing import Protocol
from xml.etree.ElementTree import Element, ParseError
from zipfile import BadZipFile, ZipFile, ZipInfo

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring

from pc_knowledge_base.models import identity
from pc_knowledge_base.parser_contract import (
    ContentError,
    Coverage,
    FormatCapability,
    ParagraphLocator,
    ParsedBlock,
    ParserAdapter,
    ParserOutput,
    ParserProfile,
    ParseWarning,
    PreflightCounts,
    ResourceLimits,
    Span,
    TableLocator,
)

DOCX_MAX_MEMBERS = 2048
DOCX_MAX_XML_BYTES = 64_000_000
DOCX_MAX_XML_TAGS = 2_000_000
DOCX_MAX_TEXT_DEPTH = 128
DOCX_MATH_NAMESPACE = "http://schemas.openxmlformats.org/officeDocument/2006/math"
DOCX_PARSER_VERSION = "1"
DOCX_MAIN_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
DOCX_CAPABILITY = FormatCapability(
    format="docx",
    extensions=(".docx",),
    limits=ResourceLimits(
        input_bytes=50_000_000,
        expanded_bytes=256_000_000,
        pages=1000,
        rows=200_000,
        columns=16_384,
        cells=200_000,
        extracted_chars=10_000_000,
    ),
    requires_renderer=True,
)


class PageRenderer(Protocol):
    def identity(self) -> dict[str, object]: ...

    def count_pages(self, data: bytes) -> int: ...


@dataclass(frozen=True)
class _Style:
    name: str
    based_on: str | None
    outline_level: int | None


@dataclass
class _ParseState:
    limits: ResourceLimits
    warnings: dict[str, ParseWarning] = field(default_factory=dict)
    extracted_chars: int = 0
    rows: int = 0
    cells: int = 0
    complete: bool = True

    def warn(self, feature: str, locator=None, *, code="unsupported_content", complete=False) -> None:
        if not complete:
            self.complete = False
        if len(self.warnings) >= 63 and feature not in self.warnings:
            feature = "additional_content_gaps"
        if feature not in self.warnings:
            self.warnings[feature] = ParseWarning(code=code, feature=feature, locator=locator)

    def consume(self, text: str) -> None:
        self.extracted_chars += len(text)
        if self.limits.extracted_chars is not None and self.extracted_chars > self.limits.extracted_chars:
            raise ContentError("DOCX exceeds the extracted character limit")  # noqa: TRY003


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _attr(element: Element, name: str) -> str | None:
    return next((value for key, value in element.attrib.items() if _local(key) == name), None)


def _child(element: Element, name: str) -> Element | None:
    return next((child for child in element if _local(child.tag) == name), None)


def _safe_part_name(name: str) -> bool:
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        return False
    return all(part not in {"", ".", ".."} for part in name.rstrip("/").split("/"))


_ASCII_CASE_MAP = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _part_key(name: str) -> str:
    return name.translate(_ASCII_CASE_MAP)


def _member_for_name(archive: ZipFile, name: str) -> ZipInfo | None:
    key = _part_key(name)
    return next((info for info in archive.infolist() if _part_key(info.filename) == key), None)


def _directory_bounds(data: bytes) -> tuple[int, int, int]:
    eocd = data.rfind(b"PK\x05\x06", max(0, len(data) - 65_557))
    if eocd < 0 or eocd + 22 > len(data):
        raise ContentError("DOCX is not a valid ZIP package")  # noqa: TRY003
    try:
        header = struct.unpack_from("<4s4H2LH", data, eocd)
    except struct.error as error:
        raise ContentError("DOCX is not a valid ZIP package") from error  # noqa: TRY003
    _, disk, directory_disk, disk_entries, entries, directory_size, directory_offset, comment_size = header
    if eocd + 22 + comment_size != len(data) or directory_offset + directory_size != eocd:
        raise ContentError("DOCX has an invalid ZIP central directory")  # noqa: TRY003
    if disk or directory_disk or disk_entries != entries:
        raise ContentError("DOCX multi-disk ZIP packages are not supported")  # noqa: TRY003
    if entries == 0xFFFF or directory_size == 0xFFFFFFFF or directory_offset == 0xFFFFFFFF:
        raise ContentError("DOCX ZIP64 packages are not supported")  # noqa: TRY003
    if entries > DOCX_MAX_MEMBERS:
        raise ContentError(f"DOCX exceeds the {DOCX_MAX_MEMBERS}-member limit")  # noqa: TRY003
    return entries, directory_offset, eocd


def _validate_member(data: bytes, offset: int, directory_offset: int, eocd: int, names: set[str]) -> tuple[int, int]:
    if offset + 46 > eocd:
        raise ContentError("DOCX has a truncated ZIP central directory")  # noqa: TRY003
    fields = struct.unpack_from("<4s6H3L5H2L", data, offset)
    if fields[0] != b"PK\x01\x02":
        raise ContentError("DOCX has an invalid ZIP member header")  # noqa: TRY003
    flags, compression = fields[3], fields[4]
    compressed, uncompressed = fields[8], fields[9]
    name_size, extra_size, member_comment_size = fields[10:13]
    local_offset = fields[16]
    if flags & 1:
        raise ContentError("DOCX encrypted ZIP members are not supported")  # noqa: TRY003
    if compression not in {0, 8} or 0xFFFFFFFF in {compressed, uncompressed, local_offset}:
        raise ContentError("DOCX uses unsupported ZIP compression or ZIP64")  # noqa: TRY003
    name_start = offset + 46
    name_end = name_start + name_size
    next_offset = name_end + extra_size + member_comment_size
    if next_offset > eocd or local_offset + 4 > directory_offset:
        raise ContentError("DOCX has an invalid ZIP member layout")  # noqa: TRY003
    if data[local_offset : local_offset + 4] != b"PK\x03\x04":
        raise ContentError("DOCX has an invalid local ZIP member")  # noqa: TRY003
    try:
        name = data[name_start:name_end].decode("utf-8" if flags & 0x800 else "cp437")
    except UnicodeDecodeError as error:
        raise ContentError("DOCX contains an invalid part name") from error  # noqa: TRY003
    if not _safe_part_name(name) or _part_key(name) in names:
        raise ContentError("DOCX contains an unsafe or duplicate part name")  # noqa: TRY003
    names.add(_part_key(name))
    return next_offset, uncompressed


def _validate_member_streams(data: bytes, limits: ResourceLimits) -> None:
    expanded = 0
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                member_size = 0
                expanded_info = copy.copy(info)
                expanded_info.file_size = 2**63 - 1
                with archive.open(expanded_info) as stream:
                    while chunk := stream.read(1024 * 1024):
                        member_size += len(chunk)
                        expanded += len(chunk)
                        if limits.expanded_bytes is not None and expanded > limits.expanded_bytes:
                            raise ContentError("DOCX exceeds the expanded byte limit")  # noqa: TRY003, TRY301
                if member_size != info.file_size:
                    raise ContentError("DOCX member size disagrees with its central directory")  # noqa: TRY003, TRY301
    except ContentError:
        raise
    except (BadZipFile, RuntimeError, NotImplementedError, zlib.error) as error:
        raise ContentError("DOCX package is corrupt or unsupported") from error  # noqa: TRY003


def _validate_package(data: bytes, limits: ResourceLimits) -> None:
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise ContentError("DOCX is encrypted or uses an unsupported compound format")  # noqa: TRY003
    entries, directory_offset, eocd = _directory_bounds(data)
    offset = directory_offset
    expanded = 0
    names = set()
    for _ in range(entries):
        offset, uncompressed = _validate_member(data, offset, directory_offset, eocd, names)
        expanded += uncompressed
        if limits.expanded_bytes is not None and expanded > limits.expanded_bytes:
            raise ContentError("DOCX exceeds the expanded byte limit")  # noqa: TRY003
    if offset != eocd:
        raise ContentError("DOCX has an inconsistent ZIP central directory")  # noqa: TRY003
    _validate_member_streams(data, limits)


def _read_xml(archive: ZipFile, name: str) -> Element:
    try:
        info = _member_for_name(archive, name)
    except KeyError:
        raise ContentError(f"DOCX package is missing {name}") from None  # noqa: TRY003
    if info is None:
        raise ContentError(f"DOCX package is missing {name}")  # noqa: TRY003
    if info.file_size > DOCX_MAX_XML_BYTES:
        raise ContentError(f"DOCX XML part {name} exceeds its byte limit")  # noqa: TRY003
    try:
        data = archive.read(info)
    except KeyError:
        raise ContentError(f"DOCX package is missing {name}") from None  # noqa: TRY003
    except (BadZipFile, RuntimeError, NotImplementedError, zlib.error) as error:
        raise ContentError("DOCX package is corrupt or unsupported") from error  # noqa: TRY003
    try:
        if data.count(b"<") > DOCX_MAX_XML_TAGS:
            raise ContentError(f"DOCX XML part {name} exceeds its tag limit")  # noqa: TRY003
        return fromstring(data)
    except (DefusedXmlException, ParseError, ValueError) as error:
        raise ContentError(f"DOCX contains invalid XML in {name}") from error  # noqa: TRY003


def _main_document(archive: ZipFile) -> str:
    relationships = _read_xml(archive, "_rels/.rels")
    targets = []
    for relationship in relationships.iter():
        if _local(relationship.tag) != "Relationship":
            continue
        if (_attr(relationship, "Type") or "").endswith("/officeDocument"):
            if (_attr(relationship, "TargetMode") or "Internal") != "Internal":
                raise ContentError("DOCX cannot use an external main document")  # noqa: TRY003
            targets.append(_attr(relationship, "Target") or "")
    if len(targets) != 1:
        raise ContentError("DOCX must have exactly one main document")  # noqa: TRY003
    name = targets[0].lstrip("/") if targets[0].startswith("/") else posixpath.normpath(targets[0])
    info = _member_for_name(archive, name)
    if not _safe_part_name(name) or info is None:
        raise ContentError("DOCX main document is missing or unsafe")  # noqa: TRY003
    name = info.filename

    content_types = _read_xml(archive, "[Content_Types].xml")
    main_type = next(
        (
            _attr(element, "ContentType")
            for element in content_types.iter()
            if _local(element.tag) == "Override"
            and _part_key(_attr(element, "PartName") or "") == _part_key(f"/{name}")
        ),
        None,
    )
    if main_type != DOCX_MAIN_CONTENT_TYPE:
        raise ContentError("DOCX main document has an unsupported content type")  # noqa: TRY003
    return name


def _default_styles_document(archive: ZipFile, main_name: str) -> str | None:
    info = _member_for_name(archive, posixpath.join(posixpath.dirname(main_name), "styles.xml"))
    return info.filename if info is not None else None


def _styles_document(archive: ZipFile, main_name: str) -> str | None:
    relationships_name = posixpath.join(posixpath.dirname(main_name), "_rels", f"{posixpath.basename(main_name)}.rels")
    if _member_for_name(archive, relationships_name) is None:
        return _default_styles_document(archive, main_name)
    relationships = _read_xml(archive, relationships_name)
    targets = []
    for relationship in relationships.iter():
        if _local(relationship.tag) != "Relationship" or not (_attr(relationship, "Type") or "").endswith("/styles"):
            continue
        if (_attr(relationship, "TargetMode") or "Internal") != "Internal":
            raise ContentError("DOCX cannot use external styles")  # noqa: TRY003
        targets.append(_attr(relationship, "Target") or "")
    if not targets:
        return _default_styles_document(archive, main_name)
    if len(targets) != 1:
        raise ContentError("DOCX must have at most one styles part")  # noqa: TRY003
    target = targets[0]
    name = (
        target.lstrip("/")
        if target.startswith("/")
        else posixpath.normpath(posixpath.join(posixpath.dirname(main_name), target))
    )
    info = _member_for_name(archive, name)
    if not _safe_part_name(name) or info is None:
        raise ContentError("DOCX styles part is missing or unsafe")  # noqa: TRY003
    return info.filename


def _parse_styles(root: Element | None) -> dict[str, _Style]:
    styles = {}
    if root is None:
        return styles
    for element in root:
        if _local(element.tag) != "style" or _attr(element, "type") != "paragraph":
            continue
        style_id = _attr(element, "styleId")
        if not style_id:
            continue
        name_element = _child(element, "name")
        based_on = _child(element, "basedOn")
        properties = _child(element, "pPr")
        outline = _child(properties, "outlineLvl") if properties is not None else None
        level = _outline_level(outline) if outline is not None else None
        styles[style_id] = _Style(
            name=_attr(name_element, "val") or "" if name_element is not None else "",
            based_on=_attr(based_on, "val") if based_on is not None else None,
            outline_level=level,
        )
    return styles


def _outline_level(element: Element) -> int:
    try:
        value = int(_attr(element, "val") or "")
    except ValueError as error:
        raise ContentError("DOCX contains an invalid outline level") from error  # noqa: TRY003
    if value == 9:
        return 0
    if not 0 <= value <= 8:
        raise ContentError("DOCX contains an invalid outline level")  # noqa: TRY003
    return value + 1


def _style_level(style_id: str | None, styles: dict[str, _Style]) -> int | None:
    seen = set()
    while style_id and style_id in styles and style_id not in seen:
        seen.add(style_id)
        style = styles[style_id]
        if style.outline_level is not None:
            return style.outline_level or None
        match = re.fullmatch(r"heading\s+([1-9])", style.name, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
        style_id = style.based_on
    return None


def _paragraph_level(paragraph: Element, styles: dict[str, _Style]) -> int | None:
    properties = _child(paragraph, "pPr")
    if properties is None:
        return None
    outline = _child(properties, "outlineLvl")
    if outline is not None:
        return _outline_level(outline) or None
    style = _child(properties, "pStyle")
    return _style_level(_attr(style, "val") if style is not None else None, styles)


_TEXT_TOKENS = {"tab": "\t", "br": "\n", "cr": "\n", "noBreakHyphen": "\u2011", "softHyphen": "\u00ad"}


def _select_alternate_content(element: Element, state: _ParseState, locator) -> Element | None:
    choices = [child for child in element if _local(child.tag) == "Choice"]
    fallback = next((child for child in element if _local(child.tag) == "Fallback"), None)
    for choice in choices:
        if set((_attr(choice, "Requires") or "").split()) <= {"w"}:
            return choice
    if fallback is not None:
        return fallback
    state.warn("alternate_content", locator)
    return None


def _text_token(element: Element, state: _ParseState, locator) -> str | None:
    name = _local(element.tag)
    if name in {"pPr", "rPr"}:
        return ""
    if name == "t":
        return element.text or ""
    if name in {"oMath", "oMathPara"} and element.tag.startswith(f"{{{DOCX_MATH_NAMESPACE}}}"):
        state.warn("office_math", locator)
        return ""
    if name in {"instrText", "delText", "del", "moveFrom"}:
        if name in {"del", "moveFrom"}:
            state.warn("tracked_deletions", locator, complete=True)
        return ""
    if name in {"drawing", "pict", "object", "txbxContent"}:
        state.warn(name, locator)
        return ""
    if name in {"footnoteReference", "endnoteReference", "commentReference"}:
        state.warn("note_references", locator)
        return ""
    if name == "sym":
        state.warn("symbols", locator)
        return ""
    return _TEXT_TOKENS.get(name)


def _paragraph_text(paragraph: Element, state: _ParseState, locator) -> str:
    parts = []
    stack = [(paragraph, 0)]
    while stack:
        element, depth = stack.pop()
        if depth > DOCX_MAX_TEXT_DEPTH:
            raise ContentError("DOCX exceeds the nested text depth limit")  # noqa: TRY003
        token = _text_token(element, state, locator)
        if token is not None:
            parts.append(token)
            continue
        if _local(element.tag) == "AlternateContent":
            selected = _select_alternate_content(element, state, locator)
            if selected is not None:
                stack.append((selected, depth + 1))
            continue
        stack.extend((child, depth + 1) for child in reversed(list(element)))
    return "".join(parts)


def _grid_span(cell: Element, limits: ResourceLimits) -> int:
    properties = _child(cell, "tcPr")
    grid_span = _child(properties, "gridSpan") if properties is not None else None
    if grid_span is None:
        return 1
    try:
        value = int(_attr(grid_span, "val") or "")
    except ValueError as error:
        raise ContentError("DOCX contains an invalid table grid span") from error  # noqa: TRY003
    if value < 1 or (limits.columns is not None and value > limits.columns):
        raise ContentError("DOCX exceeds the table column limit")  # noqa: TRY003
    return value


def _content_items(element: Element, state: _ParseState, locator=None):
    stack = list(reversed(list(element)))
    while stack:
        child = stack.pop()
        name = _local(child.tag)
        if name == "AlternateContent":
            selected = _select_alternate_content(child, state, locator)
            if selected is not None:
                stack.extend(reversed(list(selected)))
            continue
        if name == "sdt":
            content = _child(child, "sdtContent")
            if content is not None:
                stack.extend(reversed(list(content)))
                continue
        elif name == "sdtContent":
            stack.extend(reversed(list(child)))
            continue
        yield child


def _cell_text(cell: Element, state: _ParseState, locator: TableLocator) -> str:
    paragraphs = []
    for child in _content_items(cell, state, locator):
        name = _local(child.tag)
        if name == "p":
            paragraphs.append(_paragraph_text(child, state, locator))
        elif name == "tbl":
            state.warn("nested_tables", locator)
        elif name == "sdt":
            state.warn("cell_content_controls", locator)
    return "\n".join(paragraphs)


def _top_level_paragraph(
    paragraph: Element,
    index: int,
    state: _ParseState,
    styles: dict[str, _Style],
    headings: list[tuple[int, str]],
) -> ParsedBlock | None:
    locator = ParagraphLocator(paragraph=index)
    text = _paragraph_text(paragraph, state, locator)
    state.consume(text)
    if not text.strip():
        state.warn("empty_paragraph", locator, code="no_text", complete=True)
        return None
    level = _paragraph_level(paragraph, styles)
    if level is not None:
        while headings and headings[-1][0] >= level:
            headings.pop()
        headings.append((level, text))
    return ParsedBlock(text=text, locator=locator, heading_path=tuple(title for _, title in headings))


def _grid_before(row: Element) -> int:
    properties = _child(row, "trPr")
    grid_before = _child(properties, "gridBefore") if properties is not None else None
    if grid_before is None:
        return 0
    try:
        value = int(_attr(grid_before, "val") or "")
    except ValueError as error:
        raise ContentError("DOCX contains an invalid table grid offset") from error  # noqa: TRY003
    if value < 0:
        raise ContentError("DOCX contains an invalid table grid offset")  # noqa: TRY003
    return value


def _parse_table(
    table: Element, index: int, state: _ParseState, heading_path: tuple[str, ...]
) -> tuple[list[ParsedBlock], int]:
    blocks = []
    source_units = 0
    for row_index, row in enumerate(child for child in _content_items(table, state) if _local(child.tag) == "tr"):
        state.rows += 1
        if state.limits.rows is not None and state.rows > state.limits.rows:
            raise ContentError("DOCX exceeds the table row limit")  # noqa: TRY003
        column = _grid_before(row)
        for cell in (child for child in _content_items(row, state) if _local(child.tag) == "tc"):
            state.cells += 1
            source_units += 1
            if state.limits.cells is not None and state.cells > state.limits.cells:
                raise ContentError("DOCX exceeds the table cell limit")  # noqa: TRY003
            span = _grid_span(cell, state.limits)
            if state.limits.columns is not None and column + span > state.limits.columns:
                raise ContentError("DOCX exceeds the table column limit")  # noqa: TRY003
            locator = TableLocator(
                table=index,
                rows=Span(start=row_index, end=row_index + 1),
                columns=Span(start=column, end=column + span),
            )
            text = _cell_text(cell, state, locator)
            state.consume(text)
            if text.strip():
                blocks.append(ParsedBlock(text=text, locator=locator, heading_path=heading_path))
            else:
                state.warn("empty_table_cell", locator, code="no_text", complete=True)
            column += span
    return blocks, source_units


def _warn_referenced_parts(document: Element, state: _ParseState) -> None:
    for element in document.iter():
        name = _local(element.tag)
        if name == "headerReference":
            state.warn("header_content")
        elif name == "footerReference":
            state.warn("footer_content")


def parse_docx(data: bytes, limits: ResourceLimits) -> ParserOutput:
    _validate_package(data, limits)
    state = _ParseState(limits)
    blocks = []
    source_units = 0
    headings: list[tuple[int, str]] = []
    try:
        archive = ZipFile(io.BytesIO(data))
    except BadZipFile as error:
        raise ContentError("DOCX is not a valid ZIP package") from error  # noqa: TRY003
    with archive:
        main_name = _main_document(archive)
        document = _read_xml(archive, main_name)
        styles_name = _styles_document(archive, main_name)
        styles = _parse_styles(_read_xml(archive, styles_name) if styles_name is not None else None)
        if any(_part_key(name).endswith("vbaproject.bin") for name in archive.namelist()):
            state.warn("macros")
        body = next((element for element in document if _local(element.tag) == "body"), None)
        if body is None:
            raise ContentError("DOCX main document has no body")  # noqa: TRY003
        _warn_referenced_parts(document, state)

        paragraph_index = 0
        table_index = 0
        for element in body:
            name = _local(element.tag)
            if name == "p":
                block = _top_level_paragraph(element, paragraph_index, state, styles, headings)
                paragraph_index += 1
                source_units += 1
                if block is not None:
                    blocks.append(block)
            elif name == "tbl":
                table_blocks, table_units = _parse_table(
                    element, table_index, state, tuple(title for _, title in headings)
                )
                table_index += 1
                blocks.extend(table_blocks)
                source_units += table_units
            elif name not in {"sectPr", "bookmarkStart", "bookmarkEnd", "proofErr", "permStart", "permEnd"}:
                state.warn(f"body_{name}"[:128])

    if not blocks:
        raise ContentError("DOCX contains no extractable text")  # noqa: TRY003
    return ParserOutput(
        blocks=tuple(blocks),
        coverage=Coverage(
            unit="block",
            covered=len(blocks),
            total=source_units if state.complete else None,
            warnings=tuple(state.warnings.values()),
        ),
    )


def docx_profile(renderer: PageRenderer | None) -> ParserProfile:
    renderer_identity = renderer.identity() if renderer is not None else {"renderer": "unavailable"}
    return ParserProfile(
        parser="docx-opc",
        version=DOCX_PARSER_VERSION,
        config_digest=identity(
            version("defusedxml"),
            {
                "main_content_type": DOCX_MAIN_CONTENT_TYPE,
                "text_tokens": _TEXT_TOKENS,
                "xml_bytes": DOCX_MAX_XML_BYTES,
                "xml_tags": DOCX_MAX_XML_TAGS,
                "text_depth": DOCX_MAX_TEXT_DEPTH,
                "math_namespace": DOCX_MATH_NAMESPACE,
            },
            _DOCX_ADAPTER_SOURCE,
            renderer_identity,
        ),
    )


def _validate_renderer_inputs(data: bytes) -> None:
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            for name in (name for name in archive.namelist() if _part_key(name).endswith(".rels")):
                relationships = _read_xml(archive, name)
                for relationship in relationships.iter():
                    if _local(relationship.tag) != "Relationship":
                        continue
                    if (_attr(relationship, "TargetMode") or "").lower() != "external":
                        continue
                    if not (_attr(relationship, "Type") or "").endswith("/hyperlink"):
                        raise ContentError("DOCX external assets cannot be rendered safely")  # noqa: TRY003, TRY301
    except ContentError:
        raise
    except BadZipFile as error:
        raise ContentError("DOCX is not a valid ZIP package") from error  # noqa: TRY003


def create_docx_adapter(renderer: PageRenderer | None) -> ParserAdapter:
    def count(data: bytes, limits: ResourceLimits) -> PreflightCounts:
        if renderer is None:
            return PreflightCounts()
        _validate_package(data, limits)
        _validate_renderer_inputs(data)
        try:
            pages = renderer.count_pages(data)
        except ContentError:
            raise
        except Exception as error:
            raise ContentError("Unable to verify pages via the configured renderer") from error  # noqa: TRY003
        if type(pages) is not int or not 0 < pages < 2**31:
            raise ContentError("Configured renderer returned an invalid DOCX page count")  # noqa: TRY003
        return PreflightCounts(pages=pages)

    return ParserAdapter(DOCX_CAPABILITY, lambda: docx_profile(renderer), parse_docx, count)


_DOCX_ADAPTER_SOURCE = tuple(
    map(
        getsource,
        (
            parse_docx,
            _warn_referenced_parts,
            _ParseState,
            create_docx_adapter,
            docx_profile,
            _validate_package,
            _validate_member_streams,
            _validate_renderer_inputs,
            _directory_bounds,
            _validate_member,
            _main_document,
            _default_styles_document,
            _styles_document,
            _part_key,
            _member_for_name,
            _paragraph_text,
            _text_token,
            _select_alternate_content,
            _top_level_paragraph,
            _cell_text,
            _content_items,
            _parse_table,
            _grid_span,
            _grid_before,
            _parse_styles,
            _outline_level,
            _style_level,
            _paragraph_level,
        ),
    )
)
