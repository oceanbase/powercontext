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

"""Bounded text and table extraction from a Transitional PPTX package."""

from __future__ import annotations

import io
import posixpath
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.metadata import version
from string import ascii_lowercase, ascii_uppercase
from xml.etree.ElementTree import Element, ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo
from zlib import error as ZlibError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import iterparse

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
    PreflightCounts,
    ResourceLimits,
    SlideLocator,
    Span,
)

_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_DRAWING = "http://schemas.openxmlformats.org/drawingml/2006"
_TABLE_URI = f"{_DRAWING}/table"
_EXTENDED_CHART_REL = "http://schemas.microsoft.com/office/2014/relationships/chartEx"
_GRAPHIC_FEATURES = {
    f"{_DRAWING}/chart": "chart",
    "http://schemas.microsoft.com/office/drawing/2014/chartex": "chart",
    f"{_DRAWING}/diagram": "smartart",
    f"{_DRAWING}/picture": "image",
    "http://schemas.openxmlformats.org/presentationml/2006/ole": "embedded_object",
}
_RELATION_FEATURES = {
    f"{_OFFICE_REL}/{kind}": feature
    for kind, feature in (
        ("notesSlide", "notes"),
        ("chart", "chart"),
        ("diagramData", "smartart"),
        ("diagramLayout", "smartart"),
        ("diagramColors", "smartart"),
        ("diagramQuickStyle", "smartart"),
        ("image", "image"),
        ("oleObject", "embedded_object"),
        ("package", "embedded_object"),
        ("audio", "media"),
        ("video", "media"),
    )
}
_RELATION_FEATURES[_EXTENDED_CHART_REL] = "chart"
_RELATION_FEATURES["http://schemas.microsoft.com/office/2007/relationships/media"] = "media"

_MAX_MEMBERS = 8_192
_MAX_DIRECTORY_BYTES = 4 * 1024 * 1024
_MAX_XML_BYTES = 8 * 1024 * 1024
_MAX_XML_DEPTH = 64
_MAX_XML_ELEMENTS = 100_000
_MAX_BLOCKS = 40_000
_MAX_SHAPE_DEPTH = 16  # SlideLocator shape_path budget.
_MAX_TABLE_AXIS = 1_000  # Office DrawingML table compatibility limit.
_OPC_CASE = str.maketrans(ascii_uppercase, ascii_lowercase)
_CAPABILITY = FormatCapability(
    format="pptx",
    extensions=(".pptx",),
    limits=ResourceLimits(input_bytes=50_000_000, expanded_bytes=256 * 1024 * 1024, extracted_chars=2_000_000),
)


def _check_directory(data: bytes) -> None:
    # Bound the central directory before ZipFile allocates its index. This reader
    # supports single-disk ZIP and requires the directory to end at the ZIP end record.
    end = data.rfind(b"PK\x05\x06", max(0, len(data) - 65_557))
    if end < 0 or len(data) - end < 22:
        raise ContentError("Invalid PPTX ZIP directory")  # noqa: TRY003
    disk, directory_disk, disk_count, count, size, offset, comment = struct.unpack_from("<4H2IH", data, end + 4)
    zip64_locator = end >= 20 and data[end - 20 : end - 16] == b"PK\x06\x07"
    if disk or directory_disk or disk_count != count or zip64_locator:
        raise ContentError("Unsupported PPTX ZIP layout")  # noqa: TRY003
    if count > _MAX_MEMBERS or size > _MAX_DIRECTORY_BYTES:
        raise ContentError("PPTX ZIP directory exceeds the resource limit")  # noqa: TRY003
    if offset + size != end or end + 22 + comment != len(data):
        raise ContentError("Invalid PPTX ZIP directory")  # noqa: TRY003
    _check_directory_entries(data, offset, end, count)


