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
import re
from copy import deepcopy
from importlib.metadata import version
from inspect import getsource
from pathlib import Path, PurePosixPath
from typing import Annotated
from uuid import uuid4

from lxml import etree
from lxml.etree import XMLSyntaxError
from markdown_it import MarkdownIt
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


def relative_path(value):
    if "\x00" in value:
        raise ContentError("File paths must not contain null characters")  # noqa: TRY003
    path = PurePosixPath(value)
    if not value or "\\" in value or path.is_absolute() or any(p in {"", ".", ".."} for p in value.split("/")):
        raise ContentError("Use a nonempty normalized relative path")  # noqa: TRY003
    if path.suffix.lower() not in EXTENSIONS:
        raise ContentError("Only Markdown, HTML and standalone PNG, JPEG and WebP images are supported")  # noqa: TRY003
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


def pack_markdown(blocks: tuple[ParsedBlock, ...], maximum: int) -> list[ParsedBlock]:
    # Pack adjacent Markdown blocks within a heading, retaining their complete source line range.
    packed: list[ParsedBlock] = []
    for block in blocks:
        if packed and isinstance(block.locator, LineLocator):
            previous = packed[-1]
            if (
                isinstance(previous.locator, LineLocator)
                and previous.heading_path == block.heading_path
                and len(previous.text) + len(block.text) + 2 <= maximum
            ):
                packed[-1] = ParsedBlock(
                    text=f"{previous.text}\n\n{block.text}",
                    heading_path=block.heading_path,
                    locator=LineLocator(lines=Span(start=previous.locator.lines.start, end=block.locator.lines.end)),
                    references=tuple((dict(previous.references) | dict(block.references)).items()),
                )
                continue
        packed.append(block)
    return packed


def pack_markup(blocks: tuple[ParsedBlock, ...], maximum: int) -> list[ParsedBlock]:
    # Pack adjacent HTML blocks within a heading, anchored at the first node of the group.
    packed: list[ParsedBlock] = []
    for block in blocks:
        if packed and isinstance(block.locator, MarkupLocator):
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
    start = 0
    while start < len(value):
        end = min(len(value), start + maximum)
        if end < len(value):
            cuts = [
                value.rfind(delimiter, start + maximum // 2, end)
                for delimiter in ("\n\n", "\n", "。", ". ", "；", "; ")  # noqa: RUF001
            ]
            boundary = max(cuts)
            if boundary > start:
                end = boundary + 1
        if literal and end < len(value):
            end = _escape_boundary(value, end)
            if end <= start:
                raise ContentError("An escaped character does not fit the chunk size")  # noqa: TRY003
        text = value[start:end]
        if references:
            while True:
                needed = required_references(value[start:end], environment)
                suffix = "\n\n" + "\n".join(needed.values()) if needed else ""
                text = value[start:end] + suffix
                excess = len(text) - maximum
                if excess <= 0:
                    break
                end = max(start + 1, end - excess)
            included_references.update(needed)
        yield start, end, text
        if end == len(value):
            break
        next_start = max(start + 1, end - overlap)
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


def chunk_document(document: ParsedDocument, config, *, structured=True):
    maximum, overlap = config["max_chars"], config["overlap"]
    if overlap >= maximum:
        raise ContentError("Overlap must be smaller than chunk size")  # noqa: TRY003
    markdown = document.format == "markdown"
    if markdown:
        packed = pack_markdown(document.blocks, maximum)
    elif document.format == "html":
        packed = pack_markup(document.blocks, maximum)
    else:
        packed = document.blocks
    chunks = []
    for block in packed:
        legacy = legacy_location(block.locator, legacy_lines=markdown)
        slices = (
            _html_chunks(block.text, maximum, overlap)
            if document.format == "html"
            else _text_chunks(block.text, maximum, overlap, dict(block.references))
        )
        for start, end, text in slices:
            item = {
                "text": text,
                "heading_path": list(block.heading_path),
                "locator": {**legacy, "block_char_start": start, "block_char_end": end},
                "manually_modified": False,
                "length": len(text),
            }
            if not legacy:
                item["source_locator"] = block.locator.model_dump(mode="json", exclude_none=True)
            item["chunk_id"] = identity("parsed", len(chunks), item)
            if structured and legacy:
                item["source_locator"] = block.locator.model_dump(mode="json", exclude_none=True)
            chunks.append(item)
            if len(chunks) > 2000:
                raise ContentError("Document exceeds 2000 chunks; split the input document")  # noqa: TRY003
    return chunks
