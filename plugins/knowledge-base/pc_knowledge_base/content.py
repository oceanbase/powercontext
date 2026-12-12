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

"""Local immutable snapshots, Markdown/OCR parsing and structural chunking."""

from __future__ import annotations

import hashlib
import io
import json
import os
import posixpath
import re
from bisect import bisect_right
from collections import Counter, defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from importlib.metadata import version
from inspect import getsource
from pathlib import Path, PurePosixPath
from typing import Annotated, NotRequired, TypedDict
from urllib.parse import unquote
from uuid import uuid4

from markdown_it import MarkdownIt
from markdown_it.rules_inline import link as parse_inline_link
from PIL import Image
from pydantic import Field, FiniteFloat, TypeAdapter

from pc_knowledge_base.models import identity
from pc_knowledge_base.parser_contract import (
    ContentError,
    Coverage,
    FormatCapability,
    ImageLocator,
    LineLocator,
    Locator,
    ParsedBlock,
    ParsedDocument,
    ParserAdapter,
    ParserOutput,
    ParserProfile,
    ParseWarning,
    Point,
    ResourceLimits,
    Span,
    build_parser_registry,
    serialize_context_locator,
)

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
OCR_ASSETS = {
    "config.yaml": "06623941e188461a0bc263fe16175cb5e5f6f6b01f4387e546d3a741569fc021",
    "models/PP-OCRv6_det_small.onnx": "090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f",
    "models/ch_ppocr_mobile_v2.0_cls_mobile.onnx": "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c",
    "models/PP-OCRv6_rec_small.onnx": "6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884",
}
_MARKDOWN = FormatCapability(
    format="markdown", extensions=(".md", ".markdown"), limits=ResourceLimits(input_bytes=MAX_FILE_BYTES)
)
_IMAGE_LIMITS = ResourceLimits(input_bytes=MAX_FILE_BYTES, pixels=MAX_IMAGE_PIXELS)
_IMAGE_CAPABILITIES = (
    FormatCapability(format="jpeg", extensions=(".jpg", ".jpeg"), limits=_IMAGE_LIMITS, ocr=True),
    FormatCapability(format="png", extensions=(".png",), limits=_IMAGE_LIMITS, ocr=True),
    FormatCapability(format="webp", extensions=(".webp",), limits=_IMAGE_LIMITS, ocr=True),
)


def relative_path(value):
    if "\x00" in value:
        raise ContentError("File paths must not contain null characters")  # noqa: TRY003
    path = PurePosixPath(value)
    if not value or "\\" in value or path.is_absolute() or any(p in {"", ".", ".."} for p in value.split("/")):
        raise ContentError("Use a nonempty normalized relative path")  # noqa: TRY003
    if path.suffix.lower() not in EXTENSIONS:
        raise ContentError("Only Markdown and standalone PNG, JPEG and WebP images are supported")  # noqa: TRY003
    if len(value) > 1024:
        raise ContentError("Relative path is too long")  # noqa: TRY003
    return str(path)


class Snapshots:
    def __init__(self, root, allowed_roots):
        import opendal

        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.operator = opendal.Operator("fs", root=str(self.root))
        self.allowed_roots = tuple(Path(p).expanduser().resolve() for p in allowed_roots)

    def local(self, root, path):
        if "\x00" in root:
            raise ContentError("Import roots must not contain null characters")  # noqa: TRY003
        base = Path(root).expanduser().resolve(strict=True)
        if not any(base == allowed or base.is_relative_to(allowed) for allowed in self.allowed_roots):
            raise ContentError("Directory is outside the configured import roots")  # noqa: TRY003
        path = relative_path(path)
        # Anchor at the filesystem root, then open every directory without following links.
        # Opening `base` as one pathname would resolve it again after the containment check.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(base.anchor, flags)
        try:
            for part in base.parts[1:]:
                next_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            parts = path.split("/")
            for part in parts[:-1]:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            with os.fdopen(file_fd, "rb") as stream:
                data = stream.read(MAX_FILE_BYTES + 1)
        finally:
            os.close(fd)
        if len(data) > MAX_FILE_BYTES:
            raise ContentError("File exceeds 16 MiB")  # noqa: TRY003
        return data, str(base / path), identity("local", str(base))

    def save(self, data):
        if len(data) > MAX_FILE_BYTES:
            raise ContentError("File exceeds 16 MiB")  # noqa: TRY003
        digest = hashlib.sha256(data).hexdigest()
        key = f"sha256/{digest[:2]}/{digest}"
        # The operator's atomic-write directory prevents readers observing partial snapshots.
        temporary = f"temporary/{uuid4().hex}"
        self.operator.write(temporary, data)
        self.operator.create_dir(f"sha256/{digest[:2]}/")
        self.operator.rename(temporary, key)
        return key, digest

    def read(self, key, digest):
        if key != f"sha256/{digest[:2]}/{digest}":
            raise ContentError("Invalid snapshot reference")  # noqa: TRY003
        data = self.operator.read(key)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ContentError("Snapshot checksum mismatch")  # noqa: TRY003
        return data


def markdown_blocks(text):
    # CommonMark counts only CR, LF and CRLF as line endings. Preserve their original bytes.
    lines = io.StringIO(text, newline="").readlines()
    headings = []
    blocks = []
    covered = -1
    environment = {}
    markdown = MarkdownIt("commonmark", {"store_labels": True}).enable("table")
    parsed = markdown.parse(text, environment)
    for i, token in enumerate(parsed):
        if token.map is None or token.map[0] < covered or token.nesting == -1:
            continue
        if token.type == "heading_open":
            level = int(token.tag[1:])
            # A missing heading level does not create a parent. Atomic blocks already
            # covered above must not change the outline of subsequent document blocks.
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, parsed[i + 1].content))
        if token.type in {
            "paragraph_open",
            "heading_open",
            "fence",
            "code_block",
            "table_open",
            "html_block",
            "blockquote_open",
            "bullet_list_open",
            "ordered_list_open",
        }:
            start, end = token.map
            source = "".join(lines[start:end])
            blocks.append(
                ParsedBlock(
                    text=source.rstrip(),
                    heading_path=tuple(title for _, title in headings),
                    locator=LineLocator(lines=Span(start=start, end=end)),
                    references=tuple(required_references(source, environment).items()),
                )
            )
            covered = end
    return blocks


