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

"""Find similar active Atomic Memories and compare exact revisions side by side."""

from __future__ import annotations

import asyncio
import difflib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import zip_longest
from typing import Any, Literal
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse

from powercontext.server.dashboard.api import DashboardAPI, ReadError, segment
from powercontext.server.dashboard.navigation import positive_revision
from powercontext.server.dashboard.preferences import presentation
from powercontext.server.dashboard.session import login_response

# Matches SearchAtomicMemoryRequest.query maxLength in openapi/powercontext.yaml.
MAX_SIMILAR_QUERY_LENGTH = 8_192
SIMILAR_SEARCH_LIMIT = 6
SIMILAR_DISPLAY_LIMIT = 5
SIMILAR_PREVIEW_CHARS = 240

# Keep dotted version numbers (e.g. 3.11, 1.20.4) intact as single tokens while splitting
# non-ASCII characters (including Chinese) individually so small edits stand out cleanly.
_TOKEN_RE = re.compile(r"\d+(?:\.\d+)+|[A-Za-z0-9_]+|[ \t]+|.", re.DOTALL)
_LINE_BREAK_RE = re.compile(r"\r\n|\n|\r")
_LINE_ENDING_LABELS = {
    "\r\n": "CRLF",
    "\n": "LF",
    "\r": "CR",
}
_HEADERS = {"Cache-Control": "no-store", "X-Dashboard-HTML": "1"}


@dataclass(frozen=True, slots=True)
class SimilarQuery:
    """Prepared search query derived from an active memory's selected revision."""

    text: str
    shortened: bool
    original_length: int
    used_length: int
    max_length: int


@dataclass(frozen=True, slots=True)
class DiffSegment:
    """One inline span within a side-by-side comparison line."""

    kind: Literal["same", "remove", "add"]
    text: str
    is_line_ending: bool = False


@dataclass(frozen=True, slots=True)
class DiffSide:
    """One side (left or right) of a side-by-side comparison row."""

    line_number: int | None
    marker: Literal["=", "-", "+", ""]
    kind: Literal["same", "remove", "add", "empty"]
    segments: tuple[DiffSegment, ...]


@dataclass(frozen=True, slots=True)
class DiffRow:
    """Aligned left and right lines in a side-by-side comparison."""

    left: DiffSide
    right: DiffSide
    changed: bool


@dataclass(frozen=True, slots=True)
class TextComparison:
    """Structured side-by-side comparison preserving punctuation, line breaks and CJK text."""

    identical: bool
    rows: tuple[DiffRow, ...]
    changed_lines: int
    added_lines: int
    removed_lines: int


def prepare_similar_query(text: str, *, max_length: int = MAX_SIMILAR_QUERY_LENGTH) -> SimilarQuery:
    """Clamp memory text to the text-search query length limit and report any shortening."""
    trimmed = text.strip()
    original_length = len(trimmed)
    if original_length <= max_length:
        return SimilarQuery(
            text=trimmed,
            shortened=False,
            original_length=original_length,
            used_length=original_length,
            max_length=max_length,
        )
    clamped = trimmed[:max_length].rstrip() or trimmed[:max_length]
    return SimilarQuery(
        text=clamped,
        shortened=True,
        original_length=original_length,
        used_length=len(clamped),
        max_length=max_length,
    )


def _preview_text(text: str, *, max_chars: int = SIMILAR_PREVIEW_CHARS) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[: max_chars - 1].rstrip() + "…", True


def _valid_active_hit(hit: object) -> tuple[str, int, str, str] | None:
    memory = hit.get("memory") if isinstance(hit, Mapping) else None
    if not isinstance(memory, Mapping) or memory.get("state") != "active":
        return None
    ref = memory.get("artifact")
    if not isinstance(ref, Mapping) or ref.get("family") not in (None, "atomic-memory"):
        return None
    hit_id = ref.get("artifact_id")
    hit_revision = ref.get("revision")
    text = memory.get("text")
    kind = memory.get("kind")
    if (
        not isinstance(hit_id, str)
        or not hit_id
        or not isinstance(hit_revision, int)
        or isinstance(hit_revision, bool)
        or hit_revision < 1
        or not isinstance(text, str)
        or not isinstance(kind, str)
    ):
        return None
    return hit_id, hit_revision, kind, text


