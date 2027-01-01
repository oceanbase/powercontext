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

"""PDF page sessions using PDFium for metadata, text, and rendering.

The adapter is intentionally assembled outside the product registry. Worker and
publication integration consume this same shared session contract.
"""

from __future__ import annotations

import hashlib
import math
import unicodedata
from bisect import bisect_left, bisect_right
from collections import defaultdict
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass, replace
from functools import partial
from importlib.metadata import version
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING

from pc_knowledge_base.models import identity
from pc_knowledge_base.parser_contract import (
    ContentError,
    FormatCapability,
    Geometry,
    Locator,
    PageAsset,
    PageCheckpoint,
    PageLocator,
    PageParseResult,
    PageProcessingReport,
    PageResultAssembler,
    ParsedBlock,
    ParsedDocument,
    ParseFailure,
    ParserAdapter,
    ParserProfile,
    ParseWarning,
    PreflightCounts,
    RasterSize,
    ResourceLimits,
    page_coverage,
)
from pc_knowledge_base.pdf_metadata import PdfMetadata, read_pdf_metadata

if TYPE_CHECKING:
    from pc_knowledge_base.pdf_ocr import OcrRegion, PdfOcr

LIMITS = ResourceLimits(input_bytes=50_000_000, pages=1000, output_bytes=100_000_000)
CAPABILITY = FormatCapability(format="pdf", extensions=(".pdf",), limits=LIMITS, ocr=True)


def pdf_profile() -> ParserProfile:
    from pypdfium2.version import PDFIUM_INFO

    from pc_knowledge_base.pdf_ocr import profile_config

    ocr_config = profile_config()
    return ParserProfile(
        parser="pdfium-rapidocr",
        version="1",
        config_digest=identity(
            LIMITS.model_dump(mode="json"),
            "page-reports=1;target-dpi=200;edge=2000",
            Path(__file__).read_bytes().hex(),
            version("pypdfium2"),
            str(PDFIUM_INFO),
            ocr_config,
            Path(__file__).with_name("pdf_fusion.py").read_bytes().hex(),
            Path(__file__).with_name("pdf_coverage.py").read_bytes().hex(),
            Path(__file__).with_name("pdf_metadata.py").read_bytes().hex(),
        ),
        model_digest=identity(ocr_config["assets"]),
    )


@dataclass(frozen=True)
class PageGeometry:
    bounds: tuple[float, float, float, float]
    rotation: int
    unit: float

    @property
    def unrotated(self) -> PageGeometry:
        return replace(self, rotation=0) if self.rotation else self

    @property
    def transform(self):
        left, bottom, right, top = (v * self.unit for v in self.bounds)
        width, height = right - left, top - bottom
        return {
            0: (1 / width, 0, -left / width, 0, -1 / height, top / height),
            90: (0, 1 / height, -bottom / height, 1 / width, 0, -left / width),
            180: (-1 / width, 0, right / width, 0, 1 / height, -bottom / height),
            270: (0, -1 / height, top / height, -1 / width, 0, right / width),
        }[self.rotation]

    def canonical(self, x, y):
        a, b, c, d, e, f = self.transform
        return a * x * self.unit + b * y * self.unit + c, d * x * self.unit + e * y * self.unit + f

    def canonical_box(self, polygon):
        xs, ys = zip(*(self.canonical(x, y) for x, y in polygon), strict=True)
        return min(xs), min(ys), max(xs), max(ys)

    def locator(self, page, polygon):
        return PageLocator(
            page=page,
            region=Geometry(
                origin="bottom_left",
                unit="point",
                reference_box="crop_box",
                frame="unrotated_page",
                bounds=(
                    self.bounds[0] * self.unit,
                    self.bounds[1] * self.unit,
                    self.bounds[2] * self.unit,
                    self.bounds[3] * self.unit,
                ),
                native_to_canonical=self.transform,
                native_polygon=tuple((x * self.unit, y * self.unit) for x, y in polygon),
            ),
        )

    def from_raster(self, polygon, width, height):
        a, b, c, d, e, f = self.transform
        determinant = a * e - b * d
        left, bottom, right, top = self.bounds
        points = []
        for x, y in polygon:
            x, y = x / width - c, y / height - f
            native_x = (e * x - b * y) / determinant / self.unit
            native_y = (-d * x + a * y) / determinant / self.unit
            # OCR polygons are clipped in raster space. The inverse can round
            # a point on the raster edge outside the CropBox by a few ulps.
            points.append((min(right, max(left, native_x)), min(top, max(bottom, native_y))))
        return tuple(points)

    def raster_bounds(self, polygon, width, height):
        left, top, right, bottom = self.canonical_box(polygon)
        return (
            max(0, math.floor(left * width)),
            max(0, math.floor(top * height)),
            min(width, math.ceil(right * width)),
            min(height, math.ceil(bottom * height)),
        )


@dataclass(frozen=True)
class TextRegion:
    text: str
    box: tuple[float, float, float, float]  # top-left layout coordinates in reading orientation
    polygon: tuple[tuple[float, float], ...]  # unrotated canvas coordinates
    spans_columns: bool = False
    glyph_centers: tuple[tuple[str, float], ...] = ()
    ink_band: tuple[float, float] | None = None  # bottom and top in unrotated page coordinates
    text_object_id: int | None = None
    space_before: bool = False

    def fit_to_ink(self, geometry: PageGeometry) -> TextRegion:
        if self.ink_band is None:
            return self
        bottom, top = self.ink_band
        box = geometry.canonical_box(((self.polygon[0][0], bottom), (self.polygon[2][0], top)))
        return replace(self, box=box, ink_band=None)


class NativeOcrRequired(ValueError):
    """Native text exists but cannot establish the visible page transcription."""


def _check_native_visibility(obj):
    import ctypes

    import pypdfium2.raw as raw

    for index in range(raw.FPDFPageObj_CountMarks(obj)):
        mark = raw.FPDFPageObj_GetMark(obj, index)
        size = ctypes.c_ulong()
        if not raw.FPDFPageObjMark_GetName(mark, None, 0, ctypes.byref(size)):
            raise NativeOcrRequired("Unknown marked text visibility")  # noqa: TRY003
        if size.value == 6:
            name = (ctypes.c_ushort * 3)()
            if not raw.FPDFPageObjMark_GetName(mark, name, 6, ctypes.byref(size)) or tuple(name) == (79, 67, 0):
                raise NativeOcrRequired("Optional content requires visual verification")  # noqa: TRY003
    clip = raw.FPDFPageObj_GetClipPath(obj)
    # This pinned PDFium returns -1 for the empty/default clip object.
    if clip and raw.FPDFClipPath_CountPaths(clip) > 0:
        raise NativeOcrRequired("Active text clipping requires visual verification")  # noqa: TRY003
    mode = raw.FPDFTextObj_GetTextRenderMode(obj)
    colors = []
    for color_api in (
        (raw.FPDFPageObj_GetFillColor,)
        if mode == 0
        else (raw.FPDFPageObj_GetStrokeColor,)
        if mode == 1
        else (raw.FPDFPageObj_GetFillColor, raw.FPDFPageObj_GetStrokeColor)
    ):
        channels = [ctypes.c_uint() for _ in range(4)]
        if not color_api(obj, *(ctypes.byref(channel) for channel in channels)):
            raise NativeOcrRequired("Unknown text paint")  # noqa: TRY003
        colors.append(tuple(channel.value for channel in channels))
    if (
        not colors
        or any(alpha != 255 for _, _, _, alpha in colors)
        or all(min(red, green, blue) >= 250 for red, green, blue, _ in colors)
    ):
        raise NativeOcrRequired("Uncertain text visibility")  # noqa: TRY003