def _check_directory_entries(data: bytes, offset: int, end: int, expected: int) -> None:
    count = 0
    while offset < end:
        if offset + 46 > end or data[offset : offset + 4] != b"PK\x01\x02":
            raise ContentError("Invalid PPTX ZIP directory entry")  # noqa: TRY003
        name, extra, comment = struct.unpack_from("<3H", data, offset + 28)
        offset += 46 + name + extra + comment
        count += 1
        if count > _MAX_MEMBERS:
            raise ContentError("PPTX ZIP directory exceeds the resource limit")  # noqa: TRY003
    if offset != end or count != expected:
        raise ContentError("Invalid PPTX ZIP member count")  # noqa: TRY003


def _index_members(archive: ZipFile, limits: ResourceLimits) -> dict[str, ZipInfo]:
    members = archive.infolist()
    if limits.expanded_bytes is not None and sum(member.file_size for member in members) > limits.expanded_bytes:
        raise ContentError("PPTX ZIP exceeds the expanded byte limit")  # noqa: TRY003
    index: dict[str, ZipInfo] = {}
    for member in members:
        name = member.orig_filename
        if any(part in {"", ".", ".."} for part in name.removesuffix("/").split("/")) or any(
            char in name for char in ("\\", "\x00", ":")
        ):
            raise ContentError("Invalid PPTX package part name")  # noqa: TRY003
        if member.flag_bits & 1:
            raise ContentError("Encrypted PPTX ZIP entries are unsupported")  # noqa: TRY003
        if member.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
            raise ContentError("Unsupported PPTX ZIP compression")  # noqa: TRY003
        key = member.filename.translate(_OPC_CASE)
        if key in index:
            raise ContentError("Duplicate PPTX package part")  # noqa: TRY003
        index[key] = member
    return index


@dataclass(frozen=True)
class _Package:
    archive: ZipFile
    members: dict[str, ZipInfo]

    def getinfo(self, name: str) -> ZipInfo:
        # OPC part names compare case-insensitively in ASCII. Open the actual
        # ZipInfo so relationship spelling never becomes a ZIP lookup key.
        return self.members[name.translate(_OPC_CASE)]


@contextmanager
def _open_package(data: bytes, limits: ResourceLimits) -> Iterator[_Package]:
    if len(data) > limits.input_bytes:
        raise ContentError(f"File exceeds {limits.input_bytes} bytes")  # noqa: TRY003
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise ContentError("Encrypted or legacy Office packages are unsupported")  # noqa: TRY003
    _check_directory(data)
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            yield _Package(archive, _index_members(archive, limits))
    except (BadZipFile, EOFError, KeyError, OSError, RuntimeError, UnicodeError, ZlibError) as error:
        raise ContentError("Invalid PPTX package or missing part") from error  # noqa: TRY003


def _read_xml(package: _Package, name: str, root_tag: str) -> Element:
    info = package.getinfo(name)
    if info.is_dir() or info.file_size > _MAX_XML_BYTES:
        raise ContentError("PPTX XML part exceeds the size limit or is not a file")  # noqa: TRY003
    depth = count = 0
    try:
        with package.archive.open(info) as part:
            events = iterparse(
                part, events=("start", "end"), forbid_dtd=True, forbid_entities=True, forbid_external=True
            )
            for event, _ in events:
                if event == "start":
                    depth += 1
                    count += 1
                    if depth > _MAX_XML_DEPTH or count > _MAX_XML_ELEMENTS:
                        break
                else:
                    depth -= 1
            root = events.root
    except (ParseError, DefusedXmlException, LookupError, ValueError) as error:
        raise ContentError("Invalid or unsafe PPTX XML") from error  # noqa: TRY003
    if depth > _MAX_XML_DEPTH or count > _MAX_XML_ELEMENTS:
        raise ContentError("PPTX XML exceeds the structure limit")  # noqa: TRY003
    if root is None or root.tag != root_tag:
        raise ContentError("Unexpected PPTX XML document type")  # noqa: TRY003
    return root