def select_similar_hits(
    hits: Sequence[Mapping[str, Any]],
    *,
    exclude_artifact_id: str,
    limit: int = SIMILAR_DISPLAY_LIMIT,
) -> list[dict[str, Any]]:
    """Discard the starting artifact across revisions, deduplicate active hits, and cap to limit."""
    seen: set[str] = set()
    selected: list[dict[str, Any]] = []
    for hit in hits:
        parsed = _valid_active_hit(hit)
        if parsed is None:
            continue
        hit_id, hit_revision, kind, text = parsed
        if hit_id == exclude_artifact_id or hit_id in seen:
            continue
        seen.add(hit_id)
        preview, truncated = _preview_text(text)
        selected.append({
            "artifact_id": hit_id,
            "revision": hit_revision,
            "kind": kind,
            "text": text,
            "preview": preview,
            "truncated_preview": truncated,
        })
        if len(selected) >= limit:
            break
    return selected


def _split_lines_with_endings(text: str) -> list[tuple[str, str]]:
    if not text:
        return [("", "")]
    lines: list[tuple[str, str]] = []
    index = 0
    length = len(text)
    while index < length:
        match = _LINE_BREAK_RE.search(text, index)
        if match is None:
            lines.append((text[index:], ""))
            break
        lines.append((text[index : match.start()], match.group(0)))
        index = match.end()
    return lines


def _line_ending_segment(kind: Literal["remove", "add"], ending: str) -> DiffSegment | None:
    label = _LINE_ENDING_LABELS.get(ending)
    if label is None:
        return None
    return DiffSegment(kind, label, is_line_ending=True)


def _merge_segments(raw: list[DiffSegment]) -> tuple[DiffSegment, ...]:
    merged: list[DiffSegment] = []
    for segment_item in raw:
        if not segment_item.text:
            continue
        if (
            merged
            and merged[-1].kind == segment_item.kind
            and not merged[-1].is_line_ending
            and not segment_item.is_line_ending
        ):
            merged[-1] = DiffSegment(segment_item.kind, merged[-1].text + segment_item.text)
        else:
            merged.append(segment_item)
    return tuple(merged)


def _inline_diff(left_line: str, right_line: str) -> tuple[tuple[DiffSegment, ...], tuple[DiffSegment, ...]]:
    left_tokens = _TOKEN_RE.findall(left_line)
    right_tokens = _TOKEN_RE.findall(right_line)
    matcher = difflib.SequenceMatcher(None, left_tokens, right_tokens, autojunk=False)
    left_parts: list[DiffSegment] = []
    right_parts: list[DiffSegment] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            same_text = "".join(left_tokens[i1:i2])
            left_parts.append(DiffSegment("same", same_text))
            right_parts.append(DiffSegment("same", same_text))
        elif tag == "delete":
            left_parts.append(DiffSegment("remove", "".join(left_tokens[i1:i2])))
        elif tag == "insert":
            right_parts.append(DiffSegment("add", "".join(right_tokens[j1:j2])))
        elif tag == "replace":
            left_parts.append(DiffSegment("remove", "".join(left_tokens[i1:i2])))
            right_parts.append(DiffSegment("add", "".join(right_tokens[j1:j2])))
    return _merge_segments(left_parts), _merge_segments(right_parts)


def _diff_line_pair(
    left_line: tuple[str, str],
    right_line: tuple[str, str],
) -> tuple[tuple[DiffSegment, ...], tuple[DiffSegment, ...]]:
    left_content, left_eol = left_line
    right_content, right_eol = right_line
    if left_content == right_content:
        left_parts = [DiffSegment("same", left_content)] if left_content else []
        right_parts = [DiffSegment("same", right_content)] if right_content else []
    else:
        left_inline, right_inline = _inline_diff(left_content, right_content)
        left_parts = list(left_inline)
        right_parts = list(right_inline)
    if left_eol != right_eol:
        left_eol_seg = _line_ending_segment("remove", left_eol)
        if left_eol_seg is not None:
            left_parts.append(left_eol_seg)
        right_eol_seg = _line_ending_segment("add", right_eol)
        if right_eol_seg is not None:
            right_parts.append(right_eol_seg)
    return _merge_segments(left_parts), _merge_segments(right_parts)


def _removed_row(line_number: int, line: tuple[str, str]) -> DiffRow:
    text, ending = line
    parts: list[DiffSegment] = []
    if text:
        parts.append(DiffSegment("remove", text))
    elif ending:
        eol_seg = _line_ending_segment("remove", ending)
        if eol_seg is not None:
            parts.append(eol_seg)
    return DiffRow(
        left=DiffSide(line_number, "-", "remove", tuple(parts)),
        right=DiffSide(None, "", "empty", ()),
        changed=True,
    )