def _requires_visual(obj, text_bounds):  # noqa: C901
    """Only unfilled, axis-aligned rules beside text qualify as decoration."""
    import ctypes

    import pypdfium2.raw as raw

    if obj.type == raw.FPDF_PAGEOBJ_TEXT:
        return False
    if obj.type != raw.FPDF_PAGEOBJ_PATH or not text_bounds:
        return True
    fill, stroke = ctypes.c_int(), raw.FPDF_BOOL()
    if (
        not raw.FPDFPath_GetDrawMode(obj, ctypes.byref(fill), ctypes.byref(stroke))
        or fill.value != 0
        or not stroke.value
    ):
        return True
    count = raw.FPDFPath_CountSegments(obj)
    if count not in (2, 4, 5):
        return True
    matrix = obj.get_matrix()
    stroke_width = ctypes.c_float()
    if not raw.FPDFPageObj_GetStrokeWidth(obj, ctypes.byref(stroke_width)):
        return True
    padding = stroke_width.value * max(math.hypot(matrix.a, matrix.b), math.hypot(matrix.c, matrix.d))
    if not math.isfinite(padding) or padding <= 0:
        return True
    points = []
    closed = False
    for index in range(count):
        segment = raw.FPDFPath_GetPathSegment(obj, index)
        x, y = ctypes.c_float(), ctypes.c_float()
        if (
            not segment
            or raw.FPDFPathSegment_GetType(segment) not in (raw.FPDF_SEGMENT_MOVETO, raw.FPDF_SEGMENT_LINETO)
            or not raw.FPDFPathSegment_GetPoint(segment, ctypes.byref(x), ctypes.byref(y))
        ):
            return True
        points.append(matrix.on_point(x.value, y.value))
        closed = bool(raw.FPDFPathSegment_GetClose(segment))
    if any(not all(math.isfinite(value) for value in point) for point in points):
        return True
    if closed:
        points.append(points[0])
    for (x1, y1), (x2, y2) in pairwise(points):
        if not (math.isclose(x1, x2, abs_tol=1e-4) or math.isclose(y1, y2, abs_tol=1e-4)):
            return True
        # Conservative painted extent covers stroke caps/joins. A border's empty
        # interior is not painted; test each segment rather than the overall box.
        left, bottom, right, top = (
            min(x1, x2) - padding,
            min(y1, y2) - padding,
            max(x1, x2) + padding,
            max(y1, y2) + padding,
        )
        if any(
            left < text_right and right > text_left and bottom < text_top and top > text_bottom
            for text_left, text_bottom, text_right, text_top in text_bounds
        ):
            return True
    return False


def _enclose(regions):
    return (
        min(r.box[0] for r in regions),
        min(r.box[1] for r in regions),
        max(r.box[2] for r in regions),
        max(r.box[3] for r in regions),
    )


def _polygon(regions):
    points = [point for region in regions for point in region.polygon]
    left, bottom = min(p[0] for p in points), min(p[1] for p in points)
    right, top = max(p[0] for p in points), max(p[1] for p in points)
    return ((left, bottom), (right, bottom), (right, top), (left, top))


def _reading_columns(regions):
    ordered = sorted(regions, key=lambda region: region.box[0])
    columns = [[ordered[0]]]
    right = ordered[0].box[2]
    for region in ordered[1:]:
        if region.box[0] > right:
            columns.append([])
        columns[-1].append(region)
        right = max(right, region.box[2])
    if len(columns) == 1:
        return columns

    # Horizontally disjoint regions only share a column order within the same
    # vertical band. A centered heading above both columns starts its own band.
    spans = sorted(
        (min(region.box[1] for region in column), max(region.box[3] for region in column), index)
        for index, column in enumerate(columns)
    )
    bands = []
    bottom = -math.inf
    for top, end, index in spans:
        if top >= bottom:
            bands.append([])
        bands[-1].append(index)
        bottom = max(bottom, end)
    return [columns[index] for band in bands for index in sorted(band)]


def _column_body_bounds(ordered, gaps):
    """Find isolated edge lines that might span columns."""
    lefts = sorted(region.box[0] for region in ordered)
    rights = sorted(region.box[2] for region in ordered)

    def spans_columns(region):
        # Among regions touching this line horizontally, look for two separated
        # by a gutter. The earliest end must precede the latest start.
        left, _, right, _ = region.box
        earliest_end = rights[bisect_left(rights, left)]
        latest_start = lefts[bisect_right(lefts, right) - 1]
        return earliest_end < latest_start

    start, end = 0, len(ordered)
    for _, split in gaps:
        if split != start + 1 or not spans_columns(ordered[start]):
            break
        start = split
    for _, split in reversed(gaps):
        if split != end - 1 or not spans_columns(ordered[split]):
            break
        end = split
    return start, end


def _spanning_body(ordered, gaps):
    start, end = _column_body_bounds(ordered, gaps)
    while start or end < len(ordered):
        columns = _reading_columns(ordered[start:end])
        if len(columns) < 2:
            break
        bounds = sorted(_enclose(column) for column in columns)
        gutter_left, gutter_right = max(
            ((left[2], right[0]) for left, right in pairwise(bounds)), key=lambda edges: edges[1] - edges[0]
        )

        # Confirm the edge against the widest body gutter. Smaller cuts, such
        # as indentation within a column, can be considered after this split.
        def crosses_gutter(region, left=gutter_left, right=gutter_right):
            return region.box[0] <= left and region.box[2] >= right

        first_body = next((i for i in range(start) if not crosses_gutter(ordered[i])), start)
        last_body = next((i + 1 for i in range(len(ordered) - 1, end - 1, -1) if not crosses_gutter(ordered[i])), end)
        if (first_body, last_body) == (start, end):
            return ordered[:start], columns, ordered[end:]
        # Restore the non-spanning lines before checking the surviving edges.
        start, end = first_body, last_body
    return None


def _reading_order(regions, *, geometry=None):
    """Whitespace cuts handle columns without depending on Python's call stack."""
    pending, result = [(regions, False)], []
    while pending:
        regions, within_column = pending.pop()
        if len(regions) < 2:
            result.extend(regions)
            continue
        columns = _reading_columns(regions)
        if len(columns) > 1:
            pending.extend((column, True) for column in reversed(columns))
            continue
        ordered = sorted(regions, key=lambda r: r.box[1])
        edge, gaps = ordered[0].box[3], []
        for index, region in enumerate(ordered[1:], 1):
            if region.box[1] > edge:
                gaps.append((region.box[1] - edge, index))
            edge = max(edge, region.box[3])
        if not gaps:
            # Font ascenders and descenders can overlap across readable lines.
            # Retry this group once with the painted bands, keeping the original
            # polygons for locators and OCR. Actual overprints still have no cut.
            if geometry is not None and any(r.ink_band is not None for r in regions):
                pending.append(([r.fit_to_ink(geometry) for r in regions], within_column))
                continue
            raise ValueError("Overlapping reading regions")  # noqa: TRY003
        # Read vertically separated lines in a detected column top to bottom.
        # A common horizontal coordinate also rules out a gutter.
        if len(gaps) == len(ordered) - 1 and (
            within_column or max(r.box[0] for r in ordered) <= min(r.box[2] for r in ordered)
        ):
            result.extend(ordered)
            continue
        # Look for a continuous body gutter before splitting at a paragraph gap.
        layout = _spanning_body(ordered, gaps)
        if layout is not None:
            headings, body_columns, footers = layout
            result.extend(replace(region, spans_columns=True) for region in headings)
            pending.extend(([replace(region, spans_columns=True)], False) for region in reversed(footers))
            pending.extend((column, True) for column in reversed(body_columns))
            continue
        _, split = max(gaps)
        pending.extend(((ordered[split:], within_column), (ordered[:split], within_column)))
    return result