def _relationships(package: _Package, name: str) -> dict[str, Element]:
    root = _read_xml(package, name, f"{_PACKAGE_REL}Relationships")
    result = {}
    for relation in root.findall(f"{_PACKAGE_REL}Relationship"):
        relation_id = relation.get("Id")
        if not relation_id or relation_id in result:
            raise ContentError("Invalid or duplicate PPTX relationship ID")  # noqa: TRY003
        result[relation_id] = relation
    return result


def _relationship_part(source: str) -> str:
    folder, name = posixpath.split(source)
    return posixpath.join(folder, "_rels", f"{name}.rels")


def _target(source: str, relation: Element) -> str:
    target = relation.get("Target", "")
    if (
        relation.get("TargetMode") not in (None, "Internal")
        or not target
        or len(target) > 4_096
        or target.startswith("//")
        or target.endswith("/")
        or any(char in target for char in (":", "?", "#", "%", "\\"))
        or any(ord(char) < 32 for char in target)
    ):
        raise ContentError("Unsupported PPTX relationship target")  # noqa: TRY003
    part = posixpath.normpath(target[1:] if target.startswith("/") else posixpath.join(source, target))
    if part in {".", ".."} or part.startswith("../"):
        raise ContentError("PPTX relationship target escapes the package")  # noqa: TRY003
    return part


def _slide_parts(package: _Package) -> list[str]:
    _read_xml(package, "[Content_Types].xml", "{http://schemas.openxmlformats.org/package/2006/content-types}Types")
    roots = [
        relation
        for relation in _relationships(package, "_rels/.rels").values()
        if relation.get("Type") == f"{_OFFICE_REL}/officeDocument"
    ]
    if len(roots) != 1:
        raise ContentError("PPTX must identify one presentation part")  # noqa: TRY003
    main = _target("", roots[0])
    presentation = _read_xml(package, main, f"{_P}presentation")
    slide_ids = presentation.findall(f"{_P}sldIdLst/{_P}sldId")
    if not slide_ids:
        return []
    folder = posixpath.dirname(main)
    relations = _relationships(package, _relationship_part(main))
    parts = []
    for slide_id in slide_ids:
        relation = relations.get(slide_id.get(f"{{{_OFFICE_REL}}}id", ""))
        if relation is None or relation.get("Type") != f"{_OFFICE_REL}/slide":
            raise ContentError("PPTX slide has no slide relationship")  # noqa: TRY003
        part = package.getinfo(_target(folder, relation))
        if part.is_dir():
            raise ContentError("PPTX slide relationship points to a directory")  # noqa: TRY003
        parts.append(part.filename)
    if len(set(parts)) != len(parts):
        raise ContentError("Duplicate PPTX slide reference")  # noqa: TRY003
    return parts


def _count(data: bytes, limits: ResourceLimits) -> PreflightCounts:
    with _open_package(data, limits) as package:
        return PreflightCounts(slides=len(_slide_parts(package)))


def _text(body: Element | None) -> str:
    if body is None:
        return ""
    return "\n".join(
        "".join(
            "\n" if item.tag == f"{_A}br" else item.findtext(f"{_A}t", "")
            for item in paragraph
            if item.tag in (f"{_A}r", f"{_A}fld", f"{_A}br")
        )
        for paragraph in body.findall(f"{_A}p")
    )


def _slide_tree(package: _Package, part: str) -> Element:
    slide = _read_xml(package, part, f"{_P}sld")
    tree = slide.find(f"{_P}cSld/{_P}spTree")
    if tree is None:
        raise ContentError("PPTX slide has no shape tree")  # noqa: TRY003
    return tree