def _added_row(line_number: int, line: tuple[str, str]) -> DiffRow:
    text, ending = line
    parts: list[DiffSegment] = []
    if text:
        parts.append(DiffSegment("add", text))
    elif ending:
        eol_seg = _line_ending_segment("add", ending)
        if eol_seg is not None:
            parts.append(eol_seg)
    return DiffRow(
        left=DiffSide(None, "", "empty", ()),
        right=DiffSide(line_number, "+", "add", tuple(parts)),
        changed=True,
    )


def _changed_pair_row(
    left_line_number: int,
    left_line: tuple[str, str],
    right_line_number: int,
    right_line: tuple[str, str],
) -> DiffRow:
    left_segs, right_segs = _diff_line_pair(left_line, right_line)
    left_has_remove = any(seg.kind == "remove" for seg in left_segs)
    right_has_add = any(seg.kind == "add" for seg in right_segs)
    return DiffRow(
        left=DiffSide(
            left_line_number,
            "-" if left_has_remove else "=",
            "remove" if left_has_remove else "same",
            left_segs,
        ),
        right=DiffSide(
            right_line_number,
            "+" if right_has_add else "=",
            "add" if right_has_add else "same",
            right_segs,
        ),
        changed=True,
    )


def _replace_rows(
    left_slice: Sequence[tuple[str, str]],
    left_start: int,
    right_slice: Sequence[tuple[str, str]],
    right_start: int,
) -> tuple[list[DiffRow], int, int, int]:
    rows: list[DiffRow] = []
    changed = added = removed = 0
    for left_pair, right_pair in zip_longest(
        enumerate(left_slice, start=left_start),
        enumerate(right_slice, start=right_start),
    ):
        if left_pair is not None and right_pair is not None:
            lno, lline = left_pair
            rno, rline = right_pair
            changed += 1
            rows.append(_changed_pair_row(lno, lline, rno, rline))
        elif left_pair is not None:
            removed += 1
            rows.append(_removed_row(*left_pair))
        elif right_pair is not None:
            added += 1
            rows.append(_added_row(*right_pair))
    return rows, changed, added, removed


def diff_memory_texts(left_text: str, right_text: str) -> TextComparison:
    """Compute a line-aligned side-by-side diff with inline removal/addition spans."""
    identical = left_text == right_text
    left_lines = _split_lines_with_endings(left_text)
    right_lines = _split_lines_with_endings(right_text)
    left_contents = [content for content, _ in left_lines]
    right_contents = [content for content, _ in right_lines]
    matcher = difflib.SequenceMatcher(None, left_contents, right_contents, autojunk=False)
    rows: list[DiffRow] = []
    changed_lines = added_lines = removed_lines = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                left_line = left_lines[i1 + offset]
                right_line = right_lines[j1 + offset]
                if left_line[1] == right_line[1]:
                    text = left_line[0]
                    same = (DiffSegment("same", text),) if text else ()
                    rows.append(
                        DiffRow(
                            left=DiffSide(i1 + offset + 1, "=", "same", same),
                            right=DiffSide(j1 + offset + 1, "=", "same", same),
                            changed=False,
                        )
                    )
                else:
                    changed_lines += 1
                    rows.append(_changed_pair_row(i1 + offset + 1, left_line, j1 + offset + 1, right_line))
        elif tag == "delete":
            for offset, line in enumerate(left_lines[i1:i2]):
                removed_lines += 1
                rows.append(_removed_row(i1 + offset + 1, line))
        elif tag == "insert":
            for offset, line in enumerate(right_lines[j1:j2]):
                added_lines += 1
                rows.append(_added_row(j1 + offset + 1, line))
        elif tag == "replace":
            block_rows, changed, added, removed = _replace_rows(left_lines[i1:i2], i1 + 1, right_lines[j1:j2], j1 + 1)
            rows.extend(block_rows)
            changed_lines += changed
            added_lines += added
            removed_lines += removed

    return TextComparison(
        identical=identical,
        rows=tuple(rows),
        changed_lines=changed_lines,
        added_lines=added_lines,
        removed_lines=removed_lines,
    )


def _validate_scope(scope: str) -> None:
    if not scope.strip() or len(scope) > 256:
        raise ReadError(422, "invalid_request")