def _unicode_characters(textpage, *, allow_unreliable=False):
    import pypdfium2.raw as raw

    index = 0
    while index < textpage.count_chars():
        first = index
        codepoint = raw.FPDFText_GetUnicode(textpage, index)
        # PDFium can return a printable font code even when Unicode lookup failed.
        mapping_error = raw.FPDFText_HasUnicodeMapError(textpage, index) != 0
        index += 1
        if 0xD800 <= codepoint <= 0xDBFF and index < textpage.count_chars():
            low = raw.FPDFText_GetUnicode(textpage, index)
            if 0xDC00 <= low <= 0xDFFF:
                mapping_error = mapping_error or raw.FPDFText_HasUnicodeMapError(textpage, index) != 0
                codepoint = 0x10000 + ((codepoint - 0xD800) << 10) + low - 0xDC00
                index += 1
        if mapping_error or codepoint in (0, 0xFFFD) or codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
            if allow_unreliable:
                yield first, None
                continue
            raise NativeOcrRequired("Unusable character mapping")  # noqa: TRY003
        # PDFium substitutes U+0002 for a visible hyphen at the end of a line.
        if codepoint == 0x02 and raw.FPDFText_IsHyphen(textpage, first) == 1:
            codepoint = ord("-")
        value = chr(codepoint)
        # Some ToUnicode maps use radical symbols for ordinary Han characters.
        # Only fold one-to-one equivalents, preserving other compatibility forms.
        if 0x2E80 <= codepoint <= 0x2FDF:
            equivalent = unicodedata.normalize("NFKC", value)
            if len(equivalent) == 1 and unicodedata.name(equivalent, "").startswith("CJK UNIFIED IDEOGRAPH-"):
                value = equivalent
        yield first, value


def _native_glyphs(textpage, *, allow_unreliable):
    """Keep PDFium's expanded Latin ligatures together for layout and visibility checks."""
    import ctypes

    import pypdfium2.raw as raw

    def same_glyph(first, index):
        if textpage.get_charbox(first) != textpage.get_charbox(index):
            return False
        if textpage.get_charbox(first, loose=True) != textpage.get_charbox(index, loose=True):
            return False
        a = raw.FPDFText_GetTextObject(textpage, first)
        b = raw.FPDFText_GetTextObject(textpage, index)
        return bool(a) and ctypes.cast(a, ctypes.c_void_p).value == ctypes.cast(b, ctypes.c_void_p).value

    ligatures = {"ff", "fi", "fl", "ffi", "ffl", "ſt", "st"}  # noqa: RUF001 - U+FB05 expands with a long s
    glyphs = []
    for index, value in _unicode_characters(textpage, allow_unreliable=allow_unreliable):
        if glyphs and value in ("f", "i", "l", "t"):
            first, prefix = glyphs[-1]
            if prefix and prefix + value in ligatures and same_glyph(first, index):
                glyphs[-1] = (first, prefix + value)
                continue
        glyphs.append((index, value))
    return glyphs


def _clip_character_box(box, bounds, *, padding=0.0):
    if not all(math.isfinite(v) for v in box):
        raise ValueError("Invalid text geometry")  # noqa: TRY003
    left, bottom = max(box[0] - padding, bounds[0]), max(box[1] - padding, bounds[1])
    right, top = min(box[2] + padding, bounds[2]), min(box[3] + padding, bounds[3])
    return (left, bottom, right, top) if left < right and bottom < top else None


def _text_stroke_padding(obj):
    import ctypes

    import pypdfium2.raw as raw

    stroke_width = ctypes.c_float()
    if not raw.FPDFPageObj_GetStrokeWidth(obj, ctypes.byref(stroke_width)):
        return None
    matrix = obj.get_matrix()
    # Include stroke and join paint beyond the glyph's fill bounds.
    padding = stroke_width.value * max(1.0, math.hypot(matrix.a, matrix.c), math.hypot(matrix.b, matrix.d))
    return padding if math.isfinite(padding) and padding >= 0 else None


def _character_boxes(textpage, index, obj, value, bounds):
    """Keep layout advances separate from the paint to verify at a crop edge."""
    import pypdfium2.raw as raw

    loose = textpage.get_charbox(index, loose=True)
    clipped = _clip_character_box(loose, bounds)
    if clipped == loose or value.isspace():
        return (clipped, clipped, False) if clipped is not None else None
    if raw.FPDFTextObj_GetTextRenderMode(obj) == raw.FPDF_TEXTRENDERMODE_FILL:
        # The advance can contain a neighbor's ink. Check the glyph itself.
        if clipped is None:
            return None
        glyph = textpage.get_charbox(index)
        ink = _clip_character_box(glyph, bounds)
        return (clipped, ink, ink != glyph) if ink is not None else None

    # PDFium can paint a stroke inside the page even when the entire advance
    # is outside. Only use the stroke for layout if no advance remains.
    padding = _text_stroke_padding(obj)
    if padding is None:
        raise NativeOcrRequired("Unknown text stroke extent")  # noqa: TRY003
    ink = _clip_character_box(loose, bounds, padding=padding)
    return (clipped or ink, ink, True) if ink is not None else None


def _glyph_ink_is_ambiguous(textpage, geometry, text_pixels, indices, boxes_to_verify):
    import numpy as np
    import pypdfium2.raw as raw

    if len(indices) < 2:
        return False
    obj = textpage.get_textobj(indices[0])
    if obj is None:
        return True
    stroked = raw.FPDFTextObj_GetTextRenderMode(obj) != raw.FPDF_TEXTRENDERMODE_FILL
    padding = _text_stroke_padding(obj) if stroked else 0.0
    if padding is None:
        return True

    # Cropping or compositing can hide individual glyphs. Require paint
    # outside the projected bounds of neighbors on the displayed baseline.
    height, width = text_pixels.shape
    axis = int(geometry.rotation in (90, 270))
    length = height if axis else width
    starts_and_ends = np.zeros(length + 1, dtype=np.int32)
    projected_bounds = {}
    for index in indices:
        box = _clip_character_box(textpage.get_charbox(index, loose=stroked), geometry.bounds, padding=padding)
        if box is not None:
            raster = geometry.raster_bounds((box[:2], box[2:]), width, height)
            start, end = max(0, raster[axis] - 1), min(length, raster[axis + 2] + 1)
            starts_and_ends[start] += 1
            starts_and_ends[end] -= 1
            if index in boxes_to_verify:
                projected_bounds[index] = (start, end)
    exclusive = starts_and_ends[:-1].cumsum() == 1
    for index, (x1, y1, x2, y2) in boxes_to_verify.items():
        start, end = projected_bounds.get(index, (0, 0))
        if axis:
            y1, y2 = max(y1, start), min(y2, end)
        else:
            x1, x2 = max(x1, start), min(x2, end)
        owned = exclusive[y1:y2, None] if axis else exclusive[x1:x2]
        if not (text_pixels[y1:y2, x1:x2] & owned).any():
            return True
    return False