def _shapes(tree: Element, parent: tuple[int, ...] = ()) -> Iterator[tuple[tuple[int, ...], Element]]:
    drawings = (shape for shape in tree if shape.tag not in (f"{_P}nvGrpSpPr", f"{_P}grpSpPr", f"{_P}extLst"))
    for index, shape in enumerate(drawings):
        path = (*parent, index)
        if len(path) > _MAX_SHAPE_DEPTH:
            raise ContentError("PPTX shape nesting exceeds the locator depth limit")  # noqa: TRY003
        if shape.tag == f"{_P}grpSp":
            yield from _shapes(shape, path)
        else:
            yield path, shape


def _merge_flag(cell: Element, name: str) -> bool:
    flag = cell.get(name, "0")
    if flag not in ("0", "1", "false", "true"):
        raise ContentError("Invalid PPTX table merge flag")  # noqa: TRY003
    return flag in ("1", "true")


def _cell_extent(cell: Element, attribute: str, start: int, limit: int) -> int:
    try:
        end = start + int(cell.get(attribute, "1"))
    except ValueError as error:
        raise ContentError("Invalid PPTX table cell span") from error  # noqa: TRY003
    if not start < end <= limit:
        raise ContentError("PPTX table cell span exceeds its grid")  # noqa: TRY003
    return end


def _table_grid(table: Element | None) -> tuple[list[Element], int]:
    if table is None:
        raise ContentError("PPTX graphic frame has no table")  # noqa: TRY003
    rows = table.findall(f"{_A}tr")
    width = len(table.findall(f"{_A}tblGrid/{_A}gridCol"))
    if not (1 <= len(rows) <= _MAX_TABLE_AXIS and 1 <= width <= _MAX_TABLE_AXIS):
        raise ContentError("Invalid PPTX table grid size")  # noqa: TRY003
    return rows, width


def _table_text(table: Element | None, slide: int, path: tuple[int, ...]) -> Iterator[tuple[str, SlideLocator]]:
    rows, width = _table_grid(table)
    # Office writes a physical cell at every grid position, including merge
    # continuations. Track the anchor and ending row of the active merge per column.
    active: list[tuple[int, int, int] | None] = [None] * width
    for row, element in enumerate(rows):
        cells = element.findall(f"{_A}tc")
        if len(cells) != width:
            raise ContentError("PPTX table row does not match its grid")  # noqa: TRY003
        for column, cell in enumerate(cells):
            flags = (_merge_flag(cell, "hMerge"), _merge_flag(cell, "vMerge"))
            anchor = active[column]
            if anchor is not None and row < anchor[2]:
                if flags != (anchor[1] < column, anchor[0] < row):
                    raise ContentError("Invalid PPTX table merge continuation")  # noqa: TRY003
                continue
            if any(flags):
                raise ContentError("Invalid PPTX table merge continuation")  # noqa: TRY003
            row_end = _cell_extent(cell, "rowSpan", row, len(rows))
            column_end = _cell_extent(cell, "gridSpan", column, width)
            if any(other is not None and row < other[2] for other in active[column:column_end]):
                raise ContentError("Overlapping PPTX table merges")  # noqa: TRY003
            active[column:column_end] = [(row, column, row_end)] * (column_end - column)
            text = _text(cell.find(f"{_A}txBody"))
            if text.strip():
                yield (
                    text,
                    SlideLocator(
                        slide=slide,
                        shape_path=path,
                        rows=Span(start=row, end=row_end),
                        columns=Span(start=column, end=column_end),
                    ),
                )