def _validate_artifact_id(artifact_id: str) -> None:
    if not 1 <= len(artifact_id) <= 128 or any(not 33 <= ord(char) <= 126 for char in artifact_id):
        raise ReadError(422, "invalid_request")


def _validate_compare_selection(
    scope: str,
    left_artifact: str,
    left_revision: str,
    right_artifact: str,
    right_revision: str,
) -> tuple[int, int]:
    _validate_scope(scope)
    _validate_artifact_id(left_artifact)
    _validate_artifact_id(right_artifact)
    left_rev = positive_revision(left_revision)
    right_rev = positive_revision(right_revision)
    if left_artifact == right_artifact:
        raise ReadError(422, "invalid_request")
    return left_rev, right_rev


def _note_detail_url(scope: str, artifact_id: str, revision: int, language: str) -> str:
    return (
        "/dashboard/notes?"
        + urlencode({"scope": scope, "artifact": artifact_id, "revision": revision, "lang": language})
        + "#note-reading"
    )


def _compare_url(
    scope: str,
    left_artifact: str,
    left_revision: int,
    right_artifact: str,
    right_revision: int,
    language: str,
) -> str:
    return "/dashboard/notes/compare?" + urlencode({
        "scope": scope,
        "left_artifact": left_artifact,
        "left_revision": left_revision,
        "right_artifact": right_artifact,
        "right_revision": right_revision,
        "lang": language,
    })


def _render_fragment(template_name: str, *, status_code: int = 200, **context: Any) -> HTMLResponse:
    from powercontext.server.dashboard.routes import ENV

    return HTMLResponse(
        ENV.get_template(template_name).render(**context),
        status_code=status_code,
        headers=_HEADERS,
    )


def _similar_response(
    ctx: Mapping[str, Any],
    *,
    scope: str,
    artifact_id: str,
    revision: int | str,
    status_code: int = 200,
    query_info: SimilarQuery | None = None,
    suggestions: list[dict[str, Any]] | None = None,
    error_kind: str | None = None,
    can_retry: bool = False,
    request_id: str | None = None,
) -> HTMLResponse:
    return _render_fragment(
        "components/memory-similar-results.html",
        status_code=status_code,
        **ctx,
        scope=scope,
        artifact_id=artifact_id,
        revision=revision,
        query_info=query_info,
        suggestions=[] if suggestions is None else suggestions,
        error_kind=error_kind,
        can_retry=can_retry,
        request_id=request_id,
    )


def _similar_read_error(
    request: Request,
    ctx: Mapping[str, Any],
    error: ReadError,
    *,
    scope: str,
    artifact_id: str,
    revision: int,
    query_info: SimilarQuery | None = None,
    not_found_kind: Literal["access_lost", "unavailable", "failed"] = "failed",
) -> HTMLResponse:
    if error.status == 401:
        return login_response(request=request)
    if error.status == 403:
        kind, retry = "access_lost", False
    elif error.status in {404, 410}:
        kind, retry = not_found_kind, not_found_kind == "failed"
    else:
        kind, retry = "failed", True
    return _similar_response(
        ctx,
        scope=scope,
        artifact_id=artifact_id,
        revision=revision,
        status_code=error.status,
        query_info=query_info,
        error_kind=kind,
        can_retry=retry,
        request_id=error.request_id,
    )


def _compare_response(
    ctx: Mapping[str, Any],
    *,
    scope: str,
    left_artifact: str,
    left_revision: int | str,
    right_artifact: str,
    right_revision: int | str,
    status_code: int = 200,
    left: dict[str, Any] | None = None,
    right: dict[str, Any] | None = None,
    diff: TextComparison | None = None,
    error_kind: str | None = None,
    missing_refs: list[dict[str, Any]] | None = None,
    retry_url: str | None = None,
    request_id: str | None = None,
) -> HTMLResponse:
    return _render_fragment(
        "components/memory-compare-panel.html",
        status_code=status_code,
        **ctx,
        scope=scope,
        left_artifact=left_artifact,
        left_revision=left_revision,
        right_artifact=right_artifact,
        right_revision=right_revision,
        left=left,
        right=right,
        diff=diff,
        error_kind=error_kind,
        missing_refs=[] if missing_refs is None else missing_refs,
        retry_url=retry_url,
        request_id=request_id,
    )