def _check_native_line(textpage, bounds, chars, line):
    # Adjacent advances may overlap with kerning. Once one reaches the
    # other's center, check the actual glyphs before joining their text.
    painted = (i for i in line if not chars[i].text.isspace())
    for previous, current in pairwise(painted):
        start, _, end, _ = chars[previous].box
        left, _, right, _ = chars[current].box
        if end - left < min(end - start, right - left) / 2:
            continue
        a = _clip_character_box(textpage.get_charbox(previous), bounds)
        b = _clip_character_box(textpage.get_charbox(current), bounds)
        if a and b and a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
            raise ValueError("Overlapping text characters")  # noqa: TRY003


def _positioned_word_breaks(line, chars, word_breaks):
    """PDFium can generate spaces for every TJ offset in a tracked word."""
    breaks = set()
    joined = set()
    offsets = defaultdict(list)
    for left, right in pairwise(line):
        generated = (left, right) in word_breaks
        if generated:
            breaks.add(right)
        a, b = chars[left], chars[right]
        if a.text_object_id != b.text_object_id or a.text.isspace() or b.text.isspace():
            continue
        if generated:
            offsets[a.text_object_id].append((b.box[0] - a.box[2], left, right))
        else:
            joined.update((left, right))
    # Only individually positioned glyphs provide evidence of tracking.
    # This keeps both spaces around a one-letter word such as "a" in "Keep a copy".
    for pairs in offsets.values():
        isolated = [(gap, right) for gap, left, right in pairs if left not in joined and right not in joined]
        if len(isolated) < 2:
            continue
        tracking = min(gap for gap, _ in isolated)
        tracked = [index for gap, index in isolated if math.isclose(gap, tracking, rel_tol=0.01, abs_tol=1e-4)]
        if len(tracked) > 1:
            breaks.difference_update(tracked)
    return breaks


def _group_native_lines(textpage, bounds, chars, word_breaks):
    # Keep PDFium indices until each candidate baseline has been checked.
    lines = []
    for index in sorted(chars, key=lambda i: (chars[i].box[1] + chars[i].box[3], chars[i].box[0])):
        _, top, _, bottom = chars[index].box
        center, height = (top + bottom) / 2, bottom - top
        for baseline, size, line in reversed(lines):
            if abs(center - baseline) <= min(height, size) * 0.4:
                line.append(index)
                break
        else:
            lines.append((center, height, [index]))
    result = []
    for _, _, line in lines:
        line.sort(key=lambda i: chars[i].box[0])
        _check_native_line(textpage, bounds, chars, line)
        if word_breaks:
            for current in _positioned_word_breaks(line, chars, word_breaks):
                chars[current] = replace(chars[current], space_before=True)
        result.append([chars[i] for i in line])
    return result


def _native_lines(page, geometry, objects, *, allow_unreliable=False, text_pixels=None):  # noqa: C901
    import ctypes

    import pypdfium2.raw as raw

    pixel_bounds = {}
    if text_pixels is not None:
        height, width = text_pixels.shape
        for obj in objects:
            if obj.type == raw.FPDF_PAGEOBJ_TEXT:
                left, bottom, right, top = obj.get_bounds()
                polygon = ((left, bottom), (right, bottom), (right, top), (left, top))
                pixel_bounds[ctypes.cast(obj.raw, ctypes.c_void_p).value] = geometry.raster_bounds(
                    polygon, width, height
                )
    unverified = set()
    composited = set()
    ink_bands = {}
    for ordinal, obj in enumerate(objects):
        if obj.type != raw.FPDF_PAGEOBJ_TEXT:
            continue
        object_id = ctypes.cast(obj.raw, ctypes.c_void_p).value
        # Blend modes and soft masks can hide text even with fully opaque paint.
        if raw.FPDFPageObj_HasTransparency(obj):
            if text_pixels is None:
                raise NativeOcrRequired("Composited text requires visual verification")  # noqa: TRY003
            composited.add(object_id)
        left, bottom, right, top = obj.get_bounds()
        # Unlike the font's loose character boxes, PDFium's text object
        # bounds include the actual glyph extents and the stroke width.
        if math.isfinite(bottom) and math.isfinite(top):
            low, high = max(bottom, geometry.bounds[1]), min(top, geometry.bounds[3])
            if low < high:
                ink_bands[object_id] = (low, high)
        # Form visibility may be inherited from its parent. Overlapping text
        # cannot borrow another object's pixels as evidence of its own paint.
        if obj.container is not None or any(
            other_ordinal != ordinal
            and (
                (allow_unreliable and other.type == raw.FPDF_PAGEOBJ_TEXT)
                or (other_ordinal > ordinal and _requires_visual(other, [obj.get_bounds()]))
            )
            and left < other.get_bounds()[2]
            and right > other.get_bounds()[0]
            and bottom < other.get_bounds()[3]
            and top > other.get_bounds()[1]
            for other_ordinal, other in enumerate(objects)
        ):
            unverified.add(object_id)
    chars = []
    glyph_indices = defaultdict(list)
    boxes_to_verify = defaultdict(dict)
    with closing(page.get_textpage()) as textpage:
        characters = _native_glyphs(textpage, allow_unreliable=allow_unreliable)
        # One damaged mapping invalidates its whole text object. Keeping the
        # other characters would let a partial native line suppress complete OCR.
        damaged = set()
        for index, value in characters:
            if value is None:
                obj = textpage.get_textobj(index)
                if obj is None:
                    raise NativeOcrRequired("Unknown damaged text object")  # noqa: TRY003
                damaged.add(ctypes.cast(obj.raw, ctypes.c_void_p).value)
        unreliable = unverified | damaged
        word_breaks = set()
        for position, (index, value) in enumerate(characters):
            # PDFium character indices are never Python Unicode string offsets.
            if value is None or value in ("\t", "\n", "\r"):
                continue
            if value == " " and raw.FPDFText_IsGenerated(textpage, index) == 1:
                if 0 < position < len(characters) - 1:
                    word_breaks.add((characters[position - 1][0], characters[position + 1][0]))
                continue
            obj = textpage.get_textobj(index)
            if obj is None and value.isspace():
                continue
            try:
                if (
                    obj is None
                    or raw.FPDFTextObj_GetTextRenderMode(obj) not in (0, 1, 2)
                    or ctypes.cast(obj.raw, ctypes.c_void_p).value in unreliable
                ):
                    raise NativeOcrRequired("Unreliable text rendering mode")  # noqa: TRY003, TRY301
                _check_native_visibility(obj)
            except NativeOcrRequired:
                if allow_unreliable:
                    continue
                raise
            object_id = ctypes.cast(obj.raw, ctypes.c_void_p).value
            if text_pixels is not None and not value.isspace():
                glyph_indices[object_id].append(index)
            boxes = _character_boxes(textpage, index, obj, value, geometry.bounds)
            if boxes is None:
                continue
            (left, bottom, right, top), ink_box, partial_glyph = boxes
            if partial_glyph and text_pixels is None:
                raise NativeOcrRequired("Cropped glyph requires visual verification")  # noqa: TRY003
            polygon = ((left, bottom), (right, bottom), (right, top), (left, top))
            band = ink_bands.get(object_id, (bottom, top))
            if text_pixels is not None and not value.isspace():
                height, width = text_pixels.shape
                # A loose font box can reach a neighbor even when the two
                # lines share no paint. Keep expanded stroke checks at crops.
                if not partial_glyph:
                    low, high = max(ink_box[1], band[0]), min(ink_box[3], band[1])
                    if low < high:
                        ink_box = (ink_box[0], low, ink_box[2], high)
                x1, y1, x2, y2 = geometry.raster_bounds((ink_box[:2], ink_box[2:]), width, height)
                painted = text_pixels[y1:y2, x1:x2].any()
                if partial_glyph and not painted:
                    # An empty corner of a cropped glyph does not invalidate its neighbors.
                    continue
                shared_pixels = any(
                    other_id != object_id and x1 < right + 1 and x2 > left - 1 and y1 < bottom + 1 and y2 > top - 1
                    for other_id, (left, top, right, bottom) in pixel_bounds.items()
                )
                if shared_pixels or not painted:
                    unreliable.add(object_id)
                    continue
                if partial_glyph or object_id in composited:
                    boxes_to_verify[object_id][index] = (x1, y1, x2, y2)
            region = TextRegion(value, (left, -top, right, -bottom), polygon, ink_band=band, text_object_id=object_id)
            chars.append((index, region))
        if text_pixels is not None:
            for object_id in boxes_to_verify.keys() - unreliable:
                if _glyph_ink_is_ambiguous(
                    textpage, geometry, text_pixels, glyph_indices[object_id], boxes_to_verify[object_id]
                ):
                    # Keeping a partial native line could suppress complete OCR.
                    unreliable.add(object_id)
        visible = {}
        for index, region in chars:
            if region.text_object_id in unreliable:
                continue
            if (
                unicodedata.bidirectional(region.text[0]) in {"R", "AL", "AN"}
                or unicodedata.category(region.text[0]) == "Cc"
                or abs(raw.FPDFText_GetCharAngle(textpage, index)) > 0.01
            ):
                raise ValueError("Unsupported text direction")  # noqa: TRY003
            visible[index] = region
        return _group_native_lines(textpage, geometry.bounds, visible, word_breaks)


