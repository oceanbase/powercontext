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

"""Versioned, backend-independent results and source locations."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from typing import Annotated, Literal, Protocol

from pydantic import ConfigDict, Field, FiniteFloat, PositiveInt, TypeAdapter, model_validator

from pc_knowledge_base.models import Model, canonical, identity

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Index = Annotated[int, Field(ge=0, le=2**31 - 1)]
EndIndex = Annotated[int, Field(gt=0, le=2**31 - 1)]
ShortName = Annotated[str, Field(min_length=1, max_length=128)]
Point = tuple[FiniteFloat, FiniteFloat]
Format = Literal["markdown", "text", "pdf", "jpeg", "png", "webp", "docx", "xlsx", "pptx", "csv", "html"]
CONTEXT_LOCATOR_MAX_BYTES = 1024


class ContentError(ValueError):
    """A deterministic input error; a later file can still be consumed."""

    def __init__(self, message: str, *, report: ParseFailure | None = None):
        super().__init__(message)
        self.report = report


class _ContractModel(Model):
    model_config = ConfigDict(frozen=True)


class Span(_ContractModel):
    """Zero-based, half-open range."""

    start: Index
    end: EndIndex

    @model_validator(mode="after")
    def validate_order(self):
        if self.start >= self.end:
            raise ValueError("A source range must be nonempty")  # noqa: TRY003
        return self


class LineLocator(_ContractModel):
    kind: Literal["lines"] = "lines"
    lines: Span


class CharacterLocator(_ContractModel):
    kind: Literal["characters"] = "characters"
    characters: Span


class Geometry(_ContractModel):
    """Native polygon and its affine map to the normalized display box."""

    origin: Literal["top_left", "bottom_left"]
    unit: Literal["pixel", "point", "emu"]
    reference_box: Literal["image", "crop_box", "media_box", "slide"]
    frame: Literal["decoded_image", "unrotated_page", "slide"]
    bounds: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat]
    native_to_canonical: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat]
    native_polygon: tuple[Point, ...] = Field(min_length=3, max_length=16)

    def transform(self, point: Point) -> Point:
        a, b, c, d, e, f = self.native_to_canonical
        x, y = point
        return a * x + b * y + c, d * x + e * y + f

    @property
    def canonical_polygon(self) -> tuple[Point, ...]:
        return tuple(self.transform(point) for point in self.native_polygon)

    @model_validator(mode="after")
    def validate_geometry(self):
        frame_rules = {
            "decoded_image": ("top_left", "pixel", {"image"}),
            "unrotated_page": ("bottom_left", "point", {"crop_box", "media_box"}),
            "slide": ("top_left", "emu", {"slide"}),
        }
        origin, unit, boxes = frame_rules[self.frame]
        if (self.origin, self.unit) != (origin, unit) or self.reference_box not in boxes:
            raise ValueError("The native reference box, origin and unit must match the frame")  # noqa: TRY003
        left, min_y, right, max_y = self.bounds
        if left >= right or min_y >= max_y:
            raise ValueError("The native reference box must have positive area")  # noqa: TRY003
        corners = ((left, min_y), (left, max_y), (right, min_y), (right, max_y))
        transformed = {(round(x, 12), round(y, 12)) for x, y in map(self.transform, corners)}
        if transformed != {(0, 0), (1, 0), (0, 1), (1, 1)}:
            raise ValueError("The affine map must map the native reference box to the unit box")  # noqa: TRY003
        a, b, _, d, e, _ = self.native_to_canonical
        if ((a * e - b * d) > 0) != (self.origin == "top_left"):
            raise ValueError("The affine map must preserve the native display orientation")  # noqa: TRY003
        if self.origin == "top_left":
            top_left, _, top_right, _ = corners
            anchors = tuple(
                tuple(round(value, 12) for value in self.transform(point)) for point in (top_left, top_right)
            )
            if anchors != ((0, 0), (1, 0)):
                raise ValueError("The decoded image or slide must keep its top edge in display order")  # noqa: TRY003
        if any(not (left <= x <= right and min_y <= y <= max_y) for x, y in self.native_polygon):
            raise ValueError("The native polygon must be inside its reference box")  # noqa: TRY003
        return self


class PageLocator(_ContractModel):
    kind: Literal["page"] = "page"
    page: Index
    region: Geometry | None = None

    @model_validator(mode="after")
    def validate_region(self):
        if self.region is not None and self.region.frame != "unrotated_page":
            raise ValueError("Page regions require a native page frame")  # noqa: TRY003
        return self


class ParagraphLocator(_ContractModel):
    kind: Literal["paragraph"] = "paragraph"
    paragraph: Index
    characters: Span | None = None


class TableLocator(_ContractModel):
    kind: Literal["table"] = "table"
    table: Index
    rows: Span
    columns: Span


class SlideLocator(_ContractModel):
    kind: Literal["slide"] = "slide"
    slide: Index
    shape_path: tuple[Index, ...] = Field(default=(), max_length=16)
    rows: Span | None = None
    columns: Span | None = None
    region: Geometry | None = None

    @model_validator(mode="after")
    def validate_location(self):
        if (self.rows is None) != (self.columns is None) or (self.rows is not None and not self.shape_path):
            raise ValueError("Slide table regions require a shape path and both grid ranges")  # noqa: TRY003
        if self.region is not None and self.region.frame != "slide":
            raise ValueError("Slide regions require a native slide frame")  # noqa: TRY003
        return self


class SheetLocator(_ContractModel):
    kind: Literal["sheet"] = "sheet"
    sheet: Index
    rows: Span
    columns: Span


class RecordLocator(_ContractModel):
    kind: Literal["records"] = "records"
    rows: Span
    columns: Span


class ImageLocator(_ContractModel):
    kind: Literal["image"] = "image"
    index: Index
    region: Geometry
    confidence: FiniteFloat | None = Field(default=None, ge=0, le=1)

    @model_validator(mode="after")
    def validate_region(self):
        if self.region.frame != "decoded_image":
            raise ValueError("Image regions require a decoded image frame")  # noqa: TRY003
        return self

    @classmethod
    def from_pixels(
        cls, index: int, width: int, height: int, polygon: tuple[Point, ...], confidence: float | None = None
    ):
        if width <= 0 or height <= 0:
            raise ValueError("Image dimensions must be positive")  # noqa: TRY003
        return cls(
            index=index,
            confidence=confidence,
            region=Geometry(
                origin="top_left",
                unit="pixel",
                reference_box="image",
                frame="decoded_image",
                bounds=(0, 0, width, height),
                native_to_canonical=(1 / width, 0, 0, 0, 1 / height, 0),
                native_polygon=polygon,
            ),
        )


class MarkupLocator(_ContractModel):
    """An extracted block identified by the node it was mapped from.

    `block` and the source-specific details describe the whole chunk only while it maps to one
    node; packing clears what no longer holds. `path` is replayable with the recorded profile.
    """

    kind: Literal["markup"] = "markup"
    path: Annotated[str, Field(min_length=1, max_length=512)]
    block: Literal["heading", "paragraph", "list", "table", "code", "quote"] | None = None
    language: ShortName | None = None
    rows: Index | None = None
    columns: Index | None = None


Locator = Annotated[
    LineLocator
    | CharacterLocator
    | PageLocator
    | ParagraphLocator
    | TableLocator
    | SlideLocator
    | SheetLocator
    | RecordLocator
    | ImageLocator
    | MarkupLocator,
    Field(discriminator="kind"),
]


_LOCATOR = TypeAdapter(Locator)


def parse_locator(value: object) -> Locator:
    """Validate a stored locator payload against the discriminated union."""

    return _LOCATOR.validate_python(value)


def context_locator(locator: Locator) -> dict[str, object]:
    """Serialize a bounded locator for Prepared Context."""

    fields = {
        "lines": {"lines"},
        "characters": {"characters"},
        "page": {"page"},
        "paragraph": {"paragraph", "characters"},
        "table": {"table", "rows", "columns"},
        "slide": {"slide", "shape_path", "rows", "columns"},
        "sheet": {"sheet", "rows", "columns"},
        "records": {"rows", "columns"},
        "image": {"index", "confidence"},
        "markup": {"block"},
    }
    result = locator.model_dump(mode="json", include={"kind", *fields[locator.kind]}, exclude_none=True)
    if isinstance(locator, (PageLocator, SlideLocator, ImageLocator)) and locator.region is not None:
        result["polygon"] = [[round(x, 8), round(y, 8)] for x, y in locator.region.canonical_polygon]
    return result


def serialize_context_locator(locator: Locator) -> bytes:
    """Encode the v1 locator fields as compact UTF-8 for a downstream context consumer."""

    encoded = canonical(context_locator(locator)).encode("utf-8")
    if len(encoded) > CONTEXT_LOCATOR_MAX_BYTES:
        raise ContentError("Prepared Context locator exceeds its byte budget")  # noqa: TRY003
    return encoded


class ParserProfile(_ContractModel):
    parser: ShortName
    version: ShortName
    config_digest: Sha256
    locator_version: PositiveInt = 1
    model_digest: Sha256 | None = None


class ParsedBlock(_ContractModel):
    text: str
    locator: Locator
    heading_path: tuple[str, ...] = ()
    references: tuple[tuple[str, str], ...] = ()


class ParseWarning(_ContractModel):
    code: Literal["unsupported_content", "unreadable_region", "no_text", "coverage_unknown"]
    feature: ShortName
    locator: Locator | None = None


class Coverage(_ContractModel):
    unit: Literal["block", "page", "slide", "sheet", "record", "image"]
    covered: Index
    total: Index | None = None
    warnings: tuple[ParseWarning, ...] = Field(default=(), max_length=64)

    @model_validator(mode="after")
    def validate_counts(self):
        if self.total is not None and self.covered > self.total:
            raise ValueError("Covered units exceed the total")  # noqa: TRY003
        if (self.total is None or self.covered < self.total) and not self.warnings:
            raise ValueError("Coverage gaps require a warning")  # noqa: TRY003
        return self


class BlockRange(_ContractModel):
    """Zero-based block range; blank and OCR-empty pages can have no blocks."""

    start: Index
    end: Index

    @model_validator(mode="after")
    def validate_order(self):
        if self.end < self.start:
            raise ValueError("Block range ends before its start")  # noqa: TRY003
        return self


class PageAsset(_ContractModel):
    source_digest: Sha256
    page: Index


class RasterSize(_ContractModel):
    width: Annotated[int, Field(ge=1, le=2000)]
    height: Annotated[int, Field(ge=1, le=2000)]


class PageFacts(_ContractModel):
    page: Index
    method: Literal["native", "ocr", "mixed", "blank"]
    coverage_state: Literal["covered", "gap"]
    asset: PageAsset
    raster_size: RasterSize | None = None

    @model_validator(mode="after")
    def validate_asset(self):
        if self.asset.page != self.page:
            raise ValueError("Page asset belongs to another page")  # noqa: TRY003
        if self.method == "blank" and self.coverage_state != "covered":
            raise ValueError("Confirmed blank pages are covered")  # noqa: TRY003
        return self


class PageProcessingReport(PageFacts):
    warnings: tuple[ParseWarning, ...] = Field(default=(), max_length=64)

    @model_validator(mode="after")
    def validate_warnings(self):
        if (self.coverage_state == "gap") != bool(self.warnings):
            raise ValueError("Page gaps and warnings must agree")  # noqa: TRY003
        for warning in self.warnings:
            if not isinstance(warning.locator, PageLocator) or warning.locator.page != self.page:
                raise ValueError("Page warnings must locate their own page")  # noqa: TRY003
        return self


class PageReport(PageProcessingReport):
    block_range: BlockRange


class PageParseResult(_ContractModel):
    schema_version: Literal[1] = 1
    source_digest: Sha256
    profile: ParserProfile
    page: Index
    blocks: tuple[ParsedBlock, ...]
    report: PageProcessingReport

    @model_validator(mode="after")
    def validate_page(self):
        if self.report.page != self.page or self.report.asset.source_digest != self.source_digest:
            raise ValueError("Page result identity disagrees with its report")  # noqa: TRY003
        if self.report.method == "blank" and self.blocks:
            raise ValueError("Blank pages cannot contain text blocks")  # noqa: TRY003
        for block in self.blocks:
            if not block.text.strip() or not isinstance(block.locator, PageLocator) or block.locator.page != self.page:
                raise ValueError("Page blocks require text and the matching page locator")  # noqa: TRY003
        return self


class PageCheckpoint(_ContractModel):
    """Integrity envelope for one complete page; persistence is Worker-owned."""

    schema_version: Literal[1] = 1
    source_digest: Sha256
    profile: ParserProfile
    page: Index
    payload_digest: Sha256
    page_result: PageParseResult

    @classmethod
    def from_page(cls, result: PageParseResult) -> PageCheckpoint:
        return cls(
            source_digest=result.source_digest,
            profile=result.profile,
            page=result.page,
            payload_digest=hashlib.sha256(canonical(result.model_dump(mode="json")).encode("utf-8")).hexdigest(),
            page_result=result,
        )

    @model_validator(mode="after")
    def validate_payload(self):
        result = self.page_result
        digest = hashlib.sha256(canonical(result.model_dump(mode="json")).encode("utf-8")).hexdigest()
        if (
            result.source_digest != self.source_digest
            or result.profile != self.profile
            or result.page != self.page
            or digest != self.payload_digest
        ):
            raise ValueError("Page checkpoint identity or payload digest mismatch")  # noqa: TRY003
        return self


class ParsedDocument(_ContractModel):
    """Shared result with optional complete page reports.

    Missing page facts remain unknown for historical results. Omit only the
    unused extension fields so existing formats keep their serialized shape.
    """

    schema_version: Literal[1] = 1
    source_digest: Sha256
    format: Format
    profile: ParserProfile
    coverage: Coverage
    blocks: tuple[ParsedBlock, ...]
    page_count: Annotated[int, Field(ge=1, le=1000)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    pages: tuple[PageReport, ...] = Field(default=(), max_length=1000, exclude_if=lambda value: not value)

    @property
    def result_id(self) -> str:
        return parsed_result_id(self.source_digest, self.format, self.profile)

    @model_validator(mode="after")
    def validate_pages(self):
        if self.page_count is None:
            if self.pages:
                raise ValueError("Page reports require the source page count")  # noqa: TRY003
            return self
        if len(self.pages) != self.page_count:
            raise ValueError("Every source page needs a report")  # noqa: TRY003
        offset = 0
        for index, report in enumerate(self.pages):
            if report.page != index or report.block_range.start != offset or report.block_range.end > len(self.blocks):
                raise ValueError("Page reports must partition blocks in source order")  # noqa: TRY003
            PageParseResult(
                source_digest=self.source_digest,
                profile=self.profile,
                page=index,
                blocks=self.blocks[offset : report.block_range.end],
                report=report.model_dump(exclude={"block_range"}),
            )
            offset = report.block_range.end
        if offset != len(self.blocks) or not any(block.text.strip() for block in self.blocks):
            raise ValueError("A complete document requires valid content and no unassigned blocks")  # noqa: TRY003
        if self.coverage != page_coverage(self.pages, self.page_count):
            raise ValueError("Document coverage disagrees with page reports")  # noqa: TRY003
        return self


def read_parsed_document(data: str | bytes) -> ParsedDocument:
    """Read shared results without inventing historical page-processing facts."""
    return ParsedDocument.model_validate_json(data)


def serialize_parsed_document(document: ParsedDocument) -> bytes:
    """Compact UTF-8 JSON, retaining existing null/default fields and active page facts."""
    return canonical(document.model_dump(mode="json")).encode("utf-8")


class CompletedPage(PageFacts):
    block_count: Index


class LimitViolation(_ContractModel):
    resource: ShortName
    limit: Annotated[int, Field(ge=0)]
    observed: Annotated[int, Field(ge=0)]


class ParseFailure(_ContractModel):
    source_digest: Sha256
    profile: ParserProfile | None = None
    stage: Literal["preflight", "native", "render", "ocr", "fusion", "layout", "finalize"]
    code: Literal[
        "pdf_input_limit",
        "pdf_page_limit",
        "pdf_invalid",
        "pdf_encrypted",
        "pdf_runtime_unavailable",
        "pdf_render_failed",
        "pdf_ocr_failed",
        "pdf_ocr_input_limit",
        "pdf_ocr_candidate_limit",
        "pdf_fusion_ambiguous",
        "pdf_layout_ambiguous",
        "pdf_output_limit",
        "pdf_no_content",
        "pdf_profile_mismatch",
        "pdf_unsupported_form",
    ]
    page_count: Index | None = None
    failed_page: Index | None = None
    coverage: Coverage
    completed_pages: tuple[CompletedPage, ...] = Field(default=(), max_length=1000)
    limit_violation: LimitViolation | None = None


def page_coverage(pages: Iterable[PageProcessingReport], total: int | None) -> Coverage:
    pages = tuple(pages)
    warnings = {
        (warning.code, warning.feature): warning.model_copy(update={"locator": None})
        for page in pages
        for warning in page.warnings
    }
    covered = sum(page.coverage_state == "covered" for page in pages)
    if (total is None or covered < total) and not warnings:
        warning = ParseWarning(code="coverage_unknown", feature="unprocessed_pages")
        warnings[(warning.code, warning.feature)] = warning
    if len(warnings) > 64:
        raise ValueError("Document warning budget exceeded")  # noqa: TRY003
    return Coverage(unit="page", covered=covered, total=total, warnings=tuple(warnings.values()))


def parsed_result_id(source_digest: str, format: Format, profile: ParserProfile) -> str:  # noqa: A002
    return identity("kb-parse-v1", source_digest, format, profile.model_dump(mode="json"))


def can_reuse_parse(
    previous_result_id: str | None, source_digest: str, source_format: Format, profile: ParserProfile
) -> bool:
    return previous_result_id == parsed_result_id(source_digest, source_format, profile)


class ResourceLimits(_ContractModel):
    input_bytes: PositiveInt
    output_bytes: PositiveInt | None = None
    expanded_bytes: PositiveInt | None = None
    pixels: PositiveInt | None = None
    pages: PositiveInt | None = None
    slides: PositiveInt | None = None
    rows: PositiveInt | None = None
    columns: PositiveInt | None = None
    cells: PositiveInt | None = None
    extracted_chars: PositiveInt | None = None


class FormatCapability(_ContractModel):
    format: Format
    extensions: tuple[str, ...] = Field(min_length=1)
    limits: ResourceLimits
    text: bool = True
    ocr: bool = False
    requires_renderer: bool = False


class PreflightCounts(_ContractModel):
    """Exact source totals, independent of blocks or successfully extracted units."""

    pages: Index | None = None
    slides: Index | None = None

    def check(self, capability: FormatCapability) -> None:
        """Apply the declared page or slide limits before extraction or publication."""

        for field, count, limit in (
            ("pages", self.pages, capability.limits.pages),
            ("slides", self.slides, capability.limits.slides),
        ):
            if limit is None:
                continue
            if count is None:
                detail = " via the configured renderer" if capability.requires_renderer and field == "pages" else ""
                raise ContentError(f"Unable to verify {field}{detail}")  # noqa: TRY003
            if count > limit:
                raise ContentError(f"Document exceeds {limit} {field}")  # noqa: TRY003


@dataclass(frozen=True)
class ParserOutput:
    blocks: tuple[ParsedBlock, ...]
    coverage: Coverage


class PagedParserSession(Protocol):
    def preflight(self) -> PreflightCounts: ...
    def parse_page(self, page: int, /) -> PageParseResult: ...
    def finalize(self, pages: Iterable[PageParseResult]) -> ParsedDocument: ...
    def close(self) -> None: ...


class PageResultAssembler:
    """Account complete local pages without re-encoding accumulated block text.

    Pages may arrive out of order during recovery. Only range digit widths and
    bounded page/coverage facts are revisited when a preceding page is inserted.
    """

    def __init__(self, source_digest: str, profile: ParserProfile, page_count: int, limit: int):
        self.source_digest, self.profile, self.page_count, self.limit = source_digest, profile, page_count, limit
        self._results: dict[int, PageParseResult] = {}
        self._block_bytes: dict[int, int] = {}
        self._report_bytes: dict[int, int] = {}
        self.block_count = 0
        self.output_bytes = 0

    @property
    def results(self) -> list[PageParseResult]:
        return [self._results[index] for index in sorted(self._results)]

    @property
    def reports(self) -> list[PageReport]:
        reports, offset = [], 0
        for result in self.results:
            end = offset + len(result.blocks)
            reports.append(PageReport(**result.report.model_dump(), block_range=BlockRange(start=offset, end=end)))
            offset = end
        return reports

    def failure(self, code, stage, *, page=None, violation=None) -> ContentError:
        completed = tuple(
            CompletedPage(**result.report.model_dump(exclude={"warnings"}), block_count=len(result.blocks))
            for result in self.results
        )
        report = ParseFailure(
            source_digest=self.source_digest,
            profile=self.profile,
            page_count=self.page_count,
            failed_page=page,
            stage=stage,
            code=code,
            limit_violation=violation,
            coverage=page_coverage((result.report for result in self.results), self.page_count),
            completed_pages=completed,
        )
        return ContentError(code, report=report)

    def add(self, result: PageParseResult) -> None:
        if (
            result.source_digest != self.source_digest
            or result.profile != self.profile
            or result.page in self._results
            or result.page >= self.page_count
        ):
            raise self.failure("pdf_profile_mismatch", "finalize", page=result.page)
        report = PageReport(**result.report.model_dump(), block_range=BlockRange(start=0, end=0))
        block_bytes = sum(len(canonical(block.model_dump(mode="json")).encode("utf-8")) for block in result.blocks)
        report_bytes = len(canonical(report.model_dump(mode="json")).encode("utf-8")) - 2
        ordered = sorted([*self.results, result], key=lambda page: page.page)
        try:
            # Pending pages are not synthetic warnings in the final output size.
            coverage = page_coverage((r.report for r in ordered), len(ordered))
        except ValueError:
            raise self.failure("pdf_output_limit", "finalize", page=result.page) from None
        header = {
            "schema_version": 1,
            "source_digest": self.source_digest,
            "format": "pdf",
            "profile": self.profile.model_dump(mode="json"),
            "coverage": {**coverage.model_dump(mode="json"), "total": self.page_count},
            "blocks": [],
            "page_count": self.page_count,
            "pages": [],
        }
        count = self.block_count + len(result.blocks)
        size = len(canonical(header).encode("utf-8")) + sum(self._block_bytes.values()) + block_bytes
        size += max(0, count - 1) + len(ordered) - 1
        offset = 0
        for page in ordered:
            end = offset + len(page.blocks)
            size += report_bytes if page.page == result.page else self._report_bytes[page.page]
            size += len(str(offset)) + len(str(end))
            offset = end
        if size > self.limit:
            raise self.failure(
                "pdf_output_limit",
                "finalize",
                page=result.page,
                violation=LimitViolation(resource="output_bytes", limit=self.limit, observed=size),
            )
        self._results[result.page] = result
        self._block_bytes[result.page], self._report_bytes[result.page] = block_bytes, report_bytes
        self.block_count, self.output_bytes = count, size

    def finish(self) -> ParsedDocument:
        if set(self._results) != set(range(self.page_count)):
            raise self.failure("pdf_invalid", "finalize")
        if not self.block_count:
            raise self.failure("pdf_no_content", "finalize")
        return ParsedDocument(
            source_digest=self.source_digest,
            format="pdf",
            profile=self.profile,
            coverage=page_coverage(self.reports, self.page_count),
            blocks=tuple(block for result in self.results for block in result.blocks),
            page_count=self.page_count,
            pages=tuple(self.reports),
        )


@dataclass(frozen=True)
class ParserAdapter:
    capability: FormatCapability
    profile: Callable[[], ParserProfile]
    parse: Callable[[bytes, ResourceLimits], ParserOutput] | None = None
    count: Callable[[bytes, ResourceLimits], PreflightCounts] | None = None
    session_factory: (
        Callable[[bytes, ResourceLimits, ParserProfile, tuple[PageCheckpoint, ...]], PagedParserSession] | None
    ) = None

    def __post_init__(self):
        if (self.parse is None) == (self.session_factory is None):
            raise ValueError("Choose exactly one parse callback or session factory")  # noqa: TRY003
        if self.session_factory is not None and self.count is not None:
            raise ValueError("A paged session owns its preflight count")  # noqa: TRY003

    def open_session(
        self, data: bytes, *, profile: ParserProfile | None = None, restored_pages: tuple[PageCheckpoint, ...] = ()
    ) -> PagedParserSession:
        if self.session_factory is None:
            raise ValueError("This parser does not provide a page session")  # noqa: TRY003
        # Session preflight owns input admission so structured diagnostics survive.
        try:
            current = self.profile()
        except (ImportError, PackageNotFoundError):
            report = ParseFailure(
                source_digest=hashlib.sha256(data).hexdigest(),
                stage="preflight",
                code="pdf_runtime_unavailable",
                coverage=page_coverage((), None),
            )
            raise ContentError("pdf_runtime_unavailable", report=report) from None
        if profile is not None and profile != current:
            report = ParseFailure(
                source_digest=hashlib.sha256(data).hexdigest(),
                profile=current,
                stage="preflight",
                code="pdf_profile_mismatch",
                coverage=page_coverage((), None),
            )
            raise ContentError("pdf_profile_mismatch", report=report)
        return self.session_factory(data, self.capability.limits, current, restored_pages)

    def check_input_size(self, data: bytes) -> None:
        limit = self.capability.limits.input_bytes
        if len(data) > limit:
            message = "File exceeds 16 MiB" if limit == 16 * 1024 * 1024 else f"File exceeds {limit} bytes"
            raise ContentError(message)

    def preflight(self, data: bytes) -> PreflightCounts:
        if self.session_factory is not None:
            with closing(self.open_session(data)) as session:
                counts = session.preflight()
        else:
            self.check_input_size(data)
            counts = PreflightCounts() if self.count is None else self.count(data, self.capability.limits)
        counts.check(self.capability)
        return counts

    def parse_document(self, data: bytes, *, profile: ParserProfile | None = None) -> ParsedDocument:
        if self.session_factory is not None:
            session = self.open_session(data, profile=profile)
            try:
                counts = session.preflight()
                counts.check(self.capability)
                if counts.pages is None:
                    raise ContentError("Unable to verify pages")  # noqa: TRY003
                pages = (session.parse_page(page) for page in range(counts.pages))
                return session.finalize(pages)
            finally:
                session.close()
        counts = self.preflight(data)
        current_profile = self.profile()
        if profile is not None and profile != current_profile:
            raise ContentError("Processing request uses a different parser profile")  # noqa: TRY003
        limits = self.capability.limits
        parse = self.parse
        if parse is None:
            raise ValueError("Parser callback is unavailable")  # noqa: TRY003
        output = parse(data, limits)
        if output.coverage.unit in {"page", "slide"}:
            total = counts.pages if output.coverage.unit == "page" else counts.slides
            if total is not None and output.coverage.total != total:
                raise ContentError("Parser coverage disagrees with preflight count")  # noqa: TRY003
        if (
            limits.extracted_chars is not None
            and sum(len(block.text) for block in output.blocks) > limits.extracted_chars
        ):
            raise ContentError("Document exceeds the extracted character limit")  # noqa: TRY003
        return ParsedDocument(
            source_digest=hashlib.sha256(data).hexdigest(),
            format=self.capability.format,
            profile=current_profile,
            coverage=output.coverage,
            blocks=output.blocks,
        )


def build_parser_registry(adapters: Iterable[ParserAdapter]) -> dict[str, ParserAdapter]:
    registry = {}
    for adapter in adapters:
        for extension in adapter.capability.extensions:
            if extension in registry:
                raise ValueError(f"Duplicate parser extension: {extension}")  # noqa: TRY003
            registry[extension] = adapter
    return registry
