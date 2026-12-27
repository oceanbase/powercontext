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

"""Local immutable snapshots, Markdown/HTML/OCR parsing and structural chunking."""

from __future__ import annotations

import hashlib
import io
import json
import os
import posixpath
import re
import time
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from collections.abc import Collection, Iterator
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from heapq import merge
from importlib.metadata import version
from inspect import getsource
from itertools import chain, groupby, islice
from pathlib import Path, PurePosixPath
from typing import Annotated, NotRequired, TypedDict
from urllib.parse import unquote
from uuid import uuid4

from filelock import FileLock, Timeout
from lxml import etree
from lxml.etree import XMLSyntaxError
from markdown_it import MarkdownIt
from markdown_it.rules_inline import image as parse_inline_image
from markdown_it.rules_inline import link as parse_inline_link
from PIL import Image
from pydantic import Field, FiniteFloat, TypeAdapter
from trafilatura import extract, load_html
from trafilatura.settings import DEFAULT_CONFIG

from pc_knowledge_base.models import identity
from pc_knowledge_base.parser_contract import (
    ContentError,
    Coverage,
    FormatCapability,
    ImageLocator,
    LineLocator,
    Locator,
    MarkupLocator,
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

MAX_SNAPSHOT_BYTES = 50_000_000
SNAPSHOT_IO_CHUNK_BYTES = 64 * 1024
_IMAGE_SIGNATURE_BYTES = 12  # WebP needs both the RIFF marker and the WEBP tag.
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_HTML_BYTES = 4 * MAX_FILE_BYTES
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
_HTML = FormatCapability(format="html", extensions=(".html", ".htm"), limits=ResourceLimits(input_bytes=MAX_FILE_BYTES))

EXTRACT_CONFIG = deepcopy(DEFAULT_CONFIG)
# Settings that shape the XML rendered from an in-memory snapshot. Download and byte-size
# limits cannot change a single block, and deduplication is disabled, so tracking any of
# them would only invalidate published documents when an unrelated default moves.
OUTPUT_CONFIG_KEYS = ("max_tree_size", "min_extracted_size", "min_output_comm_size", "min_output_size")


def extract_config_snapshot():
    section = EXTRACT_CONFIG["DEFAULT"]
    snapshot = {}
    for key in OUTPUT_CONFIG_KEYS:
        value = section.get(key, "")
        snapshot[key] = int(value) if value.strip().isdigit() else None
    return snapshot


def relative_path(value, *, allowed_extensions: Collection[str] | None = None):
    if "\x00" in value:
        raise ContentError("File paths must not contain null characters")  # noqa: TRY003
    path = PurePosixPath(value)
    if not value or "\\" in value or path.is_absolute() or any(p in {"", ".", ".."} for p in value.split("/")):
        raise ContentError("Use a nonempty normalized relative path")  # noqa: TRY003
    if path.suffix.lower() not in (EXTENSIONS if allowed_extensions is None else allowed_extensions):
        raise ContentError("Only Markdown, HTML and standalone PNG, JPEG and WebP images are supported")  # noqa: TRY003
    if len(value) > 1024:
        raise ContentError("Relative path is too long")  # noqa: TRY003
    return str(path)


def check_magic(head: bytes, source_format: str | None) -> None:
    if (
        (source_format == "png" and not head.startswith(b"\x89PNG\r\n\x1a\n"))
        or (source_format == "jpeg" and not head.startswith(b"\xff\xd8\xff"))
        or (source_format == "webp" and not (head[:4] == b"RIFF" and head[8:12] == b"WEBP"))
    ):
        raise ContentError("Invalid image signature")  # noqa: TRY003


def check_size(size: int, maximum: int) -> None:
    limit = min(maximum, MAX_SNAPSHOT_BYTES)
    if size > limit:
        message = "File exceeds 16 MiB" if limit == MAX_FILE_BYTES else f"File exceeds {limit} bytes"
        raise ContentError(message)


@contextmanager
def temporary_file(directory: Path, suffix: str) -> Iterator[Path]:
    """Worker setup may reclaim abandoned writes while another process is still streaming."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{uuid4().hex}{suffix}"
    lock = directory / f"{path.name}.lock"
    try:
        with FileLock(lock):
            try:
                yield path
            finally:
                path.unlink(missing_ok=True)
    finally:
        lock.unlink(missing_ok=True)


def cleanup_temporaries(directory: Path, min_age_seconds: float = 0.0) -> None:
    cutoff = time.time() - min_age_seconds
    for entry in directory.glob("*"):
        with suppress(FileNotFoundError, Timeout):
            if not entry.is_file() or entry.stat().st_mtime > cutoff:
                continue
            path = entry.with_suffix("") if entry.suffix == ".lock" else entry
            lock = directory / f"{path.name}.lock"
            with FileLock(lock, timeout=0):
                path.unlink(missing_ok=True)
            lock.unlink(missing_ok=True)


class Snapshots:
    def __init__(self, root, allowed_roots):
        import opendal

        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.operator = opendal.Operator("fs", root=str(self.root))
        self.allowed_roots = tuple(Path(p).expanduser().resolve() for p in allowed_roots)

    def local_identity(self, root):
        if "\x00" in root:
            raise ContentError("Import roots must not contain null characters")  # noqa: TRY003
        base = Path(root).expanduser().resolve(strict=True)
        if not any(base == allowed or base.is_relative_to(allowed) for allowed in self.allowed_roots):
            raise ContentError("Directory is outside the configured import roots")  # noqa: TRY003
        return base, identity("local", str(base))

    @contextmanager
    def _open_local(self, root, path, allowed_extensions=None):
        base, collection = self.local_identity(root)
        path = relative_path(path, allowed_extensions=allowed_extensions)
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
                yield stream, str(base / path), collection
        finally:
            os.close(fd)

    def local(self, root, path):
        with self._open_local(root, path) as (stream, original, collection):
            data = stream.read(MAX_FILE_BYTES + 1)
            check_size(len(data), MAX_FILE_BYTES)
            return data, original, collection

    def local_to_snapshot(
        self,
        root: str,
        path: str,
        *,
        max_bytes: int = MAX_FILE_BYTES,
        allowed_extensions: Collection[str] | None = None,
        source_format: str | None = None,
    ):
        with self._open_local(root, path, allowed_extensions) as (stream, original, collection):
            return (*self._save(stream, max_bytes, source_format), original, collection)

    def save(self, data: bytes, *, max_bytes: int = MAX_FILE_BYTES):
        check_size(len(data), max_bytes)
        key, digest, _, _ = self._save(io.BytesIO(data), max_bytes, None)
        return key, digest

    def save_file(self, source_path: Path, *, max_bytes: int = MAX_FILE_BYTES, source_format: str | None = None):
        with source_path.open("rb") as stream:
            return self._save(stream, max_bytes, source_format)

    def _save(self, stream, max_bytes, source_format):
        checksum = hashlib.sha256()
        size = 0
        head = b""
        with temporary_file(self.root / "temporary", ".part") as temporary:
            with temporary.open("xb") as output:
                while chunk := stream.read(SNAPSHOT_IO_CHUNK_BYTES):
                    size += len(chunk)
                    check_size(size, max_bytes)
                    if len(head) < 64:
                        previous = len(head)
                        head += chunk[: 64 - previous]
                        if previous < _IMAGE_SIGNATURE_BYTES <= len(head):
                            check_magic(head, source_format)
                    checksum.update(chunk)
                    output.write(chunk)
                if len(head) < _IMAGE_SIGNATURE_BYTES:
                    check_magic(head, source_format)
                output.flush()
                os.fsync(output.fileno())
            digest = checksum.hexdigest()
            key = f"sha256/{digest[:2]}/{digest}"
            target = self.root / key
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                os.replace(temporary, target)
        return key, digest, size, head

    def cleanup_orphan_temporaries(self, *, min_age_seconds: float = 0.0):
        cleanup_temporaries(self.root / "temporary", min_age_seconds)

    def _path(self, key, digest):
        if not re.fullmatch("[0-9a-f]{64}", digest) or key != f"sha256/{digest[:2]}/{digest}":
            raise ContentError("Invalid snapshot reference")  # noqa: TRY003
        return self.root / key

    def size(self, key, digest):
        return self._path(key, digest).stat().st_size

    def verify(self, key, digest):
        """Revalidate an original for a new command without materializing it in the host."""
        with self._path(key, digest).open("rb") as stream:
            checksum = hashlib.sha256()
            size = 0
            while chunk := stream.read(SNAPSHOT_IO_CHUNK_BYTES):
                checksum.update(chunk)
                size += len(chunk)
        if checksum.hexdigest() != digest:
            raise ContentError("Snapshot checksum mismatch")  # noqa: TRY003
        return size

    def read(self, key, digest):
        self._path(key, digest)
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


_BLOCK_SEPARATORS = {
    "cell": " ",
    "head": "\n",
    "item": "\n",
    "list": "\n",
    "p": "\n\n",
    "quote": "\n",
    "row": "\n",
    "table": "\n",
}


def _heading_level(element):
    rend = (element.get("rend") or "").strip().lower()
    if rend in {"1", "2", "3", "4", "5", "6"}:
        return int(rend)
    if len(rend) == 2 and rend[0] == "h" and rend[1] in "123456":
        return int(rend[1])
    return 1


_PREFORMATTED_BREAKS = frozenset({
    "address",
    "article",
    "aside",
    "blockquote",
    "dd",
    "div",
    "dl",
    "dt",
    "figcaption",
    "figure",
    "footer",
    "form",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "tr",
    "ul",
})


def _preformatted_body(element):  # noqa: C901 - keep whitespace handling in one traversal
    """Read one `<pre>` body as the lines a browser renders.

    A `<pre>` keeps whichever line breaks its children express, and HTML starts a new line at an
    explicit `<br>` and at every block child. `itertext` yields only text nodes, so a command that
    follows either break would otherwise join the line above it: a shell comment would read as if
    it had swallowed the command beneath it.
    """

    parts: list[str] = []

    def newline(explicit):
        # A `<br>` always opens a line, so consecutive breaks keep an intentional blank line. A
        # block boundary only separates content that would otherwise touch.
        if not explicit and parts and parts[-1].endswith("\n"):
            return
        parts.append("\n")

    def walk(node):
        if not isinstance(node.tag, str) or "hidden" in node.attrib or node.tag in {"style", "script", "template"}:
            return
        if node.tag == "br":
            newline(True)
        elif node is not element and node.tag in _PREFORMATTED_BREAKS:
            newline(False)
        if node.text:
            parts.append(node.text)
        for child in node:
            walk(child)
            if child.tail:
                parts.append(child.tail)
        if node is not element and node.tag in _PREFORMATTED_BREAKS and not (node.tail or "").startswith("\n"):
            newline(False)

    walk(element)
    return "".join(parts)


def _remove_invisible(root):
    """Remove whole invisible subtrees before selecting content, keeping their visible tails."""
    for element in root.xpath("descendant-or-self::*[@hidden or self::script or self::style or self::template]"):
        parent = element.getparent()
        if parent is None:
            element.clear(keep_tail=True)
            continue
        if element.tail:
            previous = element.getprevious()
            if previous is None:
                parent.text = (parent.text or "") + element.tail
            else:
                previous.tail = (previous.tail or "") + element.tail
        parent.remove(element)


def mask_preformatted(data):
    """Bracket each `<pre>` body with bounded provenance markers before extraction.

    Extraction flattens the `<pre>` wrapper, so a short block becomes indistinguishable from
    inline code. The markers keep the identity with the node that survives extraction: the code
    that reaches the output still carries its own index, while a `<pre>` outside the extracted
    content contributes nothing. That association is what a text comparison cannot provide — a
    page footer can repeat an inline command without it becoming a code block. Keeping the full
    visible body between the markers preserves the text density used to select the main content.

    Decoding goes through the extractor's own loader so a document without a charset declaration
    keeps its detected encoding. The prefix is chosen absent from the source, so literal text that
    looks like a token can never be restored as code.
    """
    root = load_html(data)
    if root is None:
        return data, (), None
    _remove_invisible(root)
    # A `<pre>` that carries no code text of its own only wraps structured children, which the
    # extractor reads on its own. Masking it would replace that content with an empty fenced block.
    bodies = [(element, _preformatted_body(element)) for element in root.iter("pre")]
    if not bodies:
        return _html_source(root), (), None
    for element, body in bodies:
        if not body.strip():
            # Do not let fallback extraction recover content the renderer deliberately omitted.
            element.clear(keep_tail=True)
    markers = [(element, body) for element, body in bodies if body.strip()]
    if not markers:
        return _html_source(root), (), None
    texts = [body for _, body in markers]
    source = _html_source(root)
    # There are fewer distinct candidates in a bounded document than in the 32-bit namespace.
    # A missing fixed-width prefix exists among the first len(used) + 1 candidates.
    used = {int(value, 16) for value in re.findall(r"pckbpre([0-9a-f]{8})_", source + "".join(root.itertext()))}
    slot = next(index for index in range(len(used) + 1) if index not in used)
    prefix = f"pckbpre{slot:08x}_"
    for index, (element, body) in enumerate(markers):
        for child in list(element):
            element.remove(child)
        element.text = f"{prefix}{index}pckbstart\n{body}\n{prefix}{index}pckbend"
    pattern = re.compile(rf"{re.escape(prefix)}([0-9]{{1,9}})pckbstart.*?{re.escape(prefix)}\1pckbend", re.S)
    return _html_source(root), tuple(texts), pattern


def _html_source(root):
    source = etree.tostring(root, encoding="unicode", method="html")
    if len(source.encode("utf-8")) > MAX_HTML_BYTES:
        raise ContentError("HTML representation exceeds 64 MiB")  # noqa: TRY003
    return source


def unmask_preformatted(text, texts, pattern):
    """Restore every token as the fenced block it stands for.

    Also reports whether prose survived beside a token, so a caller can keep the surrounding kind
    instead of relabelling a mostly textual block as code.
    """

    def restore(match):
        index = int(match.group(1))
        if index >= len(texts):
            return match.group(0)
        return f"\x00{_fenced_code(texts[index].strip(chr(10)), '')}\x00"

    # A fenced block starts its own line, but a token that already begins the block does not need
    # a preceding break. Splitting on the slot keeps the surrounding prose and its spacing intact.
    restored = ""
    prose = False
    for position, piece in enumerate(pattern.sub(restore, text).split("\x00")):
        if position % 2:
            if restored and not restored.endswith("\n"):
                restored += "\n"
            restored += piece
            continue
        surrounding = piece.strip(" \t\n")
        if surrounding:
            if restored and not restored.endswith("\n"):
                restored += "\n"
            restored += _markdown_literal(surrounding)
            prose = True
    return restored.strip(), prose


def _fenced_code(text, language):
    """Wrap literal code in fences so a Markdown renderer never interprets its markup."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language.strip()}\n{text}\n{fence}"


def _markdown_literal(text):
    """Serialize extracted prose as literal text for the shared Markdown reader."""
    # Any position may become the beginning of a chunk, including inside a numbered list marker.
    text = re.sub(r"([\\`*_~\[\]&#<>+=-])", r"\\\1", text)
    return re.sub(r"(?<=[0-9])([.)])(?=\s)", r"\\\1", text)


def _render(element, collapse):  # noqa: C901 - keep nested block boundaries in one traversal
    """Render element text, keeping block boundaries and explicit line breaks."""
    parts = []
    pending = ""

    def append(text, *, tail=False):
        nonlocal pending
        if not text or (tail and not collapse and not text.strip()):
            return
        text = re.sub(r"\s+", " ", text) if collapse else text
        if text.strip():
            if pending and parts:
                parts.append(pending)
            pending = ""
        parts.append(text)

    def boundary(separator):
        nonlocal pending
        pending = max((pending, separator), key=lambda value: (value.count("\n"), len(value)))

    def walk(node):
        nonlocal pending
        append(node.text)
        for child in node:
            tag = child.tag if isinstance(child.tag, str) else None
            if tag == "lb":
                parts.append("\n")
                pending = ""
            elif tag is not None:
                separator = _BLOCK_SEPARATORS.get(tag, "")
                # Keep one boundary across nested wrappers until visible content
                # follows it. Empty nodes and comments cannot consume or repeat it.
                boundary(separator)
                if tag == "table":
                    append(_table_text(child)[0])
                else:
                    walk(child)
                boundary(separator)
            # Comments and processing instructions contribute only their visible tail.
            append(child.tail, tail=True)

    walk(element)
    text = "".join(parts)
    return re.sub(r" *\n *", "\n", text) if collapse else text


def _table_text(element):
    rows = []
    width = 0
    for row in element:
        if row.tag != "row":
            continue
        cells = [" ".join(_render(cell, True).split()) for cell in row if cell.tag == "cell"]
        # `cols` describes the source table, so empty cells still count towards its width.
        width = max(width, len(cells))
        # Keep empty cells in place so every value stays associated with its column.
        if not any(cells):
            continue
        rows.append(" | ".join(cells))
    return "\n".join(rows), len(rows), width


def _block_for(element, headings, tree):  # noqa: C901
    tag = element.tag
    if not isinstance(tag, str):
        return None
    path = tree.getpath(element)
    if tag == "head":
        # Render line breaks before normalizing so `<h1>Restart<br>Checklist</h1>` keeps both words.
        text = " ".join(_render(element, True).split())
        if not text:
            return None
        level = _heading_level(element)
        while headings and headings[-1][0] >= level:
            headings.pop()
        headings.append((level, text))
        return ParsedBlock(text=text, locator=MarkupLocator(path=path, block="heading"))
    if tag == "p":
        text = _render(element, True).strip()
        if not text:
            return None
        return ParsedBlock(text=text, locator=MarkupLocator(path=path, block="paragraph"))
    if tag == "list":
        text = _render(element, True).strip()
        if not text:
            return None
        return ParsedBlock(text=text, locator=MarkupLocator(path=path, block="list"))
    if tag == "table":
        text, rows, columns = _table_text(element)
        if not text.strip():
            return None
        return ParsedBlock(text=text, locator=MarkupLocator(path=path, block="table", rows=rows, columns=columns))
    if tag == "code":
        text = _render(element, False).strip("\n")
        if not text.strip():
            return None
        language = (element.get("rend") or "").strip() or None
        return ParsedBlock(
            text=_fenced_code(text, language or ""),
            locator=MarkupLocator(path=path, block="code", language=language),
        )
    if tag == "quote":
        text = _render(element, True).strip()
        if not text:
            return None
        return ParsedBlock(text=text, locator=MarkupLocator(path=path, block="quote"))
    return None


def _html_tree_blocks(main, headings):
    """Visit each extracted text node once, retaining document order and replayable paths."""
    tree = main.getroottree()

    def text_block(text, path):
        text = re.sub(r"\s+", " ", text or "").strip()
        if text:
            return ParsedBlock(text=text, locator=MarkupLocator(path=path, block="paragraph"))
        return None

    def walk(element):
        if not isinstance(element.tag, str):
            return
        block = _block_for(element, headings, tree)
        if block is not None:
            # Its renderer owns all descendant text. Only its tail belongs to the parent.
            yield element, block
            return
        path = tree.getpath(element)
        yield element, text_block(element.text, f"{path}/text()[1]")
        text_index = int(element.text is not None)
        for child in element:
            yield from walk(child)
            if child.tail is not None:
                text_index += 1
                yield element, text_block(child.tail, f"{path}/text()[{text_index}]")

    yield from walk(main)


def html_blocks(xml_text, preformatted=(), pattern=None):
    root = etree.fromstring(xml_text.encode("utf-8"))
    main = root.find("main")
    if main is None:
        return ()

    headings, blocks = [], []
    for element, block in _html_tree_blocks(main, headings):
        if block is None or not block.text.strip():
            continue
        if preformatted and pattern is not None and pattern.search(block.text):
            # A long body may be recognized as code by the extractor. Restore its raw text,
            # before the generic mapper's outer fence, so the provenance fence is added once.
            # Other mapped blocks already carry their list and table separators.
            masked = _render(element, False).strip() if block.locator.block == "code" else block.text
            text, prose = unmask_preformatted(masked, preformatted, pattern)
            block = block.model_copy(update={"text": text})
            if not block.text:
                continue
            if block.locator.block == "quote" and not prose:
                block = block.model_copy(update={"locator": block.locator.model_copy(update={"block": "code"})})
        elif block.locator.block != "code":
            block = block.model_copy(update={"text": _markdown_literal(block.text)})
        blocks.append(block.model_copy(update={"heading_path": tuple(title for _, title in headings)}))
    return tuple(blocks)


def parse_html(data):
    try:
        source, preformatted, pattern = mask_preformatted(data)
        xml = extract(
            source,
            output_format="xml",
            config=EXTRACT_CONFIG,
            include_tables=True,
            include_comments=False,
            include_formatting=False,
            include_links=False,
            include_images=False,
            # A fresh page-level LRU never suppresses a repeat: each text is counted once per
            # extraction. `True` would use a process-wide LRU and drop whole documents instead.
            deduplicate=False,
        )
    except ContentError:
        raise
    except (OSError, ValueError) as error:
        raise ContentError("HTML extraction failed") from error  # noqa: TRY003
    if not xml:
        raise ContentError("HTML contains no extractable main content")  # noqa: TRY003
    try:
        blocks = html_blocks(xml, preformatted, pattern)
    except (XMLSyntaxError, TypeError, ValueError) as error:
        raise ContentError("HTML mapping failed") from error  # noqa: TRY003
    if not blocks:
        raise ContentError("HTML contains no extractable main content")  # noqa: TRY003
    return blocks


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


def html_profile() -> ParserProfile:
    return ParserProfile(
        parser="trafilatura",
        version=version("trafilatura"),
        config_digest=identity(
            extract_config_snapshot(),
            _HTML_ADAPTER_SOURCE,
            sorted(_BLOCK_SEPARATORS.items()),
            sorted(_PREFORMATTED_BREAKS),
        ),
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


def html_output(data: bytes, limits: ResourceLimits) -> ParserOutput:
    blocks = tuple(parse_html(data))
    return ParserOutput(blocks, Coverage(unit="block", covered=len(blocks), total=len(blocks)))


_MARKDOWN_ADAPTER_SOURCE = tuple(
    map(getsource, (markdown_output, parse_markdown, markdown_blocks, required_references))
)
_IMAGE_ADAPTER_SOURCE = tuple(map(getsource, (image_output, parse_image, ImageLocator.from_pixels)))
_HTML_ADAPTER_SOURCE = tuple(
    map(
        getsource,
        (
            html_output,
            parse_html,
            html_blocks,
            _html_tree_blocks,
            _block_for,
            _render,
            _table_text,
            mask_preformatted,
            _remove_invisible,
            _html_source,
            _preformatted_body,
            unmask_preformatted,
            _fenced_code,
            _markdown_literal,
            _heading_level,
        ),
    )
)

PARSERS = build_parser_registry((
    ParserAdapter(_HTML, html_profile, html_output),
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
        raise ContentError("Only Markdown, HTML and standalone PNG, JPEG and WebP images are supported") from None  # noqa: TRY003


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
_SECTION_PREFIX_CHARS = 40
_COMMONMARK_MD = MarkdownIt("commonmark")
_TABLE_MD = MarkdownIt("commonmark").enable("table")
_TABLE_CELL_MD = MarkdownIt("commonmark", {"store_labels": True})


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
    # A truncated identifier would falsely resolve a different object.
    return ids[0] if ids and len(ids[0]) <= 256 else ""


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
    section_part = _trim_prefix(" > ".join(heading_path), _SECTION_PREFIX_CHARS) if heading_path else ""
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


def _heading_only_level(text: str) -> int | None:
    if "\n" not in text and "\r" not in text:
        match = _HEADING_ONLY_RE.match(text)
        return match[0].count("#") if match else None
    if not re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", text.splitlines()[-1]):
        return None
    tokens = _COMMONMARK_MD.parse(text, {})
    if tokens and tokens[0].type == "heading_open" and tokens[-1].type == "heading_close":
        return int(tokens[0].tag[1:])
    return None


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


@dataclass(frozen=True)
class _TableText:
    """Rendered text and the original header/body markup spans it still contains."""

    text: str
    # (start, end, is_header, occurrence index); negative indices identify images.
    spans: tuple[tuple[int, int, bool, int], ...] = ()

    # A hard cut through an inline link may leave just its opening in a part.
    trailing: tuple[int, bool, int] | None = None
    # Offset of a continued link after synthetic anchor cells and column labels.
    continuation: int | None = None

    def join(self, separator, other):
        offset = len(self.text) + len(separator)
        shifted = tuple((start + offset, end + offset, header, index) for start, end, header, index in other.spans)
        trailing = self.trailing
        if other.trailing:
            start, header, index = other.trailing
            trailing = (start + offset, header, index)
        continuation = self.continuation if other.continuation is None else offset + other.continuation
        return _TableText(self.text + separator + other.text, self.spans + shifted, trailing, continuation)

    def cut(self, start, end):
        if start == 0 and end >= len(self.text):
            return self
        # Spans are ordered by their source offset. A partial occurrence
        # cannot provide evidence for a link that crossed the cut.
        first = bisect_left(self.spans, (start,))
        last = bisect_left(self.spans, (end,))
        kept = tuple((a - start, b - start, h, i) for a, b, h, i in self.spans[first:last] if b <= end)
        trailing = self.trailing
        # A complete nested image can follow the opening of an incomplete link.
        for a, b, h, i in self.spans[first:last]:
            if b > end and i >= 0:
                trailing = (a, h, i)
                break
        cut_tail = None
        if trailing and start <= trailing[0] < end:
            cut_tail = (trailing[0] - start, trailing[1], trailing[2])
        continuation = self.continuation if start == 0 else None
        if first and self.spans[first - 1][1] > start:
            continuation = 0
        return _TableText(self.text[start:end], kept, cut_tail, continuation)


def _table_identifiers(text, budget):
    """Stream fitting identifiers in source order, including dotted names before their components."""
    matches = (pattern.finditer(text) for pattern in (_DOTTED_ID_RE, _SNAKE_ID_RE, _NUMERIC_ID_RE))
    for match in merge(*matches, key=lambda m: m.start()):
        if match.end() - match.start() <= budget:
            yield match.span()


def _table_cell_parts(value, step):
    if len(value.text) <= step:
        yield value
        return
    start = 0
    for left, right in _table_identifiers(value.text, step):
        while start + step <= left:
            yield value.cut(start, start + step)
            start += step
        if left < start + step < right:
            yield value.cut(start, left)
            start = left
    for offset in range(start, len(value.text), step):
        yield value.cut(offset, offset + step)


def _split_oversized_row(headers, row, maximum, definition_suffix):
    """Render bounded row pieces while keeping the origin of each copied label and cell."""
    max_anchor = max(16, maximum // 3)
    cells = [
        (header, value)
        if len(header.text) <= maximum // 3
        else (_TableText(f"Column {index}"), header.join(": ", value))
        for index, (header, value) in enumerate(zip(headers, row, strict=True), start=1)
    ]
    pairs = [label.join(": ", value) for label, value in cells]
    anchor = pairs[0] if len(row) > 1 and len(pairs[0].text) <= max_anchor else _TableText("")
    if anchor.text and len(anchor.text) + len(pairs[1].text) + 3 <= max_anchor:
        anchor = anchor.join(" | ", pairs[1])
        rest_start = 2
    else:
        rest_start = int(bool(anchor.text))

    grouped = []
    current = anchor
    for label, value in cells[rest_start:]:
        # Only the repeated prefix is guaranteed to occur in every part of this cell.
        prefix = (anchor.text + " | " if anchor.text else "") + label.text + ": "
        step = max(1, maximum - len(prefix))
        available = step - len(definition_suffix(prefix))
        if available > 0:
            step = available
        for part in _table_cell_parts(value, step):
            segment = label.join(": ", part)
            if current.text and len(current.text) + 3 + len(segment.text) > maximum:
                grouped.append(current.cut(0, maximum))
                current = anchor if len(anchor.text) + 3 + len(segment.text) <= maximum else _TableText("")
            current = current.join(" | ", segment) if current.text else segment
    if current.text or not grouped:
        grouped.append(current.cut(0, maximum))
    return grouped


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


_SOURCE_MD = MarkdownIt("commonmark", {"store_labels": True})
_SOURCE_MD.inline.ruler.at("link", _positioned_link)


def _source_links(value, environment):
    for begin, end, link, _ in _labeled_source_links(value, environment):
        yield begin, end, link


def _labeled_source_links(value, environment):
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
                yield (
                    bases[line] + begin - starts[line],
                    bases[last] + finish - starts[last],
                    _link_at(children, i),
                    child.meta.get("label"),
                )


def _positioned_image(state, silent):
    start, count = state.pos, len(state.tokens)
    matched = parse_inline_image(state, silent)
    if matched and not silent:
        state.tokens[count].meta["source_span"] = (start, state.pos)
    return matched


_TABLE_SOURCE_MD = MarkdownIt("commonmark")
_TABLE_SOURCE_MD.inline.ruler.at("link", _positioned_link)
_TABLE_SOURCE_MD.inline.ruler.at("image", _positioned_image)


def _table_source_cells(cells, environment, *, header):
    """Record Markdown spelling and unique source occurrence, even for identical destinations."""
    pieces, markup = [], {}
    next_link = 0
    next_image = -1
    for cell in cells:
        spans = []
        if "[" in cell:
            children = _TABLE_SOURCE_MD.parseInline(cell, environment)[0].children or ()
            for pos, token in enumerate(children):
                if not (span := token.meta.get("source_span")):
                    continue
                if token.type == "link_open":
                    index, next_link = next_link, next_link + 1
                    link = _link_at(children, pos)
                else:
                    index, next_image = next_image, next_image - 1
                    link = None
                start, end = span
                markup[header, index] = (cell[start:end], link)
                spans.append((start, end, header, index))
        pieces.append(_TableText(cell, tuple(spans)))
    return pieces, markup


def _table_evidence_positions(parts):
    positions = {}
    for idx, part in enumerate(parts):
        for start, end, header, index in part.spans:
            positions.setdefault((header, index), (idx, start, end))
    return positions


def _ambiguous_table_layout(part, text, markup, owners):
    """Record actual source ownership where identical rendered occurrences have different roles."""
    by_signature = defaultdict(set)
    by_span = {}
    for start, end, header, index in part.spans:
        _, link = markup[header, index]
        if link is not None:
            signature = (link["anchor"], link["href"])
            owner = owners.get((start, end))
            by_signature[signature].add(owner)
            by_span[start, end, *signature] = owner
    if any(len(roles) > 1 for roles in by_signature.values()):
        return [by_span.get((start, end, link["anchor"], link["href"])) for start, end, link in _source_links(text, {})]
    return None


def _table_part_origin(header_links, indices, body_links):
    origin = {"table_body_links": body_links}
    if indices:
        indices.sort()
        origin["table_header_links"] = [header_links[i] for i in indices]
        if len(indices) != len(header_links):
            origin["table_header_indices"] = indices
    return origin


def _attributed_table_parts(
    texts, parts, markup, header_links, headers_by_part, bodies_by_part, owned_spans, split_origins
):
    result = []
    for idx, text in enumerate(texts):
        origin = _table_part_origin(header_links, headers_by_part[idx], bodies_by_part[idx])
        if idx in split_origins:
            origin["table_split_origin"] = split_origins[idx]
        if idx < len(parts):
            if parts[idx].continuation is not None:
                origin["table_continuation_prefix"] = text[: parts[idx].continuation]
            copies = sorted({
                i
                for start, end, header, i in parts[idx].spans
                if header and i >= 0 and (start, end) not in owned_spans[idx]
            })
            if copies:
                origin["table_header_copies"] = [(i, header_links[i]) for i in copies]
            layout = _ambiguous_table_layout(parts[idx], text, markup, owned_spans[idx])
            if layout is not None:
                origin["table_edit_origins"] = layout
        result.append((text, idx, len(texts), origin))
    return result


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
    table_split_origin: NotRequired[int]
    table_continuation_prefix: NotRequired[str]
    table_header_copies: NotRequired[list[tuple[int, MarkdownLink]]]
    table_edit_origins: NotRequired[list[int | None]]
    table_body_links: NotRequired[list[MarkdownLink]]


def _table_cell_references(cell, environment, references):
    """Cells are inline Markdown even when their first tag would start an HTML block."""
    required = {}

    def visit(tokens):
        for token in tokens:
            if (label := token.meta.get("label")) in references:
                required[label] = references[label]
            if token.children:
                visit(token.children)

    visit(_TABLE_CELL_MD.parseInline(cell, environment))
    return required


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
    header_cells, header_markup = _table_source_cells(table.headers, environment, header=True)
    header_links = [link for _, link in header_markup.values() if link is not None]
    pending_headers = set(header_markup)

    def whole_header_origin(first_slice):
        pending_headers.clear()
        return {"table_header_links": header_links} if first_slice and header_links else {}

    def definition_suffix(text):
        if not references or "[" not in text:
            return ""
        definitions = required_references(text, environment)
        return "\n\n" + "\n".join(definitions.values()) if definitions else ""

    def append_evidence(texts, spelling, key, openings, split_origins):
        definitions = definition_suffix(spelling)
        snippet = spelling + definitions
        if len(snippet) <= maximum:
            texts.append(snippet)
            return len(texts) - 1
        if definitions:
            raise ContentError("Reference links do not fit the chunk size; increase max_chars")  # noqa: TRY003
        # A split occurrence has no self-contained evidence. Only its
        # origin is immutable. Projection reparses contiguous row parts.
        header, index = key
        if index >= 0 and key in openings:
            split_origins[openings[key]] = index if header else -1
        return None

    def fit_definitions(part):
        # A row may cite many independent destinations. Reserve space for the
        # definitions used in each rendered part, never the sum across the row.
        suffix = definition_suffix(part.text)
        if len(part.text) + len(suffix) <= maximum:
            yield part, part.text + suffix
            return
        if len(part.text) == 1:
            raise ContentError("Reference links do not fit the chunk size; increase max_chars")  # noqa: TRY003
        middle = len(part.text) // 2
        for start, end, _, _ in part.spans:
            if start < middle < end:
                # Keep a complete occurrence when possible. Otherwise append_evidence
                # below emits its own slice or rejects an individually oversized link.
                if start or end < len(part.text):
                    middle = start or end
                break
        else:
            for start, end in _table_identifiers(part.text, maximum):
                if start < middle < end:
                    middle = start or end
                    break
        yield from fit_definitions(part.cut(0, middle))
        yield from fit_definitions(part.cut(middle, len(part.text)))

    def oversized_parts(row, *, last_row):
        cells, row_markup = _table_source_cells(row, environment, header=False)
        parts = _split_oversized_row(header_cells, cells, maximum, definition_suffix)
        if not header_markup and not row_markup and all("[" not in cell for cell in (*table.headers, *row)):
            return [(part.text, idx, len(parts), {}) for idx, part in enumerate(parts)]

        markup = header_markup | row_markup
        fitted = [item for part in parts for item in fit_definitions(part)]
        parts = [part for part, _ in fitted]
        texts = [text for _, text in fitted]
        positions = _table_evidence_positions(parts)
        openings = {p.trailing[1:]: i for i, p in enumerate(parts) if p.trailing}
        split_origins = {}
        headers_by_part = defaultdict(list)
        bodies_by_part = defaultdict(list)
        owned_spans = defaultdict(dict)
        for key, (spelling, link) in markup.items():
            header, index = key
            if header and key not in pending_headers:
                continue
            if (location := positions.get(key)) is not None:
                idx, start, end = location
                owned_spans[idx][start, end] = index if header else -1
            elif header and not last_row:
                continue
            else:
                idx = append_evidence(texts, spelling, key, openings, split_origins)
                if idx is None:
                    pending_headers.discard(key)
                    continue
            if header:
                pending_headers.discard(key)
            if link is not None:
                if header:
                    headers_by_part[idx].append(index)
                else:
                    bodies_by_part[idx].append(link)

        return _attributed_table_parts(
            texts, parts, markup, header_links, headers_by_part, bodies_by_part, owned_spans, split_origins
        )

    if table_row_mode == "per_row":
        for row_idx, row in enumerate(table.rows):
            row_id = f"{table.table_id}:r{row_idx}"
            row_md = f"{header_md}\n{_format_table_row(row)}"
            row_md += definition_suffix(row_md)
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
                for text, p_idx, p_total, origin in oversized_parts(row, last_row=row_idx == len(table.rows) - 1):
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
                    row_defs.update(_table_cell_references(cell, environment, references))
        single_defs = header_defs | row_defs
        suffix = "\n\n" + "\n".join(single_defs.values()) if single_defs else ""
        single_len = len(header_md) + 1 + len(row_line) + len(suffix)
        if single_len > maximum:
            flushed = build_packed()
            if flushed is not None:
                yield flushed
            row_id = f"{table.table_id}:r{row_idx}"
            for text, p_idx, p_total, origin in oversized_parts(row, last_row=row_idx == len(table.rows) - 1):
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


def _leading_heading(text):
    tokens = _COMMONMARK_MD.parse(text, {})
    if tokens and tokens[0].type == "heading_open":
        return int(tokens[0].tag[1:]), tokens[1].content
    return None


def _section_identity(block):
    return block.get("section_key"), _heading_path(block)


def _section_runs(blocks):
    # A heading level is observable on the first slice only. Keep continuations
    # together even if Markdown skipped a level or omitted its H1.
    for _, group in groupby(blocks, key=_section_identity):
        yield list(group)


def _section_level(block):
    # Table formatting can omit the heading, and a Setext underline may be
    # outside the first slice. Path depth alone misses skipped heading levels.
    if level := block.get("heading_level"):
        return level
    heading = _leading_heading(str(block.get("text") or ""))
    return heading[0] if heading else len(_heading_path(block))


def _preceding_headings(blocks, start):
    # A demoted heading may now belong to its previous sibling. Recover the
    # preceding stack from first slices since path depth misses skipped levels.
    preceding_path = _heading_path(blocks[start - 1]) if start else []
    ancestors = {}
    for section in _section_runs(blocks[:start]):
        path = _heading_path(section[0])
        if path and path == preceding_path[: len(path)]:
            ancestors[len(path)] = section[0]
    stack = []
    for depth, title in enumerate(preceding_path, 1):
        ancestor = ancestors.get(depth)
        stack.append((_section_level(ancestor) if ancestor else depth, title))
    return stack


def _place_section(stack, section, heading, previous, *, inserted=False):
    if heading:
        while stack and stack[-1][0] >= heading[0]:
            stack.pop()
        stack.append(heading)
    path = [title for _, title in stack]
    for part in section:
        part["heading_path"] = path
        # Without its heading, the remaining prose continues the preceding section.
        if heading is None and previous is not None:
            part["section_key"] = previous.get("section_key")
        elif inserted:
            # An inserted heading starts a new run even when its path repeats.
            part.pop("section_key", None)
        if part.get("table_id"):
            if stack:
                part["heading_level"] = stack[-1][0]
            else:
                part.pop("heading_level", None)


def reconcile_heading_removals(blocks, removed):
    """Reparent all affected sections in one pass, even for multi-chunk removal."""
    stack = None
    start = 0
    for section in _section_runs(blocks):
        block = section[0]
        path = _heading_path(block)
        drop = block["chunk_id"] in removed and bool(path)
        # An omitted table heading belongs to the section, not its first data row.
        if drop and block.get("table_id") and not _leading_heading(block["text"]):
            drop = all(part["chunk_id"] in removed for part in section)
        if drop and stack is None:
            stack = _preceding_headings(blocks, start)
        if stack is not None and path:
            heading = None if drop else (_section_level(block), path[-1])
            _place_section(stack, section, heading, blocks[start - 1] if start else None)
        start += len(section)


def _adjacent_slices(previous, current):
    left, right = previous["locator"], current["locator"]
    return (
        not previous.get("table_id")
        and not current.get("table_id")
        and "line_start" in left
        and left["line_start"] == right.get("line_start")
        and left.get("block_char_start", 0) < right.get("block_char_start", 0) <= left["block_char_end"]
    )


def _slice_join(original, current, shared):
    """Return the preceding tail and copied prefix to omit, in their own coordinates."""
    if not shared or current.startswith(original):
        return 0, shared
    # Align from the unique body back towards the copy. In a repeated run this
    # keeps the body's suffix anchored when a prefix of the copy was removed.
    # Pin the common prefix when the edit falls inside the copy. A later
    # identical authored link must not be mistaken for the copied occurrence.
    prefix = len(os.path.commonprefix((original[:shared], current)))
    fixed = prefix if prefix < shared else 0
    edits = SequenceMatcher(None, original[fixed:][::-1], current[fixed:][::-1]).get_opcodes()
    links = None
    for kind, begin, end, _, new_end in reversed(edits):
        start = len(original) - end
        if start >= shared:
            break
        position = len(current) - new_end
        if kind == "equal":
            if len(original) - begin >= shared:
                return 0, position + shared - start
            continue
        if kind == "delete":
            # Removing a copy leaves its owner intact. A deletion inside a
            # surviving Markdown link edits that occurrence instead.
            if links is None:
                links = list(_source_links(current, {}))
            if not any(left < position < right for left, right, _ in links):
                continue
        return shared - start, position
    return 0, 0


def _slice_body(part, text, pieces, overlap, environment):
    original = part.get("import_text", part["text"])
    if text == original and ("import_text" in part or not part.get("manually_modified")):
        locator = part["locator"]
        end = locator["block_char_end"] - locator["block_char_start"]
        if not text.startswith("\n\n", end):
            return text
        body, definitions = text[:end], text[end + 2 :]
    else:
        body, separator, definitions = text.rpartition("\n\n")
        if not separator or "]:" not in definitions or _COMMONMARK_MD.parse(definitions, {}):
            return text
        if _open_fence_prefix("".join(pieces) + body[overlap:]):
            return text
    _COMMONMARK_MD.parse(definitions, environment)
    return body


def _source_block_slices(blocks, match, edited_text):
    """Reconstruct one uninterrupted Markdown block from immutable import coordinates."""
    first = last = blocks.index(match)
    while first and _adjacent_slices(blocks[first - 1], blocks[first]):
        first -= 1
    while last + 1 < len(blocks) and _adjacent_slices(blocks[last], blocks[last + 1]):
        last += 1
    slices = blocks[first : last + 1]
    pieces, spans, references = [], [], []
    end = 0
    for i, part in enumerate(slices):
        loc = part["locator"]
        shared = slices[i - 1]["locator"]["block_char_end"] - loc["block_char_start"] if i else 0
        original = part.get("import_text", part["text"])[: loc["block_char_end"] - loc["block_char_start"]]
        text = edited_text if part is match else part["text"]
        environment = {}
        body = _slice_body(part, text, pieces, shared, environment)
        references.append(environment.get("references", {}))
        trim, skip = _slice_join(original, body, shared)
        if trim and pieces[-1].endswith(original[shared - trim : shared]):
            pieces[-1] = pieces[-1][:-trim]
            end -= trim
            spans[-1] = (spans[-1][0], end)
        pieces.append(body[skip:])
        spans.append((max(0, end - skip), end + len(pieces[-1])))
        end = spans[-1][1]
    return slices, "".join(pieces), spans, references


def _split_block_prefix(blocks, start) -> str:
    match = blocks[start]
    if not match["locator"].get("block_char_start"):
        return ""
    slices, source, spans, _ = _source_block_slices(blocks, match, match["text"])
    return source[: spans[slices.index(match)][0]]


def _open_fence_prefix(prefix) -> str:
    """Return a minimal fence opener if preceding slices leave a fenced code block open."""
    if not prefix:
        return ""
    ends_line = prefix.endswith(("\n", "\r"))
    probe = prefix + ("" if ends_line else "\n") + "_PC_FENCE_PROBE_"
    line = probe.replace("\r\n", "\n").replace("\r", "\n").count("\n")
    for token in _COMMONMARK_MD.parse(probe, {}):
        if token.type == "fence" and token.map and token.map[0] <= line < token.map[1]:
            return f"{token.markup}\n" if ends_line else f"{token.markup}\nx"
    return ""


def _slice_source_links(text, fence_prefix=""):
    """Extract CommonMark links in ``text`` while honoring any open fence from earlier slices."""
    if not fence_prefix:
        return list(_source_links(text, {}))
    base = len(fence_prefix)
    return [
        (start - base, end - base, link) for start, end, link in _source_links(fence_prefix + text, {}) if start >= base
    ]


def _continues_fence(blocks, start, edited_text):
    """Recover the CommonMark context of a heading-like line in a split block."""
    prefix = _split_block_prefix(blocks, start)
    if not prefix:
        return False
    line = prefix.replace("\r\n", "\n").replace("\r", "\n").count("\n")
    return any(
        token.type == "fence" and token.map and token.map[0] <= line < token.map[1]
        for token in _COMMONMARK_MD.parse(prefix + edited_text, {})
    )


def _rebuild_split_heading(blocks, slices, source, owner_text):
    owner = slices[0]
    level = owner.get("heading_level") or owner["import_heading_level"]
    owner.setdefault("import_heading_level", level)
    # Replacing the entire first slice starts a standalone heading. A rename
    # that retains the imported join still owns the continuation.
    if len(slices) > 1:
        end = owner["locator"]["block_char_end"]
        start = slices[1]["locator"]["block_char_start"]
        baseline = owner.get("import_text", owner["text"])
        if start < end and not owner_text.endswith(baseline[start:end]):
            source = owner_text
    heading = _leading_heading(source)
    if heading:
        owner["heading_level"] = heading[0]
    else:
        owner.pop("heading_level", None)
    _reflow_sections(blocks, blocks.index(owner), level, heading)


def _reconcile_heading_edit(blocks, match, edited_text):
    """Update affected section paths after editing a leading Markdown heading."""
    if match["text"] == edited_text:
        return
    path = _heading_path(match)
    old = _leading_heading(match["text"])
    new = _leading_heading(edited_text)
    if old == new:
        return
    start = blocks.index(match)
    if new and _continues_fence(blocks, start, edited_text):
        return
    # A continuation can parse as a heading, e.g. a Setext tail left after
    # deleting the first slice. A replacement heading is an insertion there.
    continuation = start and _section_identity(blocks[start - 1]) == _section_identity(match)
    if old and (continuation or not path or not path[-1].startswith(old[1])):
        if new is None:
            return
        old = None
    previous_level = match.pop("heading_level", None) or (old and old[0])
    _reflow_sections(blocks, start, previous_level, new, continuation)


def _reflow_sections(blocks, start, previous_level, new, continuation=False):
    # Beyond a peer of both the old and the new heading, paths are unchanged.
    match = blocks[start]
    stop_level = min(level for level in (previous_level, new and new[0]) if level)
    stack = _preceding_headings(blocks, start)
    for section in _section_runs(blocks[start:]):
        block = section[0]
        heading = new
        if block is not match:
            level = _section_level(block)
            if level <= stop_level:
                break
            heading = level, _heading_path(block)[-1]
        inserted = block is match and new is not None and continuation
        _place_section(stack, section, heading, blocks[start - 1] if start else None, inserted=inserted)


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


def extract_doc_title(relative_doc_path: str, blocks: list[dict[str, object]], *, limit: int | None = 512) -> str:
    """Derive display title from first H1 heading or relative path stem."""
    fallback = None
    for section in _section_runs(blocks):
        block = section[0]
        hp = _heading_path(block)
        if not hp:
            continue
        if len(hp) == 1 and _section_level(block) == 1:
            return hp[0].strip()[:limit]
        if fallback is None:
            fallback = hp[0]
    if fallback is not None:
        return fallback.strip()[:limit]
    return PurePosixPath(relative_doc_path).stem[:limit] if relative_doc_path else ""


def build_doc_index(relative_doc_path: str, blocks: list[dict[str, object]]) -> DocumentIndex:
    """Build deterministic doc_index payload (title, identifiers, outline, abstract)."""
    # Extract identifiers before applying the storage limit to the display title.
    doc_title = extract_doc_title(relative_doc_path, blocks, limit=None)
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
        "doc_title": doc_title[:512],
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
    # Older chunks have multiplicities but no source spans. Prefer occurrences
    # followed by the renderer's ": " label separator for header links, and
    # occurrences in cell values for body links.
    labels = defaultdict(deque)
    values = defaultdict(deque)
    for pos, (_, end, link) in enumerate(previous):
        slots = labels if block["text"].startswith(": ", end) else values
        slots[link["anchor"], link["href"]].append(pos)
    origins = [None] * len(previous)
    for index, link in headers.items():
        key = (link["anchor"], link["href"])
        if slots := labels[key] or values[key]:
            origins[slots.popleft()] = index
    for link in reversed(block["table_body_links"]):
        key = (link["anchor"], link["href"])
        if slots := values[key] or labels[key]:
            origins[slots.pop()] = -1
    return origins


def _edit_link_keys(text, links):
    # A reference definition can change the resolved target without changing
    # the Markdown occurrence (or which slice owns it).
    return [(text[start:end], text[max(0, start - 24) : start], text[end : end + 24]) for start, end, _ in links]


def _contextual_link_key(parts, before, after):
    spelling, preceding, following = parts
    left = preceding[-before:] if before else ""
    right = following[:after]
    if not (left or right):
        return None
    return spelling, left, right


def _match_edited_links(old_keys, new_keys):
    # Transfer ownership only when both the Markdown spelling and surrounding
    # source text match. A newly written body link can reuse a removed prefix's href.
    # Each pass is linear in the link count, even for a 12,000-character edit
    # consisting entirely of repeated text or repeated links.
    unmatched_old = dict.fromkeys(range(len(old_keys)))
    unmatched_new = list(range(len(new_keys)))
    matched = {}
    for before, after in ((24, 24), (24, 0), (0, 24), (6, 6), (6, 0), (0, 6), (3, 0), (0, 3)):
        if not unmatched_old or not unmatched_new:
            break

        slots = defaultdict(deque)
        for old in unmatched_old:
            if (signature := _contextual_link_key(old_keys[old], before, after)) is not None:
                slots[signature].append(old)
        remaining = []
        for new in unmatched_new:
            if candidates := slots.get(_contextual_link_key(new_keys[new], before, after)):
                old = candidates.popleft()
                matched[new] = old
                del unmatched_old[old]
            else:
                remaining.append(new)
        unmatched_new = remaining
    # Use the slice boundary only after contextual matches. A new identical
    # link can be prepended to a copy whose original right context survives.
    if 0 in unmatched_old and 0 in unmatched_new:
        spelling, preceding, _ = old_keys[0]
        if not preceding and new_keys[0][:2] == (spelling, ""):
            matched[0] = 0
    return matched


def recover_header_copies(blocks, removed):
    """Recover split labels persisted before explicit copy provenance existed."""
    headers = defaultdict(dict)
    for block in blocks:
        if block["chunk_id"] in removed and block.get("table_header_links"):
            links = block["table_header_links"]
            indices = block.get("table_header_indices", range(len(links)))
            headers[block["table_id"]].update(zip(indices, links, strict=True))
    for block in blocks:
        lost = headers.get(block.get("table_id"))
        if (
            not lost
            or "table_body_links" not in block
            or "table_header_copies" in block
            or block["chunk_id"] in removed
        ):
            continue
        # A body link with the same destination is a separate occurrence.
        previous = list(_source_links(block["text"], {}))
        labels = Counter(
            (link["anchor"], link["href"])
            for (_, end, link), origin in zip(previous, _rendered_table_origins(block, previous, {}), strict=True)
            if origin is None and block["text"].startswith(": ", end)
        )
        for index, link in lost.items():
            key = link["anchor"], link["href"]
            if labels[key]:
                block.setdefault("table_header_copies", []).append((index, link))
                labels[key] -= 1


def _retain_header_copies(block, previous, edited, retained, origins, promoted):
    if copies := block.get("table_header_copies"):
        visible = defaultdict(deque)
        for pos, old in retained.items():
            if origins[old] is None:
                link = previous[old][2]
                visible[link["anchor"], link["href"]].append(edited[pos][2])
        kept = []
        for index, link in copies:
            if matches := visible[link["anchor"], link["href"]]:
                revised = matches.popleft()
                # Only the first surviving copy can redefine a lost header.
                if revised == link or index in promoted:
                    kept.append((index, revised))
        block["table_header_copies"] = kept


def _keeps_link_fragment(edited_text, fragment):
    # A trailing fragment belongs to the source link. Do not confuse a new
    # complete link with the same opening, even if only "[" fit before the cut.
    if not fragment.startswith("["):
        return False
    if edited_text.endswith(fragment):
        start = len(edited_text) - len(fragment)
    else:
        prefix, separator, definitions = edited_text.rpartition(fragment + "\n\n")
        if not separator or _COMMONMARK_MD.parse(definitions, {}):
            return False
        start = len(prefix)
    # Complete just the opening bracket for CommonMark. Its source position
    # must still parse as a link, even when the rest spans multiple slices.
    probe = edited_text[: start + 1] + "]()" + edited_text[start + 1 :]
    return any(begin == start for begin, _, _ in _source_links(probe, {}))


def _discard_removed_table_fragments(block, edited_text, headers, bodies_unseen):
    if headers or any(bodies_unseen.values()):
        fragment = block.get("table_link_fragment")
        if not fragment:  # Legacy rows only retained the source row locator.
            fragment = block["text"][block["text"].rfind("[") :]
        if not _keeps_link_fragment(edited_text, fragment):
            headers.clear()
            bodies_unseen.clear()
            block.pop("table_link_fragment", None)


def _retire_header_copies(blocks, owner, retired):
    """An explicit source edit supersedes copies. Deleting a chunk still permits failover."""
    if not retired:
        return
    for block in blocks:
        if block is owner or block.get("table_id") != owner["table_id"]:
            continue
        if "table_body_links" in block:
            if copies := block.get("table_header_copies"):
                block["table_header_copies"] = [(i, link) for i, link in copies if retired.get(i) != link]
        else:
            # Whole rows reparse the repeated thead. Retire only the corresponding
            # source occurrences, never identical links authored in a body cell.
            block.setdefault("retired_header_links", []).extend(retired.items())


def _promoted_header_copies(blocks, block):
    """After a removal, the first surviving occurrence is the source for later edits."""
    copies = dict(block.get("table_header_copies", ()))
    if "table_body_links" not in block and block.get("table_id") and "table_header_links" not in block:
        copies = dict(enumerate(_table_header_links(block["text"])))
    if not copies:
        return {}
    for earlier in blocks:
        if earlier is block:
            break
        if earlier.get("table_id") != block["table_id"]:
            continue
        if "table_body_links" not in earlier:
            return {}  # A whole row contains the complete header.
        for index in earlier.get("table_header_indices", range(len(earlier.get("table_header_links", ())))):
            copies.pop(index, None)
        for index, _ in earlier.get("table_header_copies", ()):
            copies.pop(index, None)
        if not copies:
            break
    return copies


def _edit_whole_header(blocks, block, edited_text, original):
    # Match by occurrence, not position: removing an earlier link shifts all
    # later columns, but does not change their identities in generated copies.
    slots = defaultdict(deque)
    for index, link in original.items():
        slots[link["anchor"], link["href"]].append(index)
    revised = list(_table_header_links(edited_text))
    indices = []
    next_index = max(original, default=-1) + 1
    for link in revised:
        if matches := slots[link["anchor"], link["href"]]:
            index = matches.popleft()
            original.pop(index)
        else:
            index = next_index
            next_index += 1
        indices.append(index)
    _retire_header_copies(blocks, block, original)
    block.update(table_header_links=revised, table_header_indices=indices)


def reconcile_table_link_edit(blocks, block, edited_text):
    """Keep copied links synthetic on edit, while treating new visible occurrences as authored."""
    header_links = block.get("table_header_links", ())
    indices = block.get("table_header_indices", range(len(header_links)))
    original = dict(zip(indices, header_links, strict=True))
    promoted = _promoted_header_copies(blocks, block)
    if "table_body_links" not in block and ("table_header_links" in block or promoted):
        _edit_whole_header(blocks, block, edited_text, original | promoted)
        return
    if "table_body_links" not in block or (block.get("manually_modified") and "table_edit_origins" not in block):
        # Historical edits have no trustworthy pre-edit attribution.
        return
    previous = list(_source_links(block["text"], {}))
    headers = original.copy()
    origins = _rendered_table_origins(block, previous, headers)
    # Some long authored links have no intact rendered occurrence. Preserve their
    # existing row locator when reconciling edits to the visible text.
    bodies_unseen = Counter((link["anchor"], link["href"]) for link in block["table_body_links"])

    edited = list(_source_links(edited_text, {}))
    retained = _match_edited_links(_edit_link_keys(block["text"], previous), _edit_link_keys(edited_text, edited))
    for (_, _, link), owner in zip(previous, origins, strict=True):
        if owner == -1:
            bodies_unseen[link["anchor"], link["href"]] -= 1
        elif owner is not None:
            headers.pop(owner)

    _discard_removed_table_fragments(block, edited_text, headers, bodies_unseen)
    _retain_header_copies(block, previous, edited, retained, origins, promoted)
    bodies = [
        MarkdownLink(anchor=anchor, href=href) for (anchor, href), count in bodies_unseen.items() for _ in range(count)
    ]
    edited_origins = []
    for pos, (_, _, link) in enumerate(edited):
        owner = origins[retained[pos]] if pos in retained else -1
        edited_origins.append(owner)
        if owner == -1:
            bodies.append(link)
        elif owner is not None:
            headers[owner] = link
    indices = sorted(headers)
    surviving = dict(block.get("table_header_copies", ())) | headers
    retired = {i: link for i, link in (original | promoted).items() if surviving.get(i) != link}
    _retire_header_copies(blocks, block, retired)
    block.update(
        table_edit_origins=edited_origins,
        table_header_indices=indices,
        table_header_links=[headers[i] for i in indices],
        table_body_links=bodies,
    )


def _rebuild_paragraph_links(slices, source, spans, references):
    """Assign each occurrence once, preferring the first slice that contains it in full."""
    for part in slices:
        part["source_links"] = []
        part["source_edit_origins"] = []
        part.pop("source_link_fragment", None)
    local_counts = [0] * len(slices)
    owner = 0
    # Parse once with all labels. The opening owner's definitions take
    # precedence, with the earliest surviving definition as fallback.
    fallback = {label: definition for local in reversed(references) for label, definition in local.items()}
    for begin, finish, link, label in _labeled_source_links(source, {"references": fallback}):
        # Notes after a generated definition make it prose. Keep the notes, but don't
        # resolve the copied label as a shortcut against another slice's definition.
        if (
            source.startswith(f': <{link["href"]}> "', finish)
            and source[begin:finish] == f"[{link['anchor']}]"
            and source[max(0, begin - 2) : begin] == "\n\n"
        ):
            continue
        while finish > spans[owner][1] and owner + 1 < len(slices) and spans[owner + 1][0] <= begin:
            owner += 1
        part = slices[owner]
        if label in references[owner]:
            link["href"] = references[owner][label]["href"]
        part["source_links"].append(link)
        if finish > spans[owner][1]:
            part["source_link_fragment"] = source[begin : spans[owner][1]]
            continue
        part["source_edit_origins"].append(local_counts[owner])
        # A complete overlap copy occupies a local position without owning a link.
        for i in range(owner, len(slices)):
            if spans[i][0] > begin:
                break
            local_counts[i] += 1


def reconcile_markdown_edit(blocks, match, edited_text):
    """Use the same reconstructed source for the section and its link owners."""
    if match.get("table_id"):
        _reconcile_heading_edit(blocks, match, edited_text)
        reconcile_table_link_edit(blocks, match, edited_text)
        return
    slices, source, spans, references = _source_block_slices(blocks, match, edited_text)
    if len(slices) > 1:
        # Until the first edit the stored text itself is the import baseline.
        match.setdefault("import_text", match["text"])
    owner = slices[0]
    if owner.get("heading_level") or owner.get("import_heading_level"):
        _rebuild_split_heading(blocks, slices, source, edited_text if owner is match else owner["text"])
    else:
        _reconcile_heading_edit(blocks, match, edited_text)
    if any("source_links" in part for part in slices) or (len(slices) > 1 and "[" in source):
        _rebuild_paragraph_links(slices, source, spans, references)


def reconcile_slice_removals(blocks, removed):
    """Reparse surviving runs independently, never across a missing slice."""
    reconcile_heading_removals(blocks, removed)
    affected_lines = {
        b["locator"]["line_start"]
        for b in blocks
        if b["chunk_id"] in removed and "block_char_start" in b["locator"] and "line_start" in b["locator"]
    }
    blocks = [block for block in blocks if block["chunk_id"] not in removed]
    for i, block in enumerate(blocks):
        if block.get("table_id") or block["locator"].get("line_start") not in affected_lines:
            continue
        if i and _adjacent_slices(blocks[i - 1], block):
            continue
        slices, source, spans, references = _source_block_slices(blocks, block, block["text"])
        if block.get("import_heading_level") or block.get("heading_level"):
            _rebuild_split_heading(blocks, slices, source, block["text"])
        if any("source_links" in part for part in slices):
            _rebuild_paragraph_links(slices, source, spans, references)
    return blocks


def _following_slices(blocks, first):
    row = blocks[first].get("row_id")
    for pos in range(first + 1, len(blocks)):
        previous, block = blocks[pos - 1], blocks[pos]
        if row != block.get("row_id"):
            break
        if row:
            if block["part_index"] != previous["part_index"] + 1:
                break
        elif not _adjacent_slices(previous, block):
            break
        yield previous, block
        if "table_split_origin" in block or block.get("table_link_fragment") or block.get("source_link_fragment"):
            break


def _continued_table_link(blocks, first):
    pieces = []
    environment = {}
    following = (part for _, part in _following_slices(blocks, first))
    for part in chain((blocks[first],), following):
        text = part["text"]
        if pieces:
            text = text.removeprefix(part.get("table_continuation_prefix", ""))
        body, separator, definitions = text.rpartition("\n\n")
        if separator and "]:" in definitions and not _COMMONMARK_MD.parse(definitions, environment):
            text = body
        pieces.append(text)
    for begin, end, link in _source_links("".join(pieces), environment):
        if begin < len(pieces[0]) < end:
            return link
    return None


def recover_table_continuations(blocks):
    """Convert legacy fragment snapshots to immutable row origins before editing."""
    for i, owner in enumerate(blocks):
        if not owner.get("table_link_fragment"):
            continue
        for _, part in _following_slices(blocks, i):
            part.setdefault("table_continuation_prefix", part["text"][: part.get("link_overlap", 0)])
        previous = _continued_table_link(blocks, i)
        for field in ("table_body_links", "table_header_links"):
            links = owner.get(field, [])
            if previous in links:
                pos = len(links) - 1 - links[::-1].index(previous)
                origin = -1
                if field == "table_header_links":
                    indices = owner.setdefault("table_header_indices", list(range(len(links))))
                    origin = indices.pop(pos)
                links.pop(pos)
                owner["table_split_origin"] = origin
                owner.pop("table_link_fragment")
                break


def _table_header_links(text):
    # Parse only links inside thead; identical body occurrences are independent.
    header = False
    for token in _TABLE_MD.parse(text, {}):
        if token.type == "thead_open":
            header = True
        elif token.type == "thead_close":
            return
        elif header and token.children:
            yield from _inline_links(token.children)


def _parse_markdown_links(block, seen_headers) -> Iterator[MarkdownLink]:
    # Normal table chunks preserve thead/tbody, including chunks written by
    # previous versions. A genuine body link may be identical to a header link.
    header = None
    table_id = block.get("table_id")
    indices = block.get("table_header_indices")
    seen_headers.update(
        (table_id, index, link["anchor"], link["href"]) for index, link in block.get("retired_header_links", ())
    )
    for token in _TABLE_MD.parse(block["text"], {}):
        if table_id and token.type == "thead_open":
            header = []
        elif token.type == "thead_close" and header is not None:
            yield from _header_occurrences(table_id, header, seen_headers, indices)
            indices = None
            header = None
        elif token.children:
            if header is None:
                yield from _inline_links(token.children)
            else:
                header.extend(_inline_links(token.children))


def _block_links(block, seen_headers, blocks=None, idx=0) -> Iterator[MarkdownLink]:
    text = block["text"]
    if "source_links" in block and (not block.get("manually_modified") or "source_edit_origins" in block):
        yield from block["source_links"]
        return
    table_id = block.get("table_id")
    if "table_body_links" in block and (not block.get("manually_modified") or "table_edit_origins" in block):
        # Split rows render column labels as ordinary inline text.
        yield from _header_occurrences(
            table_id, block.get("table_header_links", ()), seen_headers, block.get("table_header_indices")
        )
        # A surviving repeated label is valid evidence if its original slice
        # was removed. The source index deduplicates it against intact owners.
        for index, link in block.get("table_header_copies", ()):
            yield from _header_occurrences(table_id, [link], seen_headers, [index])
        yield from block["table_body_links"]
        if blocks is not None and "table_split_origin" in block and (link := _continued_table_link(blocks, idx)):
            origin = block["table_split_origin"]
            if origin == -1:
                yield link
            else:
                yield from _header_occurrences(table_id, [link], seen_headers, [origin])
        return
    if "](" not in text and "][" not in text and "]:" not in text:
        return
    if blocks is not None and not table_id:
        fence_prefix = _open_fence_prefix(_split_block_prefix(blocks, idx))
        if fence_prefix:
            yield from (link for _, _, link in _slice_source_links(text, fence_prefix))
            return
    yield from _parse_markdown_links(block, seen_headers)


def extract_markdown_links(blocks: list[dict[str, object]], source_path: str) -> list[dict[str, str]]:
    """Extract normalized intra-collection relative links from parsed Markdown chunks."""
    base_dir = posixpath.dirname(source_path)
    results: list[dict[str, str]] = []
    seen_headers = set()
    for idx, block in enumerate(blocks):
        for link in _block_links(block, seen_headers, blocks, idx):
            norm = _normalize_relative_href(link["href"], base_dir)
            if norm is None:
                continue
            target_path, target_fragment = norm
            anchor = link["anchor"]
            results.append({
                "source_section_key": str(block.get("section_key") or "_root#0"),
                "source_chunk_id": str(block.get("chunk_id") or ""),
                "anchor_text": anchor[:512],
                "anchor_identifier": extract_anchor_identifier(anchor),
                "target_path": target_path,
                "target_path_hash": hashlib.sha256(target_path.encode("utf-8")).hexdigest(),
                "target_fragment": target_fragment,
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


def _needs_heading_evidence(heading):
    if "[" in heading.text or not heading.heading_path:
        return True
    # Clipping an ancestor is harmless when the leaf still fits in full.
    section = _trim_prefix(" > ".join(heading.heading_path), _SECTION_PREFIX_CHARS)
    return not section.endswith(heading.heading_path[-1])


def _pack_markdown_with_tables(
    blocks: tuple[ParsedBlock, ...], maximum: int
) -> list[tuple[ParsedBlock, str | None, TableBlock | None]]:
    """Pack adjacent Markdown blocks while parsing each table at most once."""
    packed: list[tuple[ParsedBlock, str | None, TableBlock | None]] = []
    for block in blocks:
        table_obj = _parse_table_from_markdown(block.text, "t", block.heading_path, {})
        if packed and isinstance(block.locator, LineLocator) and not _heading_only_level(block.text):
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
                and _heading_only_level(previous.text)
                # A table may omit the heading from its display text. Keep
                # independent evidence when its path would be clipped in the index.
                and not (table_obj is not None and _needs_heading_evidence(previous))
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


def pack_markup(blocks: tuple[ParsedBlock, ...], maximum: int) -> list[ParsedBlock]:
    # Pack adjacent HTML blocks within a heading, anchored at the first node of the group.
    packed: list[ParsedBlock] = []
    for block in blocks:
        if packed and isinstance(block.locator, MarkupLocator) and block.locator.block != "heading":
            previous = packed[-1]
            if (
                isinstance(previous.locator, MarkupLocator)
                and previous.heading_path == block.heading_path
                and len(previous.text) + len(block.text) + 2 <= maximum
            ):
                # A merged chunk describes several nodes, so only the first path stays exact.
                locator = previous.locator
                if locator.block != block.locator.block:
                    locator = locator.model_copy(update={"block": None})
                packed[-1] = ParsedBlock(
                    text=f"{previous.text}\n\n{block.text}",
                    heading_path=block.heading_path,
                    locator=locator.model_copy(update={"language": None, "rows": None, "columns": None}),
                )
                continue
        packed.append(block)
    return packed


def _escape_boundary(value, position):
    """Keep a Markdown escape and its escaped character in the same fragment."""
    beginning = position
    while beginning and value[beginning - 1] == "\\":
        beginning -= 1
    return position - (position - beginning) % 2


def _text_chunks(value, maximum, overlap, references=None, *, literal=False):  # noqa: C901
    references = references or {}
    included_references = set()
    environment = {}
    if references:
        MarkdownIt("commonmark").parse("\n".join(references.values()), environment)
    identifiers = _table_identifiers(value, maximum)
    upcoming = next(identifiers, None)
    window = deque()
    start = 0
    while start < len(value):
        end = min(len(value), start + maximum)
        while window and window[0][1] <= start:
            window.popleft()
        while upcoming and upcoming[0] <= end:
            window.append(upcoming)
            upcoming = next(identifiers, None)
        if end < len(value):
            cuts = [
                value.rfind(delimiter, start + maximum // 2, end)
                for delimiter in ("\n\n", "\n", "。", ". ", "；", "; ")  # noqa: RUF001
            ]
            boundary = max(cuts)
            if boundary > start:
                end = boundary + 1
        while True:
            # Definitions can move the cut back into a different identifier.
            for left, right in window:
                if start < left < end < right:
                    end = left
                    break
            if literal and end < len(value):
                end = _escape_boundary(value, end)
                if end <= start:
                    raise ContentError("An escaped character does not fit the chunk size")  # noqa: TRY003
            text = value[start:end]
            if not references:
                break
            needed = required_references(text, environment)
            if needed:
                text += "\n\n" + "\n".join(needed.values())
            excess = len(text) - maximum
            if excess <= 0:
                included_references.update(needed)
                break
            end = max(start + 1, end - excess)
        yield start, end, text
        if end == len(value):
            break
        next_start = max(start + 1, end - overlap)
        # Leave room for an identifier deferred to the next slice, then
        # advance past any identifier that would be copied only in part.
        for left, right in window:
            if left == end:
                next_start = max(next_start, right - maximum)
        for left, right in window:
            if left < next_start < right <= end:
                next_start = right
        if literal:
            next_start = _escape_boundary(value, next_start)
        start = next_start if next_start > start else end
    if references.keys() - included_references:
        raise ContentError("Reference links do not fit the chunk size; increase max_chars")  # noqa: TRY003


def _code_chunks(value, start, stop, language, maximum, overlap):
    while start < stop:
        # Serialized size grows monotonically with the payload. Binary search also bounds work
        # for adversarial backtick runs that require a fence wider than the usual three ticks.
        low, high, end = start + 1, min(stop, start + maximum), start
        while low <= high:
            middle = (low + high) // 2
            if len(_fenced_code(value[start:middle], language)) <= maximum:
                end, low = middle, middle + 1
            else:
                high = middle - 1
        if end == start:
            raise ContentError("A code fence does not fit the chunk size; increase max_chars")  # noqa: TRY003
        if end < stop:
            boundary = value.rfind("\n", start + (end - start) // 2, end)
            if boundary > start:
                end = boundary + 1
        yield start, end, _fenced_code(value[start:end], language)
        if end == stop:
            break
        start = max(start + 1, end - overlap)


def _html_chunks(value, maximum, overlap):
    """Split rendered HTML by Markdown structure, closing every code fragment independently."""
    if len(value) <= maximum:
        yield 0, len(value), value
        return
    lines = io.StringIO(value, newline="").readlines()
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    cursor = 0
    for token in MarkdownIt("commonmark").parse(value):
        if token.type != "fence" or token.map is None:
            continue
        first, last = token.map
        opening, closing = offsets[first], offsets[last]
        if value[cursor:opening].strip():
            for start, end, text in _text_chunks(value[cursor:opening], maximum, overlap, literal=True):
                yield cursor + start, cursor + end, text
        if closing - opening <= maximum:
            yield opening, closing, value[opening:closing]
        else:
            # HTML code is serialized by _fenced_code: remove its original opening/closing lines
            # and the structural newline before the closing fence, then budget new fences.
            payload_start, payload_end = offsets[first + 1], offsets[last - 1] - 1
            yield from _code_chunks(value, payload_start, payload_end, token.info, maximum, overlap)
        cursor = closing
    if value[cursor:].strip():
        for start, end, text in _text_chunks(value[cursor:], maximum, overlap, literal=True):
            yield cursor + start, cursor + end, text


def chunk_document(document: ParsedDocument, config, *, structured=True):  # noqa: C901
    maximum, overlap = config["max_chars"], config["overlap"]
    table_row_mode = config.get("table_row_mode", "packed")
    max_chunks = config.get("max_chunks_per_doc", 2000)
    if overlap >= maximum:
        raise ContentError("Overlap must be smaller than chunk size")  # noqa: TRY003
    markdown = document.format == "markdown"
    if markdown:
        packed = _pack_markdown_with_tables(document.blocks, maximum)
    else:
        blocks = pack_markup(document.blocks, maximum) if document.format == "html" else document.blocks
        packed = [(block, None, None) for block in blocks]

    # Assign collision-free section_keys across packed blocks before chunk emission.
    seen_sections: dict[str, int] = {}
    prev_path_str: str | None = None
    current_sec_key = "_root#0"
    block_section_keys: list[str] = []
    heading_starts = {
        block.locator.lines.start: (level, len(block.text))
        for block in document.blocks
        if markdown and isinstance(block.locator, LineLocator) and (level := _heading_only_level(block.text))
    }
    # Packing keeps the first node path even when merging a heading with prose clears its block kind.
    markup_headings = {
        block.locator.path
        for block in document.blocks
        if isinstance(block.locator, MarkupLocator) and block.locator.block == "heading"
    }
    for block, leading_heading, _ in packed:
        path_str = " > ".join(block.heading_path) if block.heading_path else "_root"
        if (
            path_str != prev_path_str
            or leading_heading is not None
            or (isinstance(block.locator, MarkupLocator) and block.locator.path in markup_headings)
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
        heading = heading_starts.get(block.locator.lines.start) if isinstance(block.locator, LineLocator) else None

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
                if heading and heading[0] != len(block.heading_path):
                    item["heading_level"] = heading[0]
                if not legacy:
                    item["source_locator"] = block.locator.model_dump(mode="json", exclude_none=True)
                item["chunk_id"] = identity("parsed", len(chunks), item)
                if structured and legacy:
                    item["source_locator"] = block.locator.model_dump(mode="json", exclude_none=True)
                chunks.append(item)
                if len(chunks) > max_chunks:
                    raise ContentError(f"Document exceeds {max_chunks} chunks; split the input document")  # noqa: TRY003
            continue

        positioned = None
        if markdown and "[" in value:
            definitions = "\n".join(references.values())
            if len(value) + len(definitions) + 2 > maximum:
                environment = {}
                if definitions:
                    _COMMONMARK_MD.parse(definitions, environment)
                positioned = iter(_source_links(value, environment))
        next_link = next(positioned, None) if positioned is not None else None
        slices = (
            _html_chunks(value, maximum, overlap)
            if document.format == "html"
            else _text_chunks(value, maximum, overlap, references)
        )
        slices = list(islice(slices, max_chunks - len(chunks) + 1))
        for idx, (start, end, text) in enumerate(slices):
            item = {
                "text": text,
                "heading_path": list(block.heading_path),
                "section_key": sec_key,
                "locator": {**legacy, "block_char_start": start, "block_char_end": end},
                "manually_modified": False,
                "length": len(text),
            }
            if heading and start == 0 and end < heading[1]:
                item["heading_level"] = heading[0]
                item["import_heading_level"] = heading[0]
            if positioned is not None:
                next_start = slices[idx + 1][0] if idx + 1 < len(slices) else end
                links = []
                while next_link is not None and next_link[0] < end:
                    begin, finish, link = next_link
                    if finish > end and next_start <= begin:
                        # The overlap can still place the entire occurrence in a later slice.
                        break
                    if finish > end:
                        item["source_link_fragment"] = value[begin:end]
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
    return chunks