def _is_step_marker(value):
    return value.endswith((".", ")")) and value[:-1].isdecimal()


def _word_spacing(line):
    """Estimate extra word spacing from other spaces in the same native text object."""
    gaps = defaultdict(list)
    for left, right in pairwise(line):
        if left.text.isspace() and left.text_object_id == right.text_object_id:
            gaps[left.text_object_id].append(right.box[0] - left.box[2])
    return {obj: max(0, min(values)) for obj, values in gaps.items() if len(values) > 1}


def _gap_support(groups, *, exclude=()):
    """Count other baselines that share a gutter within each group of gaps."""
    # Gaps on one line are disjoint, so an overlap implies support on another line.
    support = {}
    for group in groups:
        gaps = [gap for gap in group if gap[2] not in exclude]
        if len(gaps) < 2:
            continue
        starts = sorted(start for start, _, _ in gaps)
        ends = sorted(end for _, end, _ in gaps)
        for start, end, box in gaps:
            others = bisect_left(starts, end) - bisect_right(ends, start) - 1
            if others:
                support[box] = others
    return support


def _column_starts(lines, *, aspect_ratio=1.0):
    """Find narrow gutters shared across baselines, excluding word, label and list spacing."""
    gaps = []
    label_gaps = defaultdict(list)
    gaps_by_left_width = defaultdict(list)
    gaps_by_padding = defaultdict(list)
    for line in lines:
        spacing = _word_spacing(line)
        run_start = 0
        for index, (previous, region) in enumerate(pairwise(line), 1):
            word_space = (region.box[3] - region.box[1]) / (3 * aspect_ratio)
            start = previous.box[2] + word_space
            same_object = previous.text_object_id is not None and previous.text_object_id == region.text_object_id
            inline_space = same_object and previous.text.isspace()
            if inline_space:
                start += spacing.get(previous.text_object_id, 0)
            if start >= region.box[0]:
                continue
            run = line[run_start:index]
            prefix = "".join(part.text for part in run).strip()
            run_start = index
            if _is_step_marker(prefix) or (same_object and prefix.endswith((":", "："))):  # noqa: RUF001
                continue
            if inline_space:
                # PDFium collapses consecutive spaces. Padding moves with the
                # label, so look for a stable right-column origin or a common
                # left-column width when the rows are slightly indented.
                gap = (start, region.box[0], region.box)
                label_gaps[prefix].append(gap)
                width = round(previous.box[2] - run[0].box[0], 3)
                gaps_by_left_width[width].append(gap)
                start = max(start, region.box[0] - word_space * 0.1)
                padding_width = round(region.box[0] - previous.box[2], 3)
                gaps_by_padding[padding_width].append((start, region.box[0], region.box))
            gaps.append((start, region.box[0], region.box))
    # Multi-word labels and values can supply several ordinary word breaks.
    # Exclude aligned padding after a repeated label before testing other gutters.
    padding = _gap_support(label_gaps.values())

    # Nearly equal label widths can also place values close together. A stable
    # right column compensates for differing widths by varying the gap.
    aligned = _gap_support([gaps], exclude=padding)
    fixed_padding = _gap_support(gaps_by_padding.values(), exclude=padding)
    columns = {box for box, count in aligned.items() if count > fixed_padding.get(box, 0)}
    columns.update(_gap_support(gaps_by_left_width.values(), exclude=padding))
    return columns


def _split_line(line, column_starts):
    start = 0
    for index, (previous, region) in enumerate(pairwise(line), 1):
        gap = region.box[0] - previous.box[2]
        if (
            region.box in column_starts
            or (previous.glyph_centers and region.glyph_centers)
            or gap > (region.box[3] - region.box[1]) * 2
        ):
            yield line[start:index]
            start = index
    yield line[start:]


def native_regions(page, geometry, objects, *, allow_unreliable=False, text_pixels=None):
    lines = _native_lines(page, geometry, objects, allow_unreliable=allow_unreliable, text_pixels=text_pixels)
    # PDFium supplies glyph positions on the unrotated page. Keep that frame
    # for sorting lines and grouping paragraphs, including the ink-band retry.
    layout = geometry.unrotated
    column_starts = _column_starts(lines)
    regions = []
    for line in lines:
        for group in _split_line(line, column_starts):
            value = group[0].text
            for previous, char in pairwise(group):
                height = char.box[3] - char.box[1]
                gap = char.box[0] - previous.box[2]
                if gap < -height * 0.6:
                    raise ValueError("Overlapping text characters")  # noqa: TRY003
                word_gap = char.space_before or gap > height / 2 or (gap > height / 3 and _is_step_marker(value))
                if word_gap and not (previous.text.isspace() or char.text.isspace()):
                    value += " "
                value += char.text
            if value.strip():
                polygon = _polygon(group)
                box = layout.canonical_box(polygon)
                glyph_centers = (
                    tuple((char.text, (char.box[0] + char.box[2]) / 2) for char in group) if allow_unreliable else ()
                )
                bands = [char.ink_band for char in group if not char.text.isspace()]
                ink_band = (min(b[0] for b in bands), max(b[1] for b in bands))
                regions.append(TextRegion(value.strip(), box, polygon, glyph_centers=glyph_centers, ink_band=ink_band))
    return _reading_order(regions, geometry=layout)


def paragraph_blocks(regions, geometry, page):
    groups = []
    for region in regions:
        previous = groups[-1][-1] if groups else None
        if (
            previous is not None
            and not previous.spans_columns
            and not region.spans_columns
            and region.box[1] >= previous.box[3]
            and region.box[1] - previous.box[3] < (previous.box[3] - previous.box[1]) * 1.5
            and abs(region.box[0] - previous.box[0]) < (previous.box[3] - previous.box[1])
        ):
            groups[-1].append(region)
        else:
            groups.append([region])
    return tuple(
        ParsedBlock(text="\n".join(region.text for region in group), locator=geometry.locator(page, _polygon(group)))
        for group in groups
    )