def required_references(text, environment):
    """Keep definitions needed to render an extracted block independently."""
    markdown = MarkdownIt("commonmark", {"store_labels": True}).enable("table")
    references = environment.get("references", {})
    required = {}

    def visit(tokens):
        for token in tokens:
            if label := token.meta.get("label"):
                reference = references[label]
                # Markdown-it has already normalized/validated the destination. Escape
                # titles for a standalone definition, including multiline titles.
                title = reference["title"].replace("\\", "\\\\").replace('"', '\\"')
                required[label] = f'[{label}]: <{reference["href"]}> "{title}"'
            visit(token.children or [])

    visit(markdown.parse(text, {"references": references}))
    return required


def parse_markdown(data):
    try:
        return markdown_blocks(data.decode("utf-8-sig"))
    except UnicodeDecodeError as error:
        raise ContentError("Markdown must be UTF-8") from error  # noqa: TRY003


def parse_image(data, pixel_limit):
    import numpy as np
    from rapidocr import RapidOCR
    from rapidocr.utils.output import RapidOCROutput

    with Image.open(io.BytesIO(data)) as source:
        if pixel_limit is not None and source.width * source.height > pixel_limit:
            raise ContentError("Image exceeds 25 million pixels")  # noqa: TRY003
        if source.has_transparency_data:
            rgba = source.convert("RGBA")
            rgb = Image.new("RGB", source.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
        else:
            rgb = source.convert("RGB")
        image = np.asarray(rgb)[:, :, ::-1]
    result = RapidOCR()(image)
    if not isinstance(result, RapidOCROutput):
        raise TypeError("OCR must return detection and recognition results")  # noqa: TRY003
    if not result.txts or not any(value.strip() for value in result.txts):
        raise ContentError("Image contains no recognized text")  # noqa: TRY003
    if result.boxes is None or result.scores is None:
        raise RuntimeError("OCR returned incomplete geometry")  # noqa: TRY003
    blocks = []
    height, width = image.shape[:2]
    # OCR reading order is retained. Escape leading Markdown syntax to avoid inventing headings.
    for index, (value, box, score) in enumerate(zip(result.txts, result.boxes, result.scores, strict=True)):
        value = value.replace("\n", " ")
        markdown = value if not value.startswith(("#", "-", ">", "*")) else "\\" + value
        blocks.append(
            ParsedBlock(
                text=markdown,
                locator=ImageLocator.from_pixels(index, width, height, box.tolist(), float(score)),
            )
        )
    return blocks


def markdown_profile() -> ParserProfile:
    return ParserProfile(
        parser="markdown-it-py",
        version=version("markdown-it-py"),
        config_digest=identity(version("mdurl"), _MARKDOWN_ADAPTER_SOURCE),
    )


def image_profile() -> ParserProfile:
    return ParserProfile(
        parser="rapidocr",
        version=version("rapidocr"),
        model_digest=identity({name: digest for name, digest in OCR_ASSETS.items() if name.endswith(".onnx")}),
        config_digest=identity(
            OCR_ASSETS,
            _IMAGE_ADAPTER_SOURCE,
            *(
                (name, version(name))
                for name in (
                    "pillow",
                    "onnxruntime",
                    "opencv-python-headless",
                    "numpy",
                    "pyclipper",
                    "shapely",
                    "omegaconf",
                    "pyyaml",
                )
            ),
        ),
    )


def markdown_output(data: bytes, limits: ResourceLimits) -> ParserOutput:
    blocks = tuple(parse_markdown(data))
    return ParserOutput(blocks, Coverage(unit="block", covered=len(blocks), total=len(blocks)))


def image_output(data: bytes, limits: ResourceLimits) -> ParserOutput:
    try:
        blocks = tuple(parse_image(data, limits.pixels))
    except (OSError, Image.DecompressionBombError) as error:
        raise ContentError("Image is invalid or exceeds the decoded pixel limit") from error  # noqa: TRY003
    return ParserOutput(
        blocks,
        Coverage(
            unit="block",
            covered=len(blocks),
            warnings=(ParseWarning(code="coverage_unknown", feature="unrecognized_image_content"),),
        ),
    )


_MARKDOWN_ADAPTER_SOURCE = tuple(
    map(getsource, (markdown_output, parse_markdown, markdown_blocks, required_references))
)
_IMAGE_ADAPTER_SOURCE = tuple(map(getsource, (image_output, parse_image, ImageLocator.from_pixels)))

PARSERS = build_parser_registry((
    ParserAdapter(_MARKDOWN, markdown_profile, markdown_output),
    *(ParserAdapter(capability, image_profile, image_output) for capability in _IMAGE_CAPABILITIES),
))
CAPABILITIES = {extension: adapter.capability for extension, adapter in PARSERS.items()}
EXTENSIONS = set(PARSERS)


def parser_for(path: str) -> ParserAdapter:
    extension = PurePosixPath(path).suffix.lower()
    try:
        return PARSERS[extension]
    except KeyError:
        raise ContentError("Only Markdown and standalone PNG, JPEG and WebP images are supported") from None  # noqa: TRY003


def parser_profile(path: str) -> ParserProfile:
    return parser_for(path).profile()


def parse_document(data: bytes, path: str) -> ParsedDocument:
    return parser_for(path).parse_document(data)


def parse(data, path, config):
    return chunk_document(parse_document(data, path), config, structured=False)


def legacy_location(locator: Locator, *, legacy_lines: bool):
    if legacy_lines and isinstance(locator, LineLocator):
        return {"line_start": locator.lines.start + 1, "line_end": locator.lines.end}
    if isinstance(locator, ImageLocator):
        return {
            "ocr_block": locator.index,
            "polygon": [list(point) for point in locator.region.native_polygon],
            "confidence": locator.confidence,
            "image_width": int(locator.region.bounds[2]),
            "image_height": int(locator.region.bounds[3]),
        }
    return {}


_LEGACY_POINT = Annotated[list[FiniteFloat], Field(min_length=2, max_length=2)]
_LEGACY_POLYGON = TypeAdapter(Annotated[list[_LEGACY_POINT], Field(min_length=3, max_length=16)])


def project_legacy_chunk_locator(location: dict[str, object]) -> dict[str, object]:
    """Translate the persisted Markdown or image locator for agent context."""

    projection: dict[str, object] = {}
    start, end = location.get("block_char_start"), location.get("block_char_end")
    if type(start) is int and type(end) is int and 0 <= start < end < 2**31:
        projection.update(block_char_start=start, block_char_end=end)
    try:
        line_start, line_end = location.get("line_start"), location.get("line_end")
        if type(line_start) is int and type(line_end) is int and line_start >= 1:
            locator: LineLocator | ImageLocator = LineLocator(lines=Span(start=line_start - 1, end=line_end))
        else:
            index, width, height = (location.get(key) for key in ("ocr_block", "image_width", "image_height"))
            if type(index) is not int or type(width) is not int or type(height) is not int:
                return projection
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                return projection
            polygon = _LEGACY_POLYGON.validate_python(location.get("polygon"), strict=True)
            points: tuple[Point, ...] = tuple((x, y) for x, y in polygon)
            confidence = location.get("confidence")
            if not isinstance(confidence, (int, float)) or isinstance(confidence, bool) or not 0 <= confidence <= 1:
                confidence = None
            locator = ImageLocator.from_pixels(index, width, height, points, confidence=confidence)
        projection["source_locator"] = json.loads(serialize_context_locator(locator))
    except (ValueError, OverflowError):
        # An incomplete historical locator must not hide the cited chunk.
        pass
    return projection


_DOTTED_ID_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)(?![A-Za-z0-9_])")
_SNAKE_ID_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+)(?![A-Za-z0-9_])")
_NUMERIC_ID_RE = re.compile(r"(?<![A-Za-z0-9_])(\d{3,})(?![A-Za-z0-9_])")
_EXTERNAL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_HEADING_ONLY_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+|$)")
_MAX_INDEX_PREFIX_CHARS = 120
_COMMONMARK_MD = MarkdownIt("commonmark")
_TABLE_MD = MarkdownIt("commonmark").enable("table")


