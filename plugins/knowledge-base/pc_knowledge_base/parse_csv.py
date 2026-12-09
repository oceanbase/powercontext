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

"""Bounded parsing for UTF-8 comma-separated records."""

import csv
import io
from hashlib import sha256

from .parser_contract import (
    ContentError,
    Coverage,
    FormatCapability,
    ParsedBlock,
    ParserAdapter,
    ParserOutput,
    ParserProfile,
    RecordLocator,
    ResourceLimits,
    Span,
)

CSV_LIMITS = ResourceLimits(
    input_bytes=10_000_000,
    rows=50_000,
    columns=256,
    cells=100_000,
    extracted_chars=2_000_000,
)


def csv_profile() -> ParserProfile:
    return ParserProfile(
        parser="csv",
        version="1",
        config_digest=sha256(
            b'encoding=utf-8-sig;delimiter=,;quotechar=";'
            b"doublequote=true;strict=true;keep-first-record=true;skip-whitespace-only-fields=true"
        ).hexdigest(),
    )


def _check_limit(count: int, limit: int | None, unit: str) -> None:
    if limit is not None and count > limit:
        raise ContentError(f"CSV exceeds {limit} {unit}")  # noqa: TRY003


def parse_csv(data: bytes, limits: ResourceLimits) -> ParserOutput:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ContentError("CSV must be valid UTF-8") from exc  # noqa: TRY003

    reader = csv.reader(io.StringIO(text, newline=""), delimiter=",", quotechar='"', doublequote=True, strict=True)
    blocks = []
    column_spans: list[Span] = []
    record_count = cell_count = char_count = 0
    try:
        for row_index, row in enumerate(reader):
            record_count = row_index + 1
            cell_count += len(row)
            _check_limit(record_count, limits.rows, "records")
            _check_limit(len(row), limits.columns, "columns per record")
            _check_limit(cell_count, limits.cells, "cells")
            row_span = Span(start=row_index, end=record_count)
            if len(row) > len(column_spans):
                column_spans.extend(Span(start=index, end=index + 1) for index in range(len(column_spans), len(row)))
            for column_index, value in enumerate(row):
                if not value.strip():
                    continue
                char_count += len(value)
                _check_limit(char_count, limits.extracted_chars, "extracted characters")
                blocks.append(
                    ParsedBlock(
                        text=value,
                        locator=RecordLocator(
                            rows=row_span,
                            columns=column_spans[column_index],
                        ),
                    )
                )
    except csv.Error as exc:
        raise ContentError(f"CSV could not be parsed at physical line {reader.line_num}") from exc  # noqa: TRY003

    if not blocks:
        raise ContentError("CSV must contain non-whitespace content")  # noqa: TRY003

    return ParserOutput(
        blocks=tuple(blocks),
        coverage=Coverage(unit="record", covered=record_count, total=record_count),
    )


CSV_ADAPTER = ParserAdapter(
    capability=FormatCapability(format="csv", extensions=(".csv",), limits=CSV_LIMITS),
    profile=csv_profile,
    parse=parse_csv,
)