def merge_mixed_lines(regions, *, aspect_ratio=1.0):
    lines = []
    for region in sorted(regions, key=lambda r: (r.box[1] + r.box[3], r.box[0])):
        match = next(
            (
                line
                for line in lines
                if abs((line[0].box[1] + line[0].box[3] - region.box[1] - region.box[3]) / 2)
                < min(line[0].box[3] - line[0].box[1], region.box[3] - region.box[1]) * 0.6
            ),
            None,
        )
        if match is None:
            lines.append([region])
        else:
            match.append(region)
    for line in lines:
        line.sort(key=lambda region: region.box[0])
    column_starts = _column_starts(lines, aspect_ratio=aspect_ratio)
    merged = []
    for line in lines:
        for group in _split_line(line, column_starts):
            merged.append(TextRegion(" ".join(r.text for r in group), _enclose(group), _polygon(group)))
    return _reading_order(merged)


class PdfOcrBatch:
    """Own one lazily initialized OCR engine for serial PDF sessions."""

    def __init__(self):
        self._engine: tuple[ParserProfile, PdfOcr] | None = None

    def bind(self, adapter: ParserAdapter) -> ParserAdapter:
        if adapter.session_factory is not PdfSession:
            return adapter
        return replace(adapter, session_factory=partial(PdfSession, ocr_batch=self))

    def recognize(self, profile: ParserProfile, image) -> tuple[OcrRegion, ...]:
        from pc_knowledge_base.pdf_ocr import OcrError, PdfOcr

        if self._engine is None or self._engine[0] != profile:
            self._engine = None
            self._engine = (profile, PdfOcr())
        try:
            return self._engine[1](image)
        except OcrError as error:
            if error.code == "pdf_ocr_failed":
                self._engine = None
            raise


