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

"""Reconcile native text with full-page OCR along the unrotated PDF baselines."""

import unicodedata
from dataclasses import replace
from itertools import pairwise


def normalized(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def _bounds(polygon):
    xs, ys = zip(*polygon, strict=True)
    return min(xs), min(ys), max(xs), max(ys)


def raster_envelope(characters):
    left, top, right, bottom = _bounds(p for _, polygon in characters for p in polygon)
    return ((left, top), (right, top), (right, bottom), (left, bottom))


def _native_span(regions, left, right):
    return "".join(value for region in regions for value, x in region.glyph_centers if left <= x <= right)


def fuse_regions(native, facts, geometry, size):  # noqa: C901
    remaining, conflicts = [], []
    lines = sorted(((r, _bounds(r.polygon)) for r in native), key=lambda line: line[1][0])
    for fact in facts:
        left, bottom, right, top = _bounds(geometry.from_raster(fact.polygon, size.width, size.height))
        height = top - bottom
        matches = [
            (region, box)
            for region, box in lines
            if abs((box[1] + box[3] - top - bottom) / 2) < height * 0.6 and box[0] < right and box[2] > left
        ]
        if not matches:
            remaining.append(fact)
            continue
        regions, boxes = zip(*matches, strict=True)
        # A whole-region duplicate needs contiguous native coverage, not merely
        # a bounding box around distant native fragments.
        native_height = min(b[3] - b[1] for b in boxes)
        common_band = max(b[1] for b in boxes) < min(b[3] for b in boxes)
        covered = (
            common_band
            and bottom >= min(b[1] for b in boxes) - native_height * 0.4
            and top <= max(b[3] for b in boxes) + native_height * 0.4
            and left >= boxes[0][0] - native_height * 0.4
            and right <= boxes[-1][2] + native_height * 0.4
            and all(b[0] - a[2] < height for a, b in pairwise(boxes))
        )
        if covered:
            if fact.state == "recognized" and normalized(fact.text) != normalized(_native_span(regions, left, right)):
                conflicts.extend(regions)
            continue
        if fact.state != "recognized":
            remaining.extend(remaining_gaps(fact, regions, geometry, size))
            continue
        aligned_text = "".join(label for label, _ in fact.characters if not label.isspace())
        if not aligned_text or aligned_text != "".join(fact.text.split()):
            raise ValueError("Cannot separate a region without complete model alignment")  # noqa: TRY003
        groups, group = [], []
        matched = [[] for _ in matches]
        for character in fact.characters:
            value, polygon = character
            x1, y1, x2, y2 = _bounds(geometry.from_raster(polygon, size.width, size.height))
            cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
            owners = [
                i
                for i, b in enumerate(boxes)
                if b[0] - native_height * 0.15 <= cx <= b[2] + native_height * 0.15
                and b[1] - native_height * 0.25 <= cy <= b[3] + native_height * 0.25
            ]
            if owners:
                matched[owners[0]].append((value, x1, x2))
                if group:
                    groups.append(group)
                    group = []
            else:
                group.append(character)
        if group:
            groups.append(group)
        if not any(matched):
            # Detector padding can reach the next word even when the aligned text is separate.
            envelope = raster_envelope(fact.characters)
            x1, y1, x2, y2 = _bounds(geometry.from_raster(envelope, size.width, size.height))
            if any(x1 < b[2] and x2 > b[0] and y1 < b[3] and y2 > b[1] for b in boxes):
                raise ValueError("Overlapping sources have no reliable model alignment")  # noqa: TRY003
            remaining.append(replace(fact, polygon=envelope))
            continue
        for region, characters in zip(regions, matched, strict=True):
            if characters:
                values, starts, ends = zip(*characters, strict=True)
                span = _native_span([region], min(starts), max(ends))
                if normalized("".join(values)) != normalized(span):
                    conflicts.append(region)
        for group in groups:
            aligned = "".join(value for value, _ in group)
            text = aligned.strip()
            if text:
                start = aligned.index(text)
                group = group[start : start + len(text)]
                remaining.append(replace(fact, text=text, polygon=raster_envelope(group), characters=tuple(group)))
    return remaining, conflicts


def remaining_gaps(fact, native, geometry, size):
    """Subtract reliable native rectangles in both axes; never fill a tall gap."""
    from shapely.geometry import Polygon, box

    shape = Polygon(tuple((x / size.width, y / size.height) for x, y in fact.polygon))
    pieces = [shape]
    for region in native:
        # Subtract in the detector's display frame, with padding based on
        # the line height in reading orientation even for vertical raster boxes.
        left, top, right, bottom = geometry.canonical_box(region.polygon) if geometry.rotation else region.box
        height = region.box[3] - region.box[1]
        left, top, right, bottom = left - height * 0.4, top - height * 0.4, right + height * 0.4, bottom + height * 0.4
        # Four disjoint half-planes avoid polygons with holes, whose exterior
        # alone would put already-covered native text back into a gap locator.
        masks = (box(-1, -1, left, 2), box(right, -1, 2, 2), box(left, -1, right, top), box(left, bottom, right, 2))
        pieces = [
            part
            for piece in pieces
            for mask in masks
            if not (part := piece.intersection(mask)).is_empty and part.area > 0
        ]
    results = []
    for piece in pieces:
        if piece.geom_type != "Polygon" or len(piece.exterior.coords) > 17:
            raise ValueError("Gap geometry cannot be represented reliably")  # noqa: TRY003
        polygon = tuple((float(x * size.width), float(y * size.height)) for x, y in list(piece.exterior.coords)[:-1])
        results.append(replace(fact, polygon=polygon))
    return results
