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

"""Reconcile native text with full-page OCR in displayed page coordinates."""

import unicodedata
from dataclasses import replace
from itertools import pairwise


def normalized(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def display_box(polygon, geometry, size):
    points = [geometry.canonical(x, y) for x, y in geometry.from_raster(polygon, size.width, size.height)]
    return min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points)


def raster_envelope(characters):
    points = [p for _, polygon in characters for p in polygon]
    left, top, right, bottom = (
        min(p[0] for p in points),
        min(p[1] for p in points),
        max(p[0] for p in points),
        max(p[1] for p in points),
    )
    return ((left, top), (right, top), (right, bottom), (left, bottom))


def fuse_regions(native, facts, geometry, size):  # noqa: C901
    remaining, conflicts = [], []
    for fact in facts:
        left, top, right, bottom = display_box(fact.polygon, geometry, size)
        height = bottom - top
        matches = sorted(
            (
                r
                for r in native
                if abs((r.box[1] + r.box[3] - top - bottom) / 2) < height * 0.6 and r.box[0] < right and r.box[2] > left
            ),
            key=lambda r: r.box[0],
        )
        if not matches:
            remaining.append(fact)
            continue
        # A whole-region duplicate needs contiguous native coverage, not merely
        # a bounding box around distant native fragments.
        native_height = min(r.box[3] - r.box[1] for r in matches)
        common_band = max(r.box[1] for r in matches) < min(r.box[3] for r in matches)
        covered = (
            common_band
            and top >= min(r.box[1] for r in matches) - native_height * 0.4
            and bottom <= max(r.box[3] for r in matches) + native_height * 0.4
            and left >= matches[0].box[0] - native_height * 0.4
            and right <= matches[-1].box[2] + native_height * 0.4
            and all(b.box[0] - a.box[2] < height for a, b in pairwise(matches))
        )
        same_span = (
            left <= matches[0].box[0] + native_height * 0.4 and right >= matches[-1].box[2] - native_height * 0.4
        )
        if covered:
            # A fact inside a native line is only a fragment. Compare text
            # when the OCR and native regions cover the same displayed span.
            if (
                same_span
                and fact.state == "recognized"
                and normalized(fact.text) != normalized("".join(r.text for r in matches))
            ):
                conflicts.extend(matches)
            continue
        if fact.state != "recognized":
            remaining.extend(remaining_gaps(fact, matches, geometry, size))
            continue
        if not fact.characters:
            raise ValueError("Cannot separate a region without model alignment")  # noqa: TRY003
        groups, group, matched = [], [], []
        for character in fact.characters:
            value, polygon = character
            box = display_box(polygon, geometry, size)
            center = (box[0] + box[2]) / 2
            owners = [
                r
                for r in matches
                if r.box[0] - native_height * 0.15 <= center <= r.box[2] + native_height * 0.15
                and r.box[1] - native_height * 0.25 <= (box[1] + box[3]) / 2 <= r.box[3] + native_height * 0.25
            ]
            if owners:
                matched.append(value)
                if group:
                    groups.append(group)
                    group = []
            else:
                group.append(character)
        if group:
            groups.append(group)
        if not matched:
            raise ValueError("Overlapping sources have no reliable model alignment")  # noqa: TRY003
        if fact.state == "recognized" and normalized("".join(matched)) != normalized("".join(r.text for r in matches)):
            conflicts.extend(matches)
        for group in groups:
            text = "".join(value for value, _ in group).strip()
            if text:
                remaining.append(replace(fact, text=text, polygon=raster_envelope(group), characters=tuple(group)))
    return remaining, conflicts


def remaining_gaps(fact, native, geometry, size):
    """Subtract reliable native rectangles in both axes; never fill a tall gap."""
    from shapely.geometry import Polygon, box

    shape = Polygon(tuple((x / size.width, y / size.height) for x, y in fact.polygon))
    pieces = [shape]
    for region in native:
        left, top, right, bottom = region.box
        height = bottom - top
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
