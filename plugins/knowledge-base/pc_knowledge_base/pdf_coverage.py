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

"""Settle visible text and graphics obligations after full-page recognition."""

import ctypes
from collections import Counter

import cv2
import numpy as np

from pc_knowledge_base.parser_contract import ParseWarning


def ocr_text_candidates(objects, geometry, image, facts):
    """Keep a solid vector that triggered OCR as a graphics coverage obligation."""
    import pypdfium2.raw as raw

    if not any(fact.state == "recognized" for fact in facts):
        return facts
    if not any(obj.type == raw.FPDF_PAGEOBJ_PATH for obj in objects):
        return facts
    height, width = image.shape[:2]
    raster_objects = []
    for obj in objects:
        left, bottom, right, top = obj.get_bounds()
        bounds = geometry.raster_bounds(((left, bottom), (right, top)), width, height)
        raster_objects.append((obj.type, bounds))

    def covers_solid_path(polygon):
        xs, ys = zip(*polygon, strict=True)
        left, top, right, bottom = min(xs), min(ys), max(xs), max(ys)
        overlaps = (
            (kind, (x1, y1, x2, y2))
            for kind, (x1, y1, x2, y2) in raster_objects
            if left < x2 and right > x1 and top < y2 and bottom > y1
        )
        only = next(overlaps, None)
        # A label or image overlapping the candidate may supply actual text.
        if only is None or only[0] != raw.FPDF_PAGEOBJ_PATH or next(overlaps, None) is not None:
            return False
        x1, y1, x2, y2 = only[1]
        if not (left <= x1 and top <= y1 and right >= x2 and bottom >= y2):
            return False
        # Ignore the one-pixel antialiasing fringe around the painted bounds.
        interior = image[y1 + 1 : y2 - 1, x1 + 1 : x2 - 1]
        return bool(interior.size and np.any(interior[0, 0] < 250) and np.all(interior == interior[0, 0]))

    return tuple(fact for fact in facts if fact.state != "recognized" or not covers_solid_path(fact.polygon))


def visual_warnings(objects, geometry, image, facts, native, index, *, text_pixels=None):
    from pc_knowledge_base.pdf import _requires_visual

    height, width = image.shape[:2]
    residual = np.any(image < 250, axis=2).astype(np.uint8)
    text_residual = text_pixels.copy() if text_pixels is not None else np.zeros_like(residual)
    # Recognition polygons include low-score/empty candidates: those are accounted
    # by regional text gaps, rather than a second unrelated graphics warning.
    for polygon in [fact.polygon for fact in facts] + [
        tuple((geometry.canonical(x, y)[0] * width, geometry.canonical(x, y)[1] * height) for x, y in r.polygon)
        for r in native
    ]:
        points = np.array(polygon, dtype=np.int32)
        mask = np.zeros_like(residual)
        cv2.fillPoly(mask, [points], 1)
        pad = max(2, round((points[:, 1].max() - points[:, 1].min()) * 0.2))
        mask = cv2.dilate(mask, np.ones((pad * 2 + 1, pad * 2 + 1), np.uint8))
        residual[mask != 0] = 0
        text_residual[mask != 0] = 0
    text_bounds = [obj.get_bounds() for obj in objects if obj.type == 1]
    warnings = []
    for obj in objects:
        if obj.type != 1 and not _requires_visual(obj, text_bounds):
            continue
        left, bottom, right, top = obj.get_bounds()
        left, bottom, right, top = (
            max(left, geometry.bounds[0]),
            max(bottom, geometry.bounds[1]),
            min(right, geometry.bounds[2]),
            min(top, geometry.bounds[3]),
        )
        if left >= right or bottom >= top:
            continue
        polygon = ((left, bottom), (right, bottom), (right, top), (left, top))
        x1, y1, x2, y2 = geometry.raster_bounds(polygon, width, height)
        if x1 >= x2 or y1 >= y2:
            continue
        area = (text_residual if obj.type == 1 else residual)[y1:y2, x1:x2]
        channels = [ctypes.c_uint() for _ in range(4)]
        import pypdfium2.raw as raw

        white_background = (
            obj.type == 2
            and raw.FPDFPageObj_GetFillColor(obj, *(ctypes.byref(c) for c in channels))
            and min(c.value for c in channels[:3]) >= 250
            and channels[3].value == 255
        )
        # A narrow component is still visible content. Recognition masks already
        # exclude text fringes; residual dimensions cannot prove decoration.
        if (obj.type != 2 or white_background) and not np.any(area):
            continue
        if obj.type == 1:
            code, feature = "unreadable_region", "pdf_unrepresented_text"
        elif obj.type in (2, 3):
            code, feature = "unsupported_content", "pdf_visual_content"
        else:
            code, feature = "coverage_unknown", "pdf_visual_region"
        warnings.append(ParseWarning(code=code, feature=feature, locator=geometry.locator(index, polygon)))
    return warnings