class PdfSession:
    def __init__(self, data, limits, profile, restored_pages=(), *, ocr_batch: PdfOcrBatch | None = None):
        self.data, self.limits, self.profile = data, limits, profile
        self.digest = hashlib.sha256(data).hexdigest()
        self.document = self.assembly = None
        self.metadata: PdfMetadata | None = None
        self.page_count = None
        self.restored_pages = restored_pages
        self._ocr_batch = ocr_batch
        self.ready = False
        self.closed = False
        self.preflight_error = None

    def fail(self, code, stage="preflight", *, page=None, violation=None):
        if self.assembly is not None:
            return self.assembly.failure(code, stage, page=page, violation=violation)
        return ContentError(
            code,
            report=ParseFailure(
                source_digest=self.digest,
                profile=self.profile,
                code=code,
                stage=stage,
                failed_page=page,
                page_count=self.page_count,
                limit_violation=violation,
                coverage=page_coverage((), self.page_count),
            ),
        )

    def preflight(self) -> PreflightCounts:  # noqa: C901
        if self.closed:
            raise self.fail("pdf_invalid")
        if self.preflight_error is not None:
            raise self.preflight_error
        if self.ready:
            return PreflightCounts(pages=self.page_count)
        if len(self.data) > self.limits.input_bytes:
            raise self.fail(
                "pdf_input_limit",
                violation={"resource": "input_bytes", "limit": self.limits.input_bytes, "observed": len(self.data)},
            )
        try:
            import pypdfium2 as pdfium

            try:
                self.document = pdfium.PdfDocument(self.data)
            except pdfium.PdfiumError as error:
                if error.err_code in (pdfium.raw.FPDF_ERR_PASSWORD, pdfium.raw.FPDF_ERR_SECURITY):
                    raise self.fail("pdf_encrypted") from None
                raise
            if pdfium.raw.FPDF_GetSecurityHandlerRevision(self.document) != -1:
                raise self.fail("pdf_encrypted")  # noqa: TRY301
            if not pdfium.raw.FPDF_DocumentHasValidCrossReferenceTable(self.document):
                raise self.fail("pdf_invalid")  # noqa: TRY301
            if self.document.get_formtype() not in (pdfium.raw.FORMTYPE_NONE, pdfium.raw.FORMTYPE_ACRO_FORM):
                raise self.fail("pdf_unsupported_form")  # noqa: TRY301
            self.metadata = read_pdf_metadata(self.document)
            self.page_count = len(self.metadata.page_units)
            if self.page_count > min(self.limits.pages or 1000, 1000):
                raise self.fail(  # noqa: TRY301
                    "pdf_page_limit",
                    violation={
                        "resource": "pages",
                        "limit": min(self.limits.pages or 1000, 1000),
                        "observed": self.page_count,
                    },
                )
            if self.page_count < 1 or self.page_count != len(self.document):
                raise self.fail("pdf_invalid")  # noqa: TRY301
            if self.metadata.unsupported_form:
                raise self.fail("pdf_unsupported_form")  # noqa: TRY301
            if self.limits.output_bytes is None:
                raise self.fail("pdf_profile_mismatch")  # noqa: TRY301
            self.assembly = PageResultAssembler(self.digest, self.profile, self.page_count, self.limits.output_bytes)
            restored = []
            seen = set()
            for checkpoint in self.restored_pages:
                try:
                    checkpoint = PageCheckpoint.model_validate(checkpoint.model_dump(mode="json"))
                except Exception:
                    raise self.fail("pdf_profile_mismatch") from None
                result = checkpoint.page_result
                if (
                    result.source_digest != self.digest
                    or result.profile != self.profile
                    or result.page >= self.page_count
                    or result.page in seen
                ):
                    raise self.fail("pdf_profile_mismatch", page=result.page)  # noqa: TRY301
                if result.report.method in ("ocr", "mixed") and result.report.raster_size is None:
                    raise self.fail("pdf_profile_mismatch", page=result.page)  # noqa: TRY301
                with closing(self.document[result.page]) as page:
                    geometry = self.geometry(page, result.page)
                    if result.report.method in ("ocr", "mixed"):
                        if result.report.raster_size != self.raster_size(page, geometry):
                            raise self.fail("pdf_profile_mismatch", page=result.page)  # noqa: TRY301
                    elif result.report.raster_size is not None:
                        raise self.fail("pdf_profile_mismatch", page=result.page)  # noqa: TRY301
                    locations: list[tuple[Locator | None, bool]] = [(block.locator, True) for block in result.blocks]
                    locations.extend((warning.locator, False) for warning in result.report.warnings)
                    for locator, required in locations:
                        actual = locator.region if isinstance(locator, PageLocator) else None
                        if (required and actual is None) or (
                            actual is not None
                            and (
                                actual.reference_box != "crop_box"
                                or actual.bounds != tuple(v * geometry.unit for v in geometry.bounds)
                                or actual.native_to_canonical != geometry.transform
                            )
                        ):
                            raise self.fail("pdf_profile_mismatch", page=result.page)  # noqa: TRY301
                seen.add(result.page)
                restored.append(result)
            for result in sorted(restored, key=lambda page: page.page):
                self.assembly.add(result)
            self.restored_pages = ()
            self.ready = True
            return PreflightCounts(pages=self.page_count)
        except ContentError as error:
            self.preflight_error = error
            raise
        except ImportError:
            raise self.fail("pdf_runtime_unavailable") from None
        except Exception:
            raise self.fail("pdf_invalid") from None

    def geometry(self, page, index):
        if self.metadata is None:
            raise self.fail("pdf_invalid", "native", page=index)
        unit = self.metadata.page_units[index]
        rotation = page.get_rotation()
        if unit is None or rotation not in (0, 90, 180, 270):
            raise self.fail("pdf_invalid", "native", page=index)
        bounds = page.get_bbox()
        if not all(math.isfinite(v) for v in bounds) or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
            raise self.fail("pdf_invalid", "native", page=index)
        return PageGeometry(bounds, rotation, unit)

    def parse_page(self, index: int) -> PageParseResult:
        self.preflight()
        if self.document is None or self.metadata is None or self.assembly is None:
            raise self.fail("pdf_invalid", "native", page=index)
        if index in self.assembly._results:
            return self.assembly._results[index]
        import pypdfium2.raw as raw

        try:
            with ExitStack() as resources:
                page = resources.enter_context(closing(self.document[index]))
                geometry = self.geometry(page, index)
                with closing(page.get_textpage()) as textpage:
                    native_count = textpage.count_chars()
                annotations = self.annotations(page, geometry, index)
                if annotations:
                    # Flatten updates the document, while the loaded page retains its
                    # old object cache. Reopen this render view; never rewrite source bytes.
                    page.close()
                    page = resources.enter_context(closing(self.document[index]))
                    if self.geometry(page, index) != geometry:
                        raise self.fail("pdf_render_failed", "render", page=index)  # noqa: TRY301
                # Invisible and clip-only text has bounds but paints no glyphs.
                # Keep the original page intact so PDFium still applies clipping.
                nonpainting = (raw.FPDF_TEXTRENDERMODE_INVISIBLE, raw.FPDF_TEXTRENDERMODE_CLIP)
                objects = [
                    obj
                    for obj in page.get_objects()
                    if obj.type != raw.FPDF_PAGEOBJ_TEXT or raw.FPDFTextObj_GetTextRenderMode(obj) not in nonpainting
                ]
                text_bounds = [obj.get_bounds() for obj in objects if obj.type == raw.FPDF_PAGEOBJ_TEXT]
                visual = (
                    any(_requires_visual(obj, text_bounds) for obj in objects)
                    or annotations
                    or (self.metadata.optional_content and bool(objects))
                )
                regions = None
                if not visual:
                    with suppress(NativeOcrRequired):
                        regions = native_regions(page, geometry, objects)
                if regions is None:
                    image, size = self.render(page, geometry, index)
                    # A crop can touch conservative stroke bounds without any
                    # paint. Only a text-only page can be confirmed blank here.
                    if visual or image.min() < 255:
                        result = self.ocr_page(
                            page, geometry, index, image, size, objects, include_native=bool(native_count)
                        )
                        self.assembly.add(result)
                        return result
                    regions = []
                blocks = paragraph_blocks(regions, geometry, index)
                from pc_knowledge_base.pdf_coverage import structural_warnings, unique_warnings

                warnings = unique_warnings(structural_warnings(objects, geometry, index, regions))
                result = PageParseResult(
                    source_digest=self.digest,
                    profile=self.profile,
                    page=index,
                    blocks=blocks,
                    report=PageProcessingReport(
                        page=index,
                        method="native" if blocks or warnings else "blank",
                        coverage_state="gap" if warnings else "covered",
                        warnings=warnings,
                        asset=PageAsset(source_digest=self.digest, page=index),
                    ),
                )
                self.assembly.add(result)
                return result
        except ContentError:
            raise
        except Exception:
            raise self.fail("pdf_layout_ambiguous", "layout", page=index) from None

    def _visible_annotations(self, page, index):
        import pypdfium2.raw as raw

        count = raw.FPDFPage_GetAnnotCount(page)
        if count < 0:
            raise self.fail("pdf_render_failed", "render", page=index)
        for ordinal in range(count):
            annotation = raw.FPDFPage_GetAnnot(page, ordinal)
            if not annotation:
                raise self.fail("pdf_render_failed", "render", page=index)
            try:
                flags = raw.FPDFAnnot_GetFlags(annotation)
                if flags & (raw.FPDF_ANNOT_FLAG_INVISIBLE | raw.FPDF_ANNOT_FLAG_HIDDEN):
                    continue
                if flags & raw.FPDF_ANNOT_FLAG_NOVIEW:
                    # PDFium's page-wide flatten honors Hidden but ignores NoView.
                    if not raw.FPDFAnnot_SetFlags(annotation, flags | raw.FPDF_ANNOT_FLAG_HIDDEN):
                        raise self.fail("pdf_render_failed", "render", page=index)
                    continue
                yield annotation
            finally:
                raw.FPDFPage_CloseAnnot(annotation)

    def annotations(self, page, geometry, index):
        """Let PDFium generate missing static appearances before flatten drops the annotations."""
        import pypdfium2.raw as raw

        normal = raw.FPDF_ANNOT_APPEARANCEMODE_NORMAL
        rendered = False
        visible = False
        with closing(self._visible_annotations(page, index)) as annotations:
            for annotation in annotations:
                if raw.FPDFAnnot_GetAP(annotation, normal, None, 0) <= 2:
                    subtype = raw.FPDFAnnot_GetSubtype(annotation)
                    if subtype == raw.FPDF_ANNOT_WIDGET:
                        raise self.fail("pdf_unsupported_form", "render", page=index)
                    if subtype in (raw.FPDF_ANNOT_LINK, raw.FPDF_ANNOT_POPUP):
                        continue
                    if not rendered:
                        self.render(page, geometry, index)
                        rendered = True
                    if raw.FPDFAnnot_GetAP(annotation, normal, None, 0) <= 2:
                        raise self.fail("pdf_render_failed", "render", page=index)
                visible = True
        if visible:
            # Flatten reads only page-local boxes. Pin the effective visible
            # bounds on the render copy so inherited boxes survive a reload.
            page.set_mediabox(*geometry.bounds)
            page.set_cropbox(*geometry.bounds)
            status = raw.FPDFPage_Flatten(page, raw.FLAT_NORMALDISPLAY)
            if status != raw.FLATTEN_SUCCESS:
                raise self.fail("pdf_unsupported_form", "render", page=index)
        return visible

    def raster_size(self, page, geometry):
        width, height = page.get_size()
        scale = min(200 * geometry.unit / 72, 2000 / max(width, height))
        while math.ceil(width * scale) > 2000 or math.ceil(height * scale) > 2000:
            scale = math.nextafter(scale, 0)
        return RasterSize(width=max(1, math.ceil(width * scale)), height=max(1, math.ceil(height * scale)))

    def render(self, page, geometry, index):
        import ctypes

        import pypdfium2 as pdfium

        raw = pdfium.raw
        try:
            size = self.raster_size(page, geometry)
            width, height = size.width, size.height
            pause = raw.IFSDK_PAUSE(version=1)
            pause.NeedToPauseNow = type(pause.NeedToPauseNow)(lambda _: 1)
            # PDFium needs an alpha channel to blend modes such as Screen against white.
            pixel_format = raw.FPDFBitmap_BGRA if raw.FPDFPage_HasTransparency(page) else raw.FPDFBitmap_BGR
            with closing(pdfium.PdfBitmap.new_native(width, height, pixel_format)) as bitmap:
                bitmap.fill_rect((255, 255, 255, 255), 0, 0, width, height)
                try:
                    status = raw.FPDF_RenderPageBitmap_Start(
                        bitmap,
                        page,
                        0,
                        0,
                        width,
                        height,
                        0,
                        raw.FPDF_ANNOT | raw.FPDF_RENDER_LIMITEDIMAGECACHE,
                        ctypes.byref(pause),
                    )
                    while status == raw.FPDF_RENDER_TOBECONTINUED:
                        status = raw.FPDF_RenderPage_Continue(page, ctypes.byref(pause))
                    if status != raw.FPDF_RENDER_DONE:
                        raise self.fail("pdf_render_failed", "render", page=index)
                    image = bitmap.to_numpy()[:, :, :3].copy()
                    from pc_knowledge_base.pdf_ocr import check_raster

                    check_raster(image)
                    return image, size
                finally:
                    raw.FPDF_RenderPage_Close(page)
        except ContentError:
            raise
        except Exception:
            raise self.fail("pdf_render_failed", "render", page=index) from None

    def _hidden_paths(self, page, geometry, index, image, objects):
        """Keep ordinary page decorations from supplying pixels for a hidden layer."""
        import numpy as np
        import pypdfium2.raw as raw

        groups = defaultdict(list)
        for obj in objects:
            if obj.type == raw.FPDF_PAGEOBJ_PATH:
                marked = obj.container is not None or raw.FPDFPageObj_CountMarks(obj) > 0
                groups[marked].append(obj)
        height, width = image.shape[:2]
        hidden = set()
        for paths in groups.values():
            # On a path-only page the background without paths is the white canvas.
            if len(paths) == len(objects):
                path_pixels = np.any(image != 255, axis=2)
            else:
                path_pixels = self._object_pixels(page, geometry, index, image, paths)
            for obj in paths:
                left, bottom, right, top = obj.get_bounds()
                x1, y1, x2, y2 = geometry.raster_bounds(((left, bottom), (right, top)), width, height)
                if x1 >= x2 or y1 >= y2 or not path_pixels[y1:y2, x1:x2].any():
                    hidden.add(obj)
        return hidden

    def _check_text_occlusion(self, objects, index):
        """A visible vector painted over earlier text prevents reliable OCR fusion."""
        import pypdfium2.raw as raw

        text_bounds = []
        for obj in objects:
            if obj.type == raw.FPDF_PAGEOBJ_TEXT:
                text_bounds.append(obj.get_bounds())
            elif obj.type == raw.FPDF_PAGEOBJ_PATH and _requires_visual(obj, text_bounds):
                left, bottom, right, top = obj.get_bounds()
                if any(
                    left < text_right and right > text_left and bottom < text_top and top > text_bottom
                    for text_left, text_bottom, text_right, text_top in text_bounds
                ):
                    raise self.fail("pdf_fusion_ambiguous", "fusion", page=index)

    def ocr_page(self, page, geometry, index, image, size, objects, *, include_native=False):
        import pypdfium2.raw as raw

        from pc_knowledge_base.pdf_ocr import OcrError

        hidden = self._hidden_paths(page, geometry, index, image, objects)
        objects = [obj for obj in objects if obj not in hidden]
        self._check_text_occlusion(objects, index)
        text_objects = [obj for obj in objects if obj.type == raw.FPDF_PAGEOBJ_TEXT]
        text_pixels = self._object_pixels(page, geometry, index, image, text_objects)
        try:
            native = (
                native_regions(page, geometry, objects, allow_unreliable=True, text_pixels=text_pixels)
                if include_native
                else []
            )
        except NativeOcrRequired:
            native = []
        try:
            if self._ocr_batch is None:
                self._ocr_batch = PdfOcrBatch()
            facts = self._ocr_batch.recognize(self.profile, image)
        except OcrError as error:
            raise self.fail(error.code, "ocr", page=index) from None
        from pc_knowledge_base.pdf_coverage import (
            ocr_text_candidates,
            structural_warnings,
            unique_warnings,
            visual_warnings,
        )
        from pc_knowledge_base.pdf_fusion import fuse_regions

        facts = ocr_text_candidates(objects, geometry, image, facts)
        obligations = visual_warnings(objects, geometry, image, facts, native, index, text_pixels=text_pixels)
        del image, text_pixels

        try:
            facts, conflicts = fuse_regions(native, facts, geometry, size)
        except ValueError:
            raise self.fail("pdf_fusion_ambiguous", "fusion", page=index) from None
        # Align OCR fragments with native baselines when available. Scan-only
        # pages take their reading orientation from the rendered image.
        layout = geometry.unrotated if native else geometry
        regions: list[TextRegion] = list(native)
        warnings = []
        for fact in facts:
            polygon = geometry.from_raster(fact.polygon, size.width, size.height)
            if fact.state != "recognized":
                warnings.append(
                    ParseWarning(
                        code="unreadable_region",
                        feature="pdf_ocr_" + fact.state,
                        locator=geometry.locator(index, polygon),
                    )
                )
            else:
                regions.append(TextRegion(fact.text, layout.canonical_box(polygon), polygon))
        warnings.extend(
            ParseWarning(
                code="unreadable_region", feature="pdf_native_ocr_conflict", locator=geometry.locator(index, r.polygon)
            )
            for r in conflicts
        )
        if not regions:
            warnings.append(ParseWarning(code="no_text", feature="pdf_ocr_no_text", locator=PageLocator(page=index)))
        obligations.extend(structural_warnings(objects, geometry, index, regions))
        warnings = unique_warnings([*warnings, *obligations])
        if len(warnings) > 64:
            raise self.fail("pdf_output_limit", "ocr", page=index)
        width, height = size.width, size.height
        if native and geometry.rotation in (90, 270):
            width, height = height, width
        ordered = merge_mixed_lines(regions, aspect_ratio=width / height)
        blocks = paragraph_blocks(ordered, geometry, index)
        return PageParseResult(
            source_digest=self.digest,
            profile=self.profile,
            page=index,
            blocks=blocks,
            report=PageProcessingReport(
                page=index,
                method="mixed" if native else "ocr",
                coverage_state="gap" if warnings else "covered",
                asset=PageAsset(source_digest=self.digest, page=index),
                raster_size=size,
                warnings=tuple(warnings),
            ),
        )

    def _object_pixels(self, page, geometry, index, image, objects):
        """Measure the group's contribution to the composed page, including clipping/OCG."""
        import ctypes

        import numpy as np
        import pypdfium2.raw as raw

        if not objects:
            return None
        disabled = []
        try:
            for obj in objects:
                active = raw.FPDF_BOOL()
                if not raw.FPDFPageObj_GetIsActive(obj, ctypes.byref(active)):
                    raise self.fail("pdf_render_failed", "render", page=index)
                if active.value:
                    if not raw.FPDFPageObj_SetIsActive(obj, False):
                        raise self.fail("pdf_render_failed", "render", page=index)
                    disabled.append(obj)
            background, _ = self.render(page, geometry, index)
            return np.any(image != background, axis=2)
        finally:
            for obj in disabled:
                if not raw.FPDFPageObj_SetIsActive(obj, True):
                    raise self.fail("pdf_render_failed", "render", page=index)

    def finalize(self, pages) -> ParsedDocument:
        self.preflight()
        if self.assembly is None:
            raise self.fail("pdf_invalid", "finalize")
        supplied_count = 0
        for index, result in enumerate(pages):
            if (
                not isinstance(result, PageParseResult)
                or index >= len(self.assembly.results)
                or result != self.assembly.results[index]
            ):
                raise self.fail("pdf_profile_mismatch", "finalize")
            supplied_count += 1
        if supplied_count != self.page_count:
            raise self.fail("pdf_invalid", "finalize")
        return self.assembly.finish()

    def close(self) -> None:
        self.closed = True
        self.ready = False
        if self.document is not None:
            self.document.close()
            self.document = None
        self.metadata = None
        self._ocr_batch = None
        self.assembly = None
        self.restored_pages = ()
        self.data = b""


ADAPTER = ParserAdapter(CAPABILITY, pdf_profile, session_factory=PdfSession)