async def similar_memories(
    request: Request,
    *,
    scope: str,
    artifact: str,
    revision: str,
    max_query_length: int = MAX_SIMILAR_QUERY_LENGTH,
) -> HTMLResponse:
    """Run one explicit bounded text search in the current Scope for an active memory."""
    ctx = presentation(request)
    language = ctx["language"]
    try:
        _validate_scope(scope)
        _validate_artifact_id(artifact)
        selected_revision = positive_revision(revision)
    except ReadError as error:
        return _similar_response(
            ctx,
            scope=scope,
            artifact_id=artifact,
            revision=revision,
            status_code=error.status,
            error_kind="invalid",
            request_id=error.request_id,
        )

    api = DashboardAPI(request)
    try:
        try:
            await api.read(f"/v1/scopes/{segment(scope)}")
        except ReadError as error:
            return _similar_read_error(
                request,
                ctx,
                error,
                scope=scope,
                artifact_id=artifact,
                revision=selected_revision,
                not_found_kind="access_lost",
            )

        try:
            starting = await api.atomic_memory_get(scope, artifact, selected_revision)
        except ReadError as error:
            return _similar_read_error(
                request,
                ctx,
                error,
                scope=scope,
                artifact_id=artifact,
                revision=selected_revision,
                not_found_kind="unavailable",
            )

        if starting.get("state") != "active":
            return _similar_response(
                ctx,
                scope=scope,
                artifact_id=artifact,
                revision=selected_revision,
                status_code=409,
                error_kind="inactive",
            )

        raw_text = starting.get("text")
        query_info = prepare_similar_query(raw_text, max_length=max_query_length) if isinstance(raw_text, str) else None
        if query_info is None or not query_info.text:
            return _similar_response(
                ctx,
                scope=scope,
                artifact_id=artifact,
                revision=selected_revision,
                status_code=422,
                query_info=query_info,
                error_kind="invalid",
            )

        try:
            result = await api.read(
                "/v1/atomic-memory/search",
                {"scope_id": scope, "query": query_info.text, "mode": "text", "limit": SIMILAR_SEARCH_LIMIT},
            )
        except ReadError as error:
            return _similar_read_error(
                request,
                ctx,
                error,
                scope=scope,
                artifact_id=artifact,
                revision=selected_revision,
                query_info=query_info,
            )

        hits = result.get("hits") if isinstance(result, Mapping) else None
        if not isinstance(hits, Sequence) or isinstance(hits, (str, bytes)):
            return _similar_response(
                ctx,
                scope=scope,
                artifact_id=artifact,
                revision=selected_revision,
                status_code=503,
                query_info=query_info,
                error_kind="failed",
                can_retry=True,
            )

        suggestions = select_similar_hits(hits, exclude_artifact_id=artifact, limit=SIMILAR_DISPLAY_LIMIT)
        for item in suggestions:
            item["detail_url"] = _note_detail_url(scope, item["artifact_id"], item["revision"], language)
            item["compare_url"] = _compare_url(
                scope, artifact, selected_revision, item["artifact_id"], item["revision"], language
            )
        return _similar_response(
            ctx,
            scope=scope,
            artifact_id=artifact,
            revision=selected_revision,
            query_info=query_info,
            suggestions=suggestions,
        )
    finally:
        await api.client.aclose()


async def _read_exact_revision(
    api: DashboardAPI,
    scope: str,
    artifact_id: str,
    revision: int,
) -> tuple[dict[str, Any] | None, ReadError | None]:
    try:
        raw = await api.artifact_revision(scope, "atomic-memory", artifact_id, revision)
    except ReadError as error:
        return None, error
    record = api.artifact_record(raw)
    if (
        record.get("artifact_id") != artifact_id
        or record.get("revision") != revision
        or not isinstance(record.get("text"), str)
        or not isinstance(record.get("kind"), str)
    ):
        return None, ReadError(503, "invalid_response")
    return record, None