@dataclass(frozen=True)
class TableBlock:
    """Format-agnostic tabular block shared by Markdown and future CSV/XLSX parsers."""

    table_id: str
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    heading_path: tuple[str, ...]
    locator: dict[str, object]


def identifier_token(value: str) -> str:
    """Encode an identifier into a 14-char pure [a-z0-9] token immune to FTS5/OB splitting."""
    digest = hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()[:12]
    return f"id{digest}"


def extract_identifiers(text: str) -> list[str]:
    """Extract normalized identifiers (dotted names, snake_case, 3+ digit IDs) preserving order."""
    seen: set[str] = set()
    ordered: list[str] = []
    for pattern in (_DOTTED_ID_RE, _SNAKE_ID_RE, _NUMERIC_ID_RE):
        for match in pattern.finditer(text):
            raw = match.group(1).strip().lower()
            if raw and raw not in seen:
                seen.add(raw)
                ordered.append(raw)
    return ordered


def extract_high_confidence_identifiers(text: str, *, limit: int = 5) -> list[str]:
    """Extract high-confidence structured identifiers (dotted names or >=6-char snake_case)."""
    seen: set[str] = set()
    ordered: list[str] = []
    dotted_spans = [match.span(1) for match in _DOTTED_ID_RE.finditer(text)]
    for match in _DOTTED_ID_RE.finditer(text):
        raw = match.group(1).strip().lower()
        if raw and raw not in seen:
            seen.add(raw)
            ordered.append(raw)
            if len(ordered) >= limit:
                return ordered
    for match in _SNAKE_ID_RE.finditer(text):
        raw = match.group(1).strip().lower()
        if len(raw) >= 6 and raw not in seen:
            if any(start <= match.start(1) < end for start, end in dotted_spans):
                continue
            seen.add(raw)
            ordered.append(raw)
            if len(ordered) >= limit:
                return ordered
    return ordered


def extract_anchor_identifier(anchor_text: str) -> str:
    """Extract the primary identifier from a Markdown link anchor."""
    ids = extract_identifiers(anchor_text)
    return ids[0] if ids else ""