def _slide_text(tree: Element, slide: int, gaps: dict[str, SlideLocator]) -> Iterator[tuple[str, SlideLocator]]:
    for path, shape in _shapes(tree):
        if shape.tag == f"{_P}sp":
            text = _text(shape.find(f"{_P}txBody"))
            if text.strip():
                yield text, SlideLocator(slide=slide, shape_path=path)
            continue
        if shape.tag == f"{_P}cxnSp":
            continue
        feature = "pptx_shape"
        if shape.tag == f"{_P}pic":
            feature = "image"
        elif shape.tag == f"{_P}graphicFrame":
            graphic = shape.find(f"{_A}graphic/{_A}graphicData")
            if graphic is None:
                raise ContentError("PPTX graphic frame has no graphic data")  # noqa: TRY003
            uri = graphic.get("uri", "")
            if uri == _TABLE_URI:
                yield from _table_text(graphic.find(f"{_A}tbl"), slide, path)
                continue
            feature = _GRAPHIC_FEATURES.get(uri, feature)
        if feature not in gaps:
            gaps[feature] = SlideLocator(slide=slide, shape_path=path)


def _related_gaps(package: _Package, part: str, slide: int, gaps: dict[str, SlideLocator]) -> None:
    relation_part = _relationship_part(part)
    try:
        package.getinfo(relation_part)
    except KeyError:
        return
    folder = posixpath.dirname(part)
    for relation in _relationships(package, relation_part).values():
        feature = _RELATION_FEATURES.get(relation.get("Type", ""))
        if feature is None:
            continue
        # Linked objects are reported without dereferencing them. Validate
        # internal part names and existence without opening unsupported payloads.
        if relation.get("TargetMode") != "External" and package.getinfo(_target(folder, relation)).is_dir():
            raise ContentError("PPTX object relationship points to a directory")  # noqa: TRY003
        if feature not in gaps:
            gaps[feature] = SlideLocator(slide=slide)


def _extract(package: _Package, parts: list[str], limits: ResourceLimits) -> ParserOutput:
    blocks = []
    warnings = {}
    covered = chars = 0
    for slide, part in enumerate(parts):
        start = len(blocks)
        gaps: dict[str, SlideLocator] = {}
        for text, locator in _slide_text(_slide_tree(package, part), slide, gaps):
            chars += len(text)
            if limits.extracted_chars is not None and chars > limits.extracted_chars:
                raise ContentError("PPTX text exceeds the extraction limit")  # noqa: TRY003
            if len(blocks) >= _MAX_BLOCKS:
                raise ContentError("PPTX block count exceeds the extraction limit")  # noqa: TRY003
            blocks.append(ParsedBlock(text=text, locator=locator))
        _related_gaps(package, part, slide, gaps)
        # One representative anchor per feature keeps warnings bounded even
        # when a gap recurs. Every affected slide still reduces coverage.
        for feature, locator in gaps.items():
            if feature not in warnings:
                warnings[feature] = ParseWarning(code="unsupported_content", feature=feature, locator=locator)
        if len(blocks) == start:
            warnings.setdefault(
                "empty", ParseWarning(code="no_text", feature="pptx_slide", locator=SlideLocator(slide=slide))
            )
        elif not gaps:
            covered += 1
    if not blocks:
        raise ContentError("PPTX contains no extractable shape text")  # noqa: TRY003
    return ParserOutput(
        tuple(blocks), Coverage(unit="slide", covered=covered, total=len(parts), warnings=tuple(warnings.values()))
    )


def _parse(data: bytes, limits: ResourceLimits) -> ParserOutput:
    with _open_package(data, limits) as package:
        return _extract(package, _slide_parts(package), limits)


def _profile() -> ParserProfile:
    return ParserProfile(
        parser="pptx-xml",
        version="2",
        config_digest=identity(
            version("defusedxml"),
            _CAPABILITY.limits.model_dump(mode="json"),
            _MAX_MEMBERS,
            _MAX_DIRECTORY_BYTES,
            _MAX_XML_BYTES,
            _MAX_XML_DEPTH,
            _MAX_XML_ELEMENTS,
            _MAX_BLOCKS,
            _MAX_SHAPE_DEPTH,
            _MAX_TABLE_AXIS,
        ),
    )


# The standalone adapter reports the exact slide total. Worker policy owns the product limit.
PPTX_ADAPTER = ParserAdapter(_CAPABILITY, _profile, _parse, count=_count)