def _compare_pair_error(
    request: Request,
    ctx: Mapping[str, Any],
    *,
    scope: str,
    left_artifact: str,
    left_rev: int,
    right_artifact: str,
    right_rev: int,
    left_error: ReadError | None,
    right_error: ReadError | None,
    retry_url: str,
) -> HTMLResponse:
    errors = [err for err in (left_error, right_error) if err is not None]
    if any(err.status == 401 for err in errors):
        return login_response(request=request)
    if any(err.status == 403 for err in errors):
        first_403 = next(err for err in errors if err.status == 403)
        return _compare_response(
            ctx,
            scope=scope,
            left_artifact=left_artifact,
            left_revision=left_rev,
            right_artifact=right_artifact,
            right_revision=right_rev,
            status_code=403,
            error_kind="access_lost",
            request_id=first_403.request_id,
        )
    missing_refs: list[dict[str, Any]] = []
    if left_error is not None and left_error.status in {404, 410}:
        missing_refs.append({"artifact_id": left_artifact, "revision": left_rev})
    if right_error is not None and right_error.status in {404, 410}:
        missing_refs.append({"artifact_id": right_artifact, "revision": right_rev})
    if missing_refs:
        first_missing = left_error if (left_error and left_error.status in {404, 410}) else right_error
        return _compare_response(
            ctx,
            scope=scope,
            left_artifact=left_artifact,
            left_revision=left_rev,
            right_artifact=right_artifact,
            right_revision=right_rev,
            status_code=404,
            error_kind="unavailable",
            missing_refs=missing_refs,
            request_id=None if first_missing is None else first_missing.request_id,
        )
    first_err = errors[0] if errors else ReadError(503, "service_unavailable")
    return _compare_response(
        ctx,
        scope=scope,
        left_artifact=left_artifact,
        left_revision=left_rev,
        right_artifact=right_artifact,
        right_revision=right_rev,
        status_code=first_err.status,
        error_kind="failed",
        retry_url=retry_url,
        request_id=first_err.request_id,
    )


async def compare_memories(
    request: Request,
    *,
    scope: str,
    left_artifact: str,
    left_revision: str,
    right_artifact: str,
    right_revision: str,
) -> HTMLResponse:
    """Compare two distinct Atomic Memory exact revisions side by side within one Scope."""
    ctx = presentation(request)
    language = ctx["language"]
    try:
        left_rev, right_rev = _validate_compare_selection(
            scope, left_artifact, left_revision, right_artifact, right_revision
        )
    except ReadError as error:
        return _compare_response(
            ctx,
            scope=scope,
            left_artifact=left_artifact,
            left_revision=left_revision,
            right_artifact=right_artifact,
            right_revision=right_revision,
            status_code=error.status,
            error_kind="invalid",
            request_id=error.request_id,
        )

    retry_url = _compare_url(scope, left_artifact, left_rev, right_artifact, right_rev, language)
    api = DashboardAPI(request)
    try:
        try:
            await api.read(f"/v1/scopes/{segment(scope)}")
        except ReadError as error:
            if error.status == 401:
                return login_response(request=request)
            kind = "access_lost" if error.status in {403, 404} else "failed"
            return _compare_response(
                ctx,
                scope=scope,
                left_artifact=left_artifact,
                left_revision=left_rev,
                right_artifact=right_artifact,
                right_revision=right_rev,
                status_code=error.status,
                error_kind=kind,
                retry_url=retry_url if kind == "failed" else None,
                request_id=error.request_id,
            )

        (left_record, left_error), (right_record, right_error) = await asyncio.gather(
            _read_exact_revision(api, scope, left_artifact, left_rev),
            _read_exact_revision(api, scope, right_artifact, right_rev),
        )
        if left_error is not None or right_error is not None or left_record is None or right_record is None:
            return _compare_pair_error(
                request,
                ctx,
                scope=scope,
                left_artifact=left_artifact,
                left_rev=left_rev,
                right_artifact=right_artifact,
                right_rev=right_rev,
                left_error=left_error,
                right_error=right_error,
                retry_url=retry_url,
            )

        left_view = {
            "artifact_id": left_record["artifact_id"],
            "revision": left_record["revision"],
            "kind": left_record["kind"],
            "text": left_record["text"],
            "detail_url": _note_detail_url(scope, left_record["artifact_id"], left_record["revision"], language),
        }
        right_view = {
            "artifact_id": right_record["artifact_id"],
            "revision": right_record["revision"],
            "kind": right_record["kind"],
            "text": right_record["text"],
            "detail_url": _note_detail_url(scope, right_record["artifact_id"], right_record["revision"], language),
        }
        return _compare_response(
            ctx,
            scope=scope,
            left_artifact=left_artifact,
            left_revision=left_rev,
            right_artifact=right_artifact,
            right_revision=right_rev,
            left=left_view,
            right=right_view,
            diff=diff_memory_texts(left_view["text"], right_view["text"]),
            retry_url=retry_url,
        )
    finally:
        await api.client.aclose()