def _add_grid_segment(segments, start, end, position, *, along, across):
    low, high = sorted((start, end))
    low, high = max(low, along[0]), min(high, along[1])
    if low < high and across[0] <= position <= across[1]:
        segments.append((position, low, high))


def _continuous_rules(segments):
    """Join touching cell edges and count shared borders only once."""
    rules = []
    for position, start, end in sorted(segments):
        if rules and position == rules[-1][0] and start <= rules[-1][2]:
            _, first, last = rules[-1]
            rules[-1] = (position, first, max(last, end))
        else:
            rules.append((position, start, end))
    return rules


def _has_table_grid(horizontal, vertical):
    if len(horizontal) < 3 or len(vertical) < 3:
        return False
    rows, columns = _continuous_rules(horizontal), _continuous_rules(vertical)
    # Three rules must share both continuous borders and each meet an
    # interior divider. Cell widths or heights may vary across the grid.
    for parallel, perpendicular in ((rows, columns), (columns, rows)):
        counts = Counter()
        for position, start, end in parallel:
            crossings = [line for line in perpendicular if start <= line[0] <= end and line[1] <= position <= line[2]]
            if len(crossings) < 3:
                continue
            borders = crossings[0], crossings[-1]
            counts[borders] += 1
            if counts[borders] >= 3:
                return True
    return False


def structural_warnings(objects, geometry, index, native):
    import pypdfium2.raw as raw

    warnings = []
    # A grid has interior separators, unlike an isolated border or underline.
    horizontal, vertical = [], []
    x_bounds, y_bounds = geometry.bounds[::2], geometry.bounds[1::2]
    for obj in objects:
        if obj.type != raw.FPDF_PAGEOBJ_PATH:
            continue
        matrix = obj.get_matrix()
        previous = None
        for ordinal in range(raw.FPDFPath_CountSegments(obj)):
            segment = raw.FPDFPath_GetPathSegment(obj, ordinal)
            x, y = ctypes.c_float(), ctypes.c_float()
            if not raw.FPDFPathSegment_GetPoint(segment, ctypes.byref(x), ctypes.byref(y)):
                continue
            point = matrix.on_point(x.value, y.value)
            if previous is not None and raw.FPDFPathSegment_GetType(segment) == raw.FPDF_SEGMENT_LINETO:
                if abs(point[1] - previous[1]) < 1e-4:
                    _add_grid_segment(horizontal, previous[0], point[0], point[1], along=x_bounds, across=y_bounds)
                elif abs(point[0] - previous[0]) < 1e-4:
                    _add_grid_segment(vertical, previous[1], point[1], point[0], along=y_bounds, across=x_bounds)
            previous = point
    if _has_table_grid(horizontal, vertical):
        warnings.append(
            ParseWarning(
                code="unsupported_content",
                feature="pdf_table_structure",
                locator=geometry.locator(index, geometry_polygon(geometry)),
            )
        )
    if any(any(char in "∑∫√∏∂∇≈≠≤≥" for char in region.text) for region in native):
        warnings.append(
            ParseWarning(
                code="unsupported_content",
                feature="pdf_formula",
                locator=geometry.locator(index, geometry_polygon(geometry)),
            )
        )
    return warnings


def geometry_polygon(geometry):
    left, bottom, right, top = geometry.bounds
    return ((left, bottom), (right, bottom), (right, top), (left, top))


def unique_warnings(warnings):
    return tuple({warning.model_dump_json(): warning for warning in warnings}.values())