def _trim_prefix(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    head = max(1, limit // 2 - 2)
    tail = max(1, limit - head - 3)
    return f"{value[:head]}...{value[-tail:]}"


def build_index_text(relative_doc_path: str, doc_title: str, heading_path: list[str], chunk_text: str) -> str:
    """Construct language-neutral context-enriched index_text within a bounded prefix budget."""
    path_part = _trim_prefix(relative_doc_path, 48) if relative_doc_path else ""
    title_part = _trim_prefix(doc_title, 36) if doc_title else ""
    section_part = _trim_prefix(" > ".join(heading_path), 40) if heading_path else ""
    header_lines = []
    if path_part or title_part:
        header_lines.append(" | ".join(part for part in (path_part, title_part) if part))
    if section_part:
        header_lines.append(section_part)
    prefix = "\n".join(header_lines)
    if len(prefix) > _MAX_INDEX_PREFIX_CHARS:
        prefix = _trim_prefix(prefix, _MAX_INDEX_PREFIX_CHARS)
    return f"{prefix}\n{chunk_text}" if prefix else chunk_text


def index_text_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _is_heading_only(text: str) -> bool:
    if "\n" not in text and "\r" not in text:
        return bool(_HEADING_ONLY_RE.match(text))
    if not re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", text.splitlines()[-1]):
        return False
    tokens = _COMMONMARK_MD.parse(text, {})
    return bool(tokens and tokens[0].type == "heading_open" and tokens[-1].type == "heading_close")


def _parse_table_from_markdown(  # noqa: C901
    text: str, table_id: str, heading_path: tuple[str, ...], locator: dict[str, object]
) -> TableBlock | None:
    if "|" not in text or ("\n" not in text and "\r" not in text):
        return None
    parsed = _TABLE_MD.parse(text, {})
    if not parsed or parsed[0].type != "table_open":
        return None
    headers: list[str] = []
    rows: list[tuple[str, ...]] = []
    in_head = False
    in_body = False
    current_row: list[str] | None = None
    for tok in parsed[1:]:
        if tok.type == "table_close":
            break
        if tok.type == "thead_open":
            in_head = True
        elif tok.type == "thead_close":
            in_head = False
        elif tok.type == "tbody_open":
            in_body = True
        elif tok.type == "tbody_close":
            in_body = False
        elif tok.type == "tr_open":
            current_row = []
        elif tok.type == "tr_close" and current_row is not None:
            if in_head:
                headers = current_row
            elif in_body:
                rows.append(tuple(current_row))
            current_row = None
        elif tok.type == "inline" and current_row is not None:
            current_row.append(tok.content.strip())
    if not headers or not rows:
        return None
    return TableBlock(
        table_id=table_id,
        headers=tuple(headers),
        rows=tuple(rows),
        heading_path=heading_path,
        locator=dict(locator),
    )


def _format_table_row(cells: tuple[str, ...]) -> str:
    return "| " + " | ".join(cell.replace("|", r"\|") for cell in cells) + " |"


def _format_table_header(headers: tuple[str, ...]) -> str:
    sep = "| " + " | ".join(":---" for _ in headers) + " |"
    return f"{_format_table_row(headers)}\n{sep}"


def _oversized_row_cells(headers: tuple[str, ...], row: tuple[str, ...], maximum: int) -> list[tuple[str, str]]:
    limit = max(8, min(32, maximum // 6))
    names = [headers[i] if i < len(headers) else f"col{i}" for i in range(len(row))]
    if all(len(name) <= limit for name in names):
        return list(zip(names, row, strict=True))

    # Keep full column names in searchable evidence. If the label itself takes
    # too much of the row budget, split it with its value under a stable ordinal.
    cells = []
    for index, (name, value) in enumerate(zip(names, row, strict=True), start=1):
        if len(name) <= maximum // 3:
            cells.append((name, value))
        else:
            cells.append((f"Column {index}", f"{name}: {value}"))
    return cells


def _split_oversized_row(
    headers: tuple[str, ...],
    row: tuple[str, ...],
    maximum: int,
    row_id: str,
) -> list[tuple[str, int, int]]:
    """Split an oversized single table row with bounded header prefixes and guaranteed progress."""
    max_anchor = max(16, maximum // 3)
    cells = _oversized_row_cells(headers, row, maximum)
    pairs = [f"{label}: {value}" for label, value in cells]
    anchor = pairs[0] if len(row) > 1 and len(pairs[0]) <= max_anchor else ""
    if anchor and len(anchor) + len(pairs[1]) + 3 <= max_anchor:
        anchor = f"{anchor} | {pairs[1]}"
        rest_start = 2
    else:
        rest_start = int(bool(anchor))

    segments: list[str] = []
    for label, val in cells[rest_start:]:
        prefix = f"{label}: "
        # Reserve space for optional anchor + separator + column label so step is strictly >= 1.
        prefix_budget = (len(anchor) + 3 if anchor else 0) + len(prefix)
        step = max(1, maximum - prefix_budget)
        if len(val) <= step:
            segments.append(f"{prefix}{val}")
            continue
        for pos in range(0, len(val), step):
            segments.append(f"{prefix}{val[pos : pos + step]}")

    if not segments:
        segments = [anchor[:maximum]] if anchor else [""]
        anchor = ""

    grouped: list[str] = []
    current = anchor
    for seg in segments:
        candidate = f"{current} | {seg}" if current else seg
        if len(candidate) <= maximum:
            current = candidate
        else:
            if current:
                grouped.append(current[:maximum])
            with_anchor = f"{anchor} | {seg}" if anchor else seg
            current = with_anchor if len(with_anchor) <= maximum else seg[:maximum]
    if current:
        grouped.append(current[:maximum])
    total = len(grouped)
    return [(text, idx, total) for idx, text in enumerate(grouped)]


class MarkdownLink(TypedDict):
    anchor: str
    href: str


def _link_at(tokens, index):
    parts = []
    for pos in range(index + 1, len(tokens)):
        if tokens[pos].type == "link_close":
            break
        parts.append(tokens[pos].content)
    return MarkdownLink(anchor="".join(parts).strip(), href=tokens[index].attrGet("href") or "")


def _inline_links(tokens) -> Iterator[MarkdownLink]:
    for i, token in enumerate(tokens):
        if token.type == "link_open":
            yield _link_at(tokens, i)
        if token.children:
            yield from _inline_links(token.children)


def _positioned_link(state, silent):
    start, count = state.pos, len(state.tokens)
    matched = parse_inline_link(state, silent)
    if matched and not silent:
        token = next(t for t in state.tokens[count:] if t.type == "link_open")
        token.meta["source_span"] = (start, state.pos)
    return matched


_SOURCE_MD = MarkdownIt("commonmark")
_SOURCE_MD.inline.ruler.at("link", _positioned_link)


def _source_links(value, environment):
    """Map CommonMark inline positions back through heading/list prefixes to original lines."""
    lines = io.StringIO(value, newline="").readlines()
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    for token in _SOURCE_MD.parse(value, environment):
        if not token.map or not token.children:
            continue
        children = token.children
        starts, bases = [], []
        cursor = 0
        for i, line in enumerate(token.content.split("\n"), token.map[0]):
            if i >= len(lines):
                break
            bases.append(offsets[i] + max(0, lines[i].rfind(line)))
            starts.append(cursor)
            cursor += len(line) + 1
        for i, child in enumerate(children):
            if span := child.meta.get("source_span"):
                begin, finish = span
                line = bisect_right(starts, begin) - 1
                last = bisect_right(starts, finish - 1) - 1
                yield bases[line] + begin - starts[line], bases[last] + finish - starts[last], _link_at(children, i)


def _visible_link_locator(texts):
    """Return successive rendered chunk positions for each authored link."""
    parts = defaultdict(list)
    for i, text in enumerate(texts):
        for link in _inline_links(_TABLE_MD.parse(text, {})):
            parts[link["anchor"], link["href"]].append(i)
    positions = {key: iter(indices) for key, indices in parts.items()}

    def take_part(link):
        indices = positions.get((link["anchor"], link["href"]))
        return next(indices, None) if indices is not None else None

    return take_part


def _split_table_link_origins(texts, header_links, pending_headers, row_links, final_snippets):
    take_part = _visible_link_locator(texts)

    header_positions = [[] for _ in texts]
    for index, link in list(pending_headers.items()):
        part = take_part(link)
        if part is not None:
            header_positions[part].append(index)
            del pending_headers[index]

    if pending_headers and final_snippets is not None:
        for index, snippet in final_snippets():
            if snippet:
                header_positions.append([index])
                texts.append(snippet)
            else:
                # The authored link itself exceeds the budget. Retain its row locator.
                header_positions[0].append(index)

    by_part = [[] for _ in texts]
    for link in row_links:
        by_part[take_part(link) or 0].append(link)

    def provenance(idx):
        indices = sorted(header_positions[idx])
        origin = {"table_body_links": by_part[idx]}
        if indices:
            origin["table_header_links"] = [header_links[i] for i in indices]
            if len(indices) != len(header_links):
                origin["table_header_indices"] = indices
        return origin

    return [(text, idx, len(texts), provenance(idx)) for idx, text in enumerate(texts)]


class TableChunk(TypedDict):
    text: str
    heading_path: list[str]
    locator: dict[str, object]
    section_key: str
    table_id: str
    table_row_mode: str
    row_id: str
    part_index: int
    part_total: int
    synthetic_prefix: bool
    table_header_links: NotRequired[list[MarkdownLink]]
    table_header_indices: NotRequired[list[int]]
    table_body_links: NotRequired[list[MarkdownLink]]


def _chunk_table(  # noqa: C901
    table: TableBlock,
    maximum: int,
    table_row_mode: str,
    section_key: str,
    leading_heading: str | None = None,
    references: dict[str, str] | None = None,
) -> Iterator[TableChunk]:
    """Yield TableBlock chunks by complete rows with header inheritance and row provenance."""
    header_md = _format_table_header(table.headers)
    environment = {}
    if references:
        _COMMONMARK_MD.parse("\n".join(references.values()), environment)

    # Preserve source occurrences before formatting repeats the same header in every
    # chunk (and before oversized-row formatting truncates or repeats column labels).
    def cell_links(cells):
        return [
            link for cell in cells if "[" in cell for link in _inline_links(_TABLE_MD.parseInline(cell, environment))
        ]

    header_links = cell_links(table.headers)
    # A split header may first appear intact on a later row. Keep the authored
    # occurrence indices until each has a chunk that displays its evidence.
    pending_headers = dict(enumerate(header_links))

    def whole_header_origin(first_slice):
        pending_headers.clear()
        return {"table_header_links": header_links} if first_slice and header_links else {}

    def definition_suffix(text):
        if not references or "[" not in text:
            return ""
        definitions = required_references(text, environment)
        return "\n\n" + "\n".join(definitions.values()) if definitions else ""

    def missing_reference_snippets(row, suffix, resolved):
        included = {line for text, _, _ in resolved for line in text.splitlines()}
        missing = set(suffix.strip().splitlines()) - included
        supplements = []
        if missing:
            for cell in (*table.headers, *row):
                if "[" not in cell:
                    continue
                for start, end, _ in _source_links(cell, environment):
                    spelling = cell[start:end]
                    definitions = definition_suffix(spelling)
                    if missing.intersection(definitions.strip().splitlines()):
                        snippet = spelling + definitions
                        if len(snippet) > maximum:
                            raise ContentError("Reference links do not fit the chunk size; increase max_chars")  # noqa: TRY003
                        supplements.append(snippet)
                        missing.difference_update(definitions.strip().splitlines())
            if missing:
                raise ContentError("Reference links do not fit the chunk size; increase max_chars")  # noqa: TRY003
            return supplements
        return []

    def final_header_snippets():
        # All rows have been cut through these header links. Preserve the
        # original inline syntax and any referenced definition in a bounded part.
        snippets = {}
        for cell in table.headers:
            children = _SOURCE_MD.parseInline(cell, environment)[0].children or ()
            for i, token in enumerate(children):
                if span := token.meta.get("source_span"):
                    link = _link_at(children, i)
                    spelling = cell[span[0] : span[1]]
                    snippet = spelling + definition_suffix(spelling)
                    if len(snippet) <= maximum:
                        snippets.setdefault((link["anchor"], link["href"]), snippet)
        for index, link in pending_headers.items():
            yield index, snippets.get((link["anchor"], link["href"]))

    def oversized_parts(row, row_id, suffix, *, last_row):
        budget = maximum - len(suffix)
        if budget < 32:
            raise ContentError("Reference links do not fit the chunk size; increase max_chars")  # noqa: TRY003
        parts = _split_oversized_row(table.headers, row, budget, row_id)
        resolved = [(text + definition_suffix(text), idx, total) for text, idx, total in parts]
        if suffix and (extra := missing_reference_snippets(row, suffix, resolved)):
            texts = extra + [text for text, _, _ in resolved]
            resolved = [(text, idx, len(texts)) for idx, text in enumerate(texts)]
        # A long row can split a link across chunks. Its first part remains a
        # valid row locator; prefer the actual part when the link is intact.
        if not header_links and all("[" not in cell for cell in (*table.headers, *row)):
            # Plain slices have no link syntax to reinterpret. Keep their existing chunk identities.
            return [(text, idx, total, {}) for text, idx, total in resolved]
        return _split_table_link_origins(
            [text for text, _, _ in resolved],
            header_links,
            pending_headers,
            cell_links(row),
            final_header_snippets if last_row else None,
        )

    if table_row_mode == "per_row":
        for row_idx, row in enumerate(table.rows):
            row_id = f"{table.table_id}:r{row_idx}"
            row_md = f"{header_md}\n{_format_table_row(row)}"
            suffix = definition_suffix(row_md)
            row_md += suffix
            if len(row_md) <= maximum:
                yield {
                    **whole_header_origin(row_idx == 0),
                    "text": row_md,
                    "heading_path": list(table.heading_path),
                    "locator": dict(table.locator),
                    "section_key": section_key,
                    "table_id": table.table_id,
                    "table_row_mode": "per_row",
                    "row_id": row_id,
                    "part_index": 0,
                    "part_total": 1,
                    "synthetic_prefix": row_idx > 0,
                }
            else:
                for text, p_idx, p_total, origin in oversized_parts(
                    row, row_id, suffix, last_row=row_idx == len(table.rows) - 1
                ):
                    yield {
                        **origin,
                        "text": text,
                        "heading_path": list(table.heading_path),
                        "locator": dict(table.locator),
                        "section_key": section_key,
                        "table_id": table.table_id,
                        "table_row_mode": "per_row",
                        "row_id": row_id,
                        "part_index": p_idx,
                        "part_total": p_total,
                        "synthetic_prefix": True,
                    }
        return

    current_rows: list[tuple[int, str]] = []
    slice_idx = 0
    body_size = len(header_md)
    header_defs = required_references(header_md, environment) if references else {}
    current_defs = header_defs.copy()
    defs_size = sum(len(value) + 1 for value in current_defs.values())

    def build_packed() -> TableChunk | None:
        nonlocal slice_idx, current_rows, body_size, current_defs, defs_size
        if not current_rows:
            return None
        prefix = f"{leading_heading}\n\n" if slice_idx == 0 and leading_heading else ""
        body = f"{header_md}\n" + "\n".join(line for _, line in current_rows)
        suffix = "\n\n" + "\n".join(current_defs.values()) if current_defs else ""
        if len(prefix) + len(body) + len(suffix) <= maximum:
            body = prefix + body
        first_row = current_rows[0][0]
        last_row = current_rows[-1][0]
        chunk: TableChunk = {
            **whole_header_origin(slice_idx == 0),
            "text": body + suffix,
            "heading_path": list(table.heading_path),
            "locator": dict(table.locator),
            "section_key": section_key,
            "table_id": table.table_id,
            "table_row_mode": "packed",
            "row_id": f"{table.table_id}:r{first_row}"
            if first_row == last_row
            else f"{table.table_id}:r{first_row}-r{last_row}",
            "part_index": 0,
            "part_total": 1,
            "synthetic_prefix": slice_idx > 0,
        }
        slice_idx += 1
        current_rows = []
        body_size = len(header_md)
        current_defs = header_defs.copy()
        defs_size = sum(len(value) + 1 for value in current_defs.values())
        return chunk

    for row_idx, row in enumerate(table.rows):
        row_line = _format_table_row(row)
        row_defs = {}
        if references:
            for cell in row:
                if "[" in cell:
                    row_defs.update(required_references(cell, environment))
        single_defs = header_defs | row_defs
        suffix = "\n\n" + "\n".join(single_defs.values()) if single_defs else ""
        single_len = len(header_md) + 1 + len(row_line) + len(suffix)
        if single_len > maximum:
            flushed = build_packed()
            if flushed is not None:
                yield flushed
            row_id = f"{table.table_id}:r{row_idx}"
            for text, p_idx, p_total, origin in oversized_parts(
                row, row_id, suffix, last_row=row_idx == len(table.rows) - 1
            ):
                yield {
                    **origin,
                    "text": text,
                    "heading_path": list(table.heading_path),
                    "locator": dict(table.locator),
                    "section_key": section_key,
                    "table_id": table.table_id,
                    "table_row_mode": "packed",
                    "row_id": row_id,
                    "part_index": p_idx,
                    "part_total": p_total,
                    "synthetic_prefix": True,
                }
            slice_idx += 1
            continue
        added = sum(len(v) + 1 for k, v in row_defs.items() if k not in current_defs)
        candidate_len = body_size + 1 + len(row_line) + defs_size + added + bool(current_defs or row_defs)
        if slice_idx == 0 and leading_heading:
            candidate_len += len(leading_heading) + 2
        if current_rows and candidate_len > maximum:
            flushed = build_packed()
            if flushed is not None:
                yield flushed
            added = sum(len(v) + 1 for k, v in row_defs.items() if k not in current_defs)
        defs_size += added
        current_defs.update(row_defs)
        body_size += 1 + len(row_line)
        current_rows.append((row_idx, row_line))
    flushed = build_packed()
    if flushed is not None:
        yield flushed


def _bound_section_key(raw_key: str, limit: int = 256) -> str:
    if len(raw_key) <= limit:
        return raw_key
    return f"{raw_key[: limit - 13]}#{hashlib.sha256(raw_key.encode()).hexdigest()[:12]}"


def _heading_path(block: dict[str, object]) -> list[str]:
    path = block.get("heading_path")
    return [str(title) for title in path] if isinstance(path, (list, tuple)) else []


class OutlineEntry(TypedDict):
    section_key: str
    heading_path: list[str]
    chunk_count: int
    has_table: bool


class DocumentIndex(TypedDict):
    relative_path: str
    doc_title: str
    identifiers_json: list[str]
    outline_json: list[OutlineEntry]
    abstract_text: str | None


def assign_section_keys(blocks: list[dict[str, object]]) -> None:
    """Assign collision-free section_key ('full > path#seq') to every chunk in order."""
    seen_counts: dict[str, int] = {}
    prev_path_str: str | None = None
    current_key = "_root#0"
    previous_section = None
    for block in blocks:
        hp = _heading_path(block)
        path_str = " > ".join(hp) if hp else "_root"
        source_section = block.get("section_key")
        if path_str != prev_path_str or source_section != previous_section:
            occ = seen_counts.get(path_str, 0)
            seen_counts[path_str] = occ + 1
            current_key = _bound_section_key(f"{path_str}#{occ}")
            prev_path_str = path_str
        previous_section = source_section
        block["section_key"] = current_key


def extract_doc_title(relative_doc_path: str, blocks: list[dict[str, object]]) -> str:
    """Derive display title from first H1 heading or relative path stem."""
    for block in blocks:
        hp = _heading_path(block)
        if hp:
            return str(hp[0]).strip()[:512]
    return PurePosixPath(relative_doc_path).stem[:512] if relative_doc_path else ""


def build_doc_index(relative_doc_path: str, blocks: list[dict[str, object]]) -> DocumentIndex:
    """Build deterministic doc_index payload (title, identifiers, outline, abstract)."""
    doc_title = extract_doc_title(relative_doc_path, blocks)
    stem = PurePosixPath(relative_doc_path).stem if relative_doc_path else ""
    id_sources = " ".join(part for part in (stem, doc_title) if part)
    identifiers = extract_identifiers(id_sources)
    if stem and stem.lower() not in identifiers:
        identifiers.append(stem.lower())

    outline_map: dict[str, OutlineEntry] = {}
    outline: list[OutlineEntry] = []
    abstract = ""
    for block in blocks:
        sec_key = str(block.get("section_key") or "_root#0")
        if sec_key not in outline_map:
            entry: OutlineEntry = {
                "section_key": sec_key,
                "heading_path": _heading_path(block),
                "chunk_count": 0,
                "has_table": False,
            }
            outline_map[sec_key] = entry
            outline.append(entry)
        outline_map[sec_key]["chunk_count"] = outline_map[sec_key]["chunk_count"] + 1
        if block.get("table_id"):
            outline_map[sec_key]["has_table"] = True
        if not abstract:
            text_val = str(block.get("text") or "").strip()
            lines = [ln.strip() for ln in text_val.splitlines() if ln.strip() and not ln.strip().startswith("#")]
            if lines:
                abstract = " ".join(lines)[:200]

    return {
        "relative_path": relative_doc_path,
        "doc_title": doc_title,
        "identifiers_json": identifiers,
        "outline_json": outline,
        "abstract_text": abstract or None,
    }


def _header_occurrences(table_id, links, seen, indices=None) -> Iterator[MarkdownLink]:
    for i, link in zip(range(len(links)) if indices is None else indices, links, strict=True):
        key = (table_id, i, link["anchor"], link["href"])
        if key not in seen:
            seen.add(key)
            yield link


def _rendered_table_origins(block, previous, headers):
    if "table_edit_origins" in block:
        return block["table_edit_origins"]
    positions = defaultdict(deque)
    for pos, (_, _, link) in enumerate(previous):
        positions[link["anchor"], link["href"]].append(pos)
    # Split-row prefixes precede cell bodies. None marks an unowned
    # rendered copy, -1 a body link, and nonnegative IDs a header occurrence.
    origins = [None] * len(previous)
    for index, link in headers.items():
        if slots := positions[link["anchor"], link["href"]]:
            origins[slots.popleft()] = index
    for link in reversed(block["table_body_links"]):
        if slots := positions[link["anchor"], link["href"]]:
            origins[slots.pop()] = -1
    return origins


def reconcile_table_link_edit(block, edited_text):
    """Keep copied links synthetic on edit, while treating new visible occurrences as authored."""
    if "table_body_links" not in block or (block.get("manually_modified") and "table_edit_origins" not in block):
        # Historical edits have no trustworthy pre-edit attribution.
        return
    previous = list(_source_links(block["text"], {}))
    header_links = block.get("table_header_links", ())
    indices = block.get("table_header_indices", range(len(header_links)))
    headers = dict(zip(indices, header_links, strict=True))
    origins = _rendered_table_origins(block, previous, headers)
    # Some long authored links have no intact rendered occurrence. Preserve their
    # existing row locator when reconciling edits to the visible text.
    bodies_unseen = Counter((link["anchor"], link["href"]) for link in block["table_body_links"])

    # Transfer ownership only across literal, unchanged source spans. Matching
    # by href alone confuses an added body link with an identical copied prefix.
    matches = iter(SequenceMatcher(None, block["text"], edited_text).get_matching_blocks())
    match = next(matches)
    retained = {}
    for (start, end, link), owner in zip(previous, origins, strict=True):
        if owner == -1:
            bodies_unseen[link["anchor"], link["href"]] -= 1
        elif owner is not None:
            headers.pop(owner)
        while match.a + match.size <= start and match.size:
            match = next(matches)
        if match.a <= start and end <= match.a + match.size:
            retained[match.b + start - match.a, match.b + end - match.a, link["anchor"], link["href"]] = owner

    bodies = [
        MarkdownLink(anchor=anchor, href=href) for (anchor, href), count in bodies_unseen.items() for _ in range(count)
    ]
    edited_origins = []
    for start, end, link in _source_links(edited_text, {}):
        owner = retained.get((start, end, link["anchor"], link["href"]), -1)
        edited_origins.append(owner)
        if owner == -1:
            bodies.append(link)
        elif owner is not None:
            headers[owner] = link
    indices = sorted(headers)
    block.update(
        table_edit_origins=edited_origins,
        table_header_indices=indices,
        table_header_links=[headers[i] for i in indices],
        table_body_links=bodies,
    )


def _block_links(block, seen_headers) -> Iterator[MarkdownLink]:
    text = block["text"]
    if "source_links" in block and not block.get("manually_modified"):
        yield from block["source_links"]
        return
    table_id = block.get("table_id")
    if "table_body_links" in block and (not block.get("manually_modified") or "table_edit_origins" in block):
        # Split rows render column labels as ordinary inline text.
        yield from _header_occurrences(
            table_id, block.get("table_header_links", ()), seen_headers, block.get("table_header_indices")
        )
        yield from block["table_body_links"]
        return
    if "](" not in text and "][" not in text and "]:" not in text:
        return
    # Normal table chunks preserve thead/tbody, including chunks written by
    # previous versions. A genuine body link may be identical to a header link.
    header = None
    for token in _TABLE_MD.parse(text, {}):
        if table_id and token.type == "thead_open":
            header = []
        elif token.type == "thead_close" and header is not None:
            yield from _header_occurrences(table_id, header, seen_headers)
            header = None
        elif token.children:
            if header is None:
                yield from _inline_links(token.children)
            else:
                header.extend(_inline_links(token.children))


def extract_markdown_links(blocks: list[dict[str, object]], source_path: str) -> list[dict[str, str]]:
    """Extract normalized intra-collection relative links from parsed Markdown chunks."""
    base_dir = posixpath.dirname(source_path)
    results: list[dict[str, str]] = []
    seen_headers = set()
    for block in blocks:
        for link in _block_links(block, seen_headers):
            norm = _normalize_relative_href(link["href"], base_dir)
            if norm is None:
                continue
            target_path, target_fragment = norm
            anchor = link["anchor"]
            results.append({
                "source_section_key": str(block.get("section_key") or "_root#0"),
                "source_chunk_id": str(block.get("chunk_id") or ""),
                "anchor_text": anchor[:512],
                "anchor_identifier": extract_anchor_identifier(anchor)[:256],
                "target_path": target_path,
                "target_path_hash": hashlib.sha256(target_path.encode("utf-8")).hexdigest(),
                "target_fragment": target_fragment[:256],
            })
    return results


def _normalize_relative_href(href: str, base_dir: str) -> tuple[str, str] | None:
    href = href.strip()
    if not href or href.startswith("#") or _EXTERNAL_SCHEME_RE.match(href):
        return None
    path_part, _, fragment = href.partition("#")
    path_part, _, _query = path_part.partition("?")
    path_part = unquote(path_part).strip()
    fragment = unquote(fragment).strip()
    if not path_part:
        return None
    joined = posixpath.normpath(posixpath.join(base_dir, path_part)) if base_dir else posixpath.normpath(path_part)
    try:
        validated = relative_path(joined)
    except ContentError:
        return None
    return validated, fragment


def _pack_markdown_with_tables(
    blocks: tuple[ParsedBlock, ...], maximum: int
) -> list[tuple[ParsedBlock, str | None, TableBlock | None]]:
    """Pack adjacent Markdown blocks while parsing each table at most once."""
    packed: list[tuple[ParsedBlock, str | None, TableBlock | None]] = []
    for block in blocks:
        table_obj = _parse_table_from_markdown(block.text, "t", block.heading_path, {})
        if packed and isinstance(block.locator, LineLocator) and not _is_heading_only(block.text):
            previous, prev_heading, prev_table = packed[-1]
            if (
                isinstance(previous.locator, LineLocator)
                and previous.heading_path == block.heading_path
                and prev_table is None
                and table_obj is None
                and len(previous.text) + len(block.text) + 2 <= maximum
            ):
                packed[-1] = (
                    ParsedBlock(
                        text=f"{previous.text}\n\n{block.text}",
                        heading_path=block.heading_path,
                        locator=LineLocator(
                            lines=Span(start=previous.locator.lines.start, end=block.locator.lines.end)
                        ),
                        references=tuple((dict(previous.references) | dict(block.references)).items()),
                    ),
                    prev_heading,
                    None,
                )
                continue
            if (
                isinstance(previous.locator, LineLocator)
                and previous.heading_path == block.heading_path
                and _is_heading_only(previous.text)
                and not (table_obj is not None and "[" in previous.text)
            ):
                packed.pop()
                merged_locator = LineLocator(
                    lines=Span(start=previous.locator.lines.start, end=block.locator.lines.end)
                )
                if table_obj is not None:
                    packed.append((
                        ParsedBlock(
                            text=block.text,
                            heading_path=block.heading_path,
                            locator=merged_locator,
                            references=tuple((dict(previous.references) | dict(block.references)).items()),
                        ),
                        previous.text,
                        table_obj,
                    ))
                else:
                    packed.append((
                        ParsedBlock(
                            text=f"{previous.text}\n\n{block.text}",
                            heading_path=block.heading_path,
                            locator=merged_locator,
                            references=tuple((dict(previous.references) | dict(block.references)).items()),
                        ),
                        None,
                        None,
                    ))
                continue
        packed.append((block, None, table_obj))
    return packed


def pack_markdown(blocks: tuple[ParsedBlock, ...], maximum: int) -> list[tuple[ParsedBlock, str | None]]:
    """Pack adjacent Markdown blocks within a heading and attach standalone headings to following same-section blocks."""
    return [(block, heading) for block, heading, _ in _pack_markdown_with_tables(blocks, maximum)]


def chunk_document(document: ParsedDocument, config, *, structured=True):  # noqa: C901
    maximum, overlap = config["max_chars"], config["overlap"]
    table_row_mode = config.get("table_row_mode", "packed")
    max_chunks = config.get("max_chunks_per_doc", 2000)
    if overlap >= maximum:
        raise ContentError("Overlap must be smaller than chunk size")  # noqa: TRY003
    markdown = document.format == "markdown"
    packed = (
        _pack_markdown_with_tables(document.blocks, maximum) if markdown else [(b, None, None) for b in document.blocks]
    )

    # Assign collision-free section_keys across packed blocks before chunk emission.
    seen_sections: dict[str, int] = {}
    prev_path_str: str | None = None
    current_sec_key = "_root#0"
    block_section_keys: list[str] = []
    heading_starts = {
        block.locator.lines.start
        for block in document.blocks
        if markdown and isinstance(block.locator, LineLocator) and _is_heading_only(block.text)
    }
    for block, leading_heading, _ in packed:
        path_str = " > ".join(block.heading_path) if block.heading_path else "_root"
        if (
            path_str != prev_path_str
            or leading_heading is not None
            or (isinstance(block.locator, LineLocator) and block.locator.lines.start in heading_starts)
        ):
            occ = seen_sections.get(path_str, 0)
            seen_sections[path_str] = occ + 1
            current_sec_key = _bound_section_key(f"{path_str}#{occ}")
            prev_path_str = path_str
        block_section_keys.append(current_sec_key)

    chunks = []
    table_idx = 0
    for (block, leading_heading, parsed_table), sec_key in zip(packed, block_section_keys, strict=True):
        value = block.text
        legacy = legacy_location(block.locator, legacy_lines=markdown)
        references = dict(block.references)

        if markdown and parsed_table is not None:
            table_obj = replace(parsed_table, table_id=f"t{table_idx}", locator=dict(legacy))
            table_idx += 1
            for t_item in _chunk_table(
                table_obj, maximum, table_row_mode, sec_key, leading_heading=leading_heading, references=references
            ):
                item = {
                    **t_item,
                    "manually_modified": False,
                    "length": len(t_item["text"]),
                }
                if not legacy:
                    item["source_locator"] = block.locator.model_dump(mode="json", exclude_none=True)
                item["chunk_id"] = identity("parsed", len(chunks), item)
                if structured and legacy:
                    item["source_locator"] = block.locator.model_dump(mode="json", exclude_none=True)
                chunks.append(item)
                if len(chunks) > max_chunks:
                    raise ContentError(f"Document exceeds {max_chunks} chunks; split the input document")  # noqa: TRY003
            continue

        included_references = set()
        environment = {}
        definitions = "\n".join(references.values())
        if definitions:
            _COMMONMARK_MD.parse(definitions, environment)
        positioned = None
        if markdown and "[" in value and len(value) + len(definitions) + 2 > maximum:
            positioned = iter(_source_links(value, environment))
        next_link = next(positioned, None) if positioned is not None else None
        body_limit = maximum
        start = 0
        while start < len(value):
            end = min(len(value), start + body_limit)
            if end < len(value):
                # Prefer paragraph/sentence boundaries; hard split only oversized individual blocks.
                cuts = [
                    value.rfind(delimiter, start + body_limit // 2, end)
                    for delimiter in ("\n\n", "\n", "。", ". ", "；", "; ")  # noqa: RUF001
                ]
                boundary = max(cuts)
                if boundary > start:
                    end = boundary + 1
            text = value[start:end]
            if references:
                # Only attach definitions used by this slice. Reserve their space in
                # the configured limit instead of rejecting a link-heavy document.
                while True:
                    needed = required_references(value[start:end], environment)
                    suffix = "\n\n" + "\n".join(needed.values()) if needed else ""
                    text = value[start:end] + suffix
                    excess = len(text) - maximum
                    if excess <= 0:
                        break
                    end = max(start + 1, end - excess)
                included_references.update(needed)
            item = {
                "text": text,
                "heading_path": list(block.heading_path),
                "section_key": sec_key,
                "locator": {**legacy, "block_char_start": start, "block_char_end": end},
                "manually_modified": False,
                "length": len(text),
            }
            next_start = max(start + 1, end - overlap)
            if positioned is not None:
                links = []
                while next_link is not None and next_link[0] < end:
                    begin, finish, link = next_link
                    if finish > end and next_start <= begin:
                        # The overlap can still place the entire occurrence in a later slice.
                        break
                    links.append(link)
                    next_link = next(positioned, None)
                item["source_links"] = links
            if not legacy:
                item["source_locator"] = block.locator.model_dump(mode="json", exclude_none=True)
            item["chunk_id"] = identity("parsed", len(chunks), item)
            if structured and legacy:
                item["source_locator"] = block.locator.model_dump(mode="json", exclude_none=True)
            chunks.append(item)
            if len(chunks) > max_chunks:
                raise ContentError(f"Document exceeds {max_chunks} chunks; split the input document")  # noqa: TRY003
            if end == len(value):
                break
            start = next_start
        if references.keys() - included_references:
            raise ContentError("Reference links do not fit the chunk size; increase max_chars")  # noqa: TRY003
    return chunks
