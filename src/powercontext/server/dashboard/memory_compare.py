# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Read-only similar-memory search and side-by-side text comparison for the Dashboard."""

from __future__ import annotations

import asyncio
import difflib
import re
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import JSONResponse

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.navigation import positive_revision
from powercontext.server.dashboard.preferences import presentation

# Matches SearchAtomicMemoryRequest.query maxLength in openapi/powercontext.yaml.
SIMILAR_QUERY_MAX_LENGTH = 8192
SIMILAR_SEARCH_LIMIT = 6
SIMILAR_DISPLAY_LIMIT = 5
CANDIDATE_PREVIEW_MAX_CHARS = 240
_LINE_DIFF_CELL_BUDGET = 65_536
_INLINE_DIFF_TOTAL_BUDGET = 16_384

_TOKEN_RE = re.compile(r"\d+(?:\.\d+)+|[A-Za-z0-9_]+|\s+|.", re.DOTALL)
_NO_STORE = {"Cache-Control": "no-store"}


def _error_json(status: int, code: str, *, extra: dict[str, Any] | None = None) -> JSONResponse:
    error: dict[str, Any] = {"code": code, "status": status}
    if extra:
        error.update(extra)
    return JSONResponse({"error": error}, status_code=status, headers=_NO_STORE)


def _validate_scope(scope: str | None) -> str:
    if not scope or not scope.strip() or len(scope) > 256 or any(ord(char) < 32 or ord(char) == 127 for char in scope):
        raise ReadError(422, "invalid_request")
    return scope


def _validate_artifact(artifact: str | None) -> str:
    if not artifact or not 1 <= len(artifact) <= 128 or any(not 33 <= ord(char) <= 126 for char in artifact):
        raise ReadError(422, "invalid_request")
    return artifact


def _validate_period(period: str | None) -> str:
    return period if period in {"today", "7d", "30d"} else "7d"


def prepare_search_query(text: str, *, max_length: int | None = None) -> tuple[str, bool]:
    """Prepare a bounded text-search query from an Atomic Memory body."""

    limit = SIMILAR_QUERY_MAX_LENGTH if max_length is None else max_length
    normalized = text.strip()
    if not normalized:
        return "", False
    if len(normalized) <= limit:
        return normalized, False
    shortened = normalized[:limit].rstrip() or normalized[:limit]
    return shortened, True


def filter_similar_candidates(
    hits: list[dict[str, Any]],
    *,
    source_artifact_id: str,
    scope: str,
    language: str,
    period: str,
    labels: dict[str, str],
) -> list[dict[str, Any]]:
    """Keep up to five active, distinct-artifact matches in the current Scope in returned order."""

    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        memory = hit.get("memory")
        if not isinstance(memory, dict):
            continue
        if memory.get("state") != "active":
            continue
        hit_scope = memory.get("scope_id")
        if hit_scope is not None and hit_scope != scope:
            continue
        ref = memory.get("artifact")
        if not isinstance(ref, dict) or ref.get("family") != "atomic-memory":
            continue
        artifact_id = ref.get("artifact_id")
        revision = ref.get("revision")
        if (
            not isinstance(artifact_id, str)
            or not artifact_id
            or artifact_id == source_artifact_id
            or artifact_id in seen
            or not isinstance(revision, int)
            or isinstance(revision, bool)
            or revision < 1
        ):
            continue
        seen.add(artifact_id)
        full_text = str(memory.get("text") or "")
        preview = (
            full_text[:CANDIDATE_PREVIEW_MAX_CHARS].rstrip()
            if len(full_text) > CANDIDATE_PREVIEW_MAX_CHARS
            else full_text
        )
        kind = str(memory.get("kind") or "")
        candidates.append({
            "artifact_id": artifact_id,
            "revision": revision,
            "kind": kind,
            "kind_label": labels.get(kind, kind),
            "preview": preview,
            "preview_truncated": len(full_text) > CANDIDATE_PREVIEW_MAX_CHARS,
            "href": "/dashboard/notes?"
            + urlencode({
                "scope": scope,
                "artifact": artifact_id,
                "revision": revision,
                "lang": language,
                "period": period,
            }),
        })
        if len(candidates) >= SIMILAR_DISPLAY_LIMIT:
            break
    return candidates


def _merge_segments(segments: list[dict[str, str]]) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    for seg in segments:
        if not seg["text"]:
            continue
        if merged and merged[-1]["kind"] == seg["kind"]:
            merged[-1]["text"] += seg["text"]
        else:
            merged.append({"kind": seg["kind"], "text": seg["text"]})
    return merged or [{"kind": "equal", "text": ""}]


def _trim_common_affixes(left: list[str], right: list[str]) -> tuple[int, int]:
    """Return identical leading and trailing element counts in O(N)."""

    limit = min(len(left), len(right))
    prefix = 0
    while prefix < limit and left[prefix] == right[prefix]:
        prefix += 1
    remaining = limit - prefix
    suffix = 0
    while suffix < remaining and left[len(left) - 1 - suffix] == right[len(right) - 1 - suffix]:
        suffix += 1
    return prefix, suffix


def _diff_inline(
    left_line: str, right_line: str, inline_budget: list[int]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    left_tokens = _TOKEN_RE.findall(left_line)
    right_tokens = _TOKEN_RE.findall(right_line)
    prefix, suffix = _trim_common_affixes(left_tokens, right_tokens)
    left_end = len(left_tokens) - suffix
    right_end = len(right_tokens) - suffix
    left_mid = left_tokens[prefix:left_end]
    right_mid = right_tokens[prefix:right_end]

    left_segments: list[dict[str, str]] = []
    right_segments: list[dict[str, str]] = []
    if prefix:
        shared_prefix = "".join(left_tokens[:prefix])
        left_segments.append({"kind": "equal", "text": shared_prefix})
        right_segments.append({"kind": "equal", "text": shared_prefix})

    cells = len(left_mid) * len(right_mid)
    if cells > inline_budget[0]:
        if left_mid:
            left_segments.append({"kind": "remove", "text": "".join(left_mid)})
        if right_mid:
            right_segments.append({"kind": "add", "text": "".join(right_mid)})
    elif left_mid or right_mid:
        inline_budget[0] -= cells
        _append_inline_opcodes(left_mid, right_mid, left_segments, right_segments)

    if suffix:
        shared_suffix = "".join(left_tokens[left_end:])
        left_segments.append({"kind": "equal", "text": shared_suffix})
        right_segments.append({"kind": "equal", "text": shared_suffix})
    return _merge_segments(left_segments), _merge_segments(right_segments)


def _append_inline_opcodes(
    left_mid: list[str],
    right_mid: list[str],
    left_segments: list[dict[str, str]],
    right_segments: list[dict[str, str]],
) -> None:
    matcher = difflib.SequenceMatcher(None, left_mid, right_mid, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            shared = "".join(left_mid[i1:i2])
            left_segments.append({"kind": "equal", "text": shared})
            right_segments.append({"kind": "equal", "text": shared})
        elif tag == "delete":
            left_segments.append({"kind": "remove", "text": "".join(left_mid[i1:i2])})
        elif tag == "insert":
            right_segments.append({"kind": "add", "text": "".join(right_mid[j1:j2])})
        elif tag == "replace":
            left_segments.append({"kind": "remove", "text": "".join(left_mid[i1:i2])})
            right_segments.append({"kind": "add", "text": "".join(right_mid[j1:j2])})


def _line_cell(line_number: int, marker: str, kind: str, text: str) -> dict[str, Any]:
    return {
        "line": line_number,
        "marker": marker,
        "kind": kind,
        "segments": [{"kind": kind, "text": text}],
    }


def _equal_rows(
    left_lines: list[str], right_lines: list[str], left_start: int, right_start: int, count: int
) -> list[dict[str, Any]]:
    return [
        {
            "left": _line_cell(left_start + offset + 1, " ", "equal", left_lines[left_start + offset]),
            "right": _line_cell(right_start + offset + 1, " ", "equal", right_lines[right_start + offset]),
        }
        for offset in range(count)
    ]


def _replace_rows(
    left_lines: list[str],
    right_lines: list[str],
    i1: int,
    i2: int,
    j1: int,
    j2: int,
    inline_budget: list[int],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for offset in range(max(i2 - i1, j2 - j1)):
        li, rj = i1 + offset, j1 + offset
        if li < i2 and rj < j2:
            if left_lines[li] == right_lines[rj]:
                rows.append({
                    "left": _line_cell(li + 1, " ", "equal", left_lines[li]),
                    "right": _line_cell(rj + 1, " ", "equal", right_lines[rj]),
                })
            else:
                left_segs, right_segs = _diff_inline(left_lines[li], right_lines[rj], inline_budget)
                rows.append({
                    "left": {"line": li + 1, "marker": "-", "kind": "change", "segments": left_segs},
                    "right": {"line": rj + 1, "marker": "+", "kind": "change", "segments": right_segs},
                })
        elif li < i2:
            rows.append({"left": _line_cell(li + 1, "-", "remove", left_lines[li]), "right": None})
        else:
            rows.append({"left": None, "right": _line_cell(rj + 1, "+", "add", right_lines[rj])})
    return rows


def _append_middle_line_rows(
    rows: list[dict[str, Any]],
    left_lines: list[str],
    right_lines: list[str],
    prefix: int,
    left_end: int,
    right_end: int,
) -> None:
    left_mid = left_lines[prefix:left_end]
    right_mid = right_lines[prefix:right_end]
    if not left_mid and not right_mid:
        return
    if len(left_mid) * len(right_mid) > _LINE_DIFF_CELL_BUDGET:
        rows.extend(_replace_rows(left_lines, right_lines, prefix, left_end, prefix, right_end, [0]))
        return
    inline_budget = [_INLINE_DIFF_TOTAL_BUDGET]
    matcher = difflib.SequenceMatcher(None, left_mid, right_mid, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        li1, li2, rj1, rj2 = prefix + i1, prefix + i2, prefix + j1, prefix + j2
        if tag == "equal":
            rows.extend(_equal_rows(left_lines, right_lines, li1, rj1, i2 - i1))
        elif tag == "delete":
            rows.extend(
                {"left": _line_cell(li + 1, "-", "remove", left_lines[li]), "right": None} for li in range(li1, li2)
            )
        elif tag == "insert":
            rows.extend(
                {"left": None, "right": _line_cell(rj + 1, "+", "add", right_lines[rj])} for rj in range(rj1, rj2)
            )
        elif tag == "replace":
            rows.extend(_replace_rows(left_lines, right_lines, li1, li2, rj1, rj2, inline_budget))


def build_side_by_side_diff(left_text: str, right_text: str) -> list[dict[str, Any]]:
    """Produce aligned side-by-side rows preserving line breaks, version numbers, punctuation, and Unicode."""

    left_lines = left_text.split("\n")
    right_lines = right_text.split("\n")
    prefix, suffix = _trim_common_affixes(left_lines, right_lines)
    left_end = len(left_lines) - suffix
    right_end = len(right_lines) - suffix
    rows = _equal_rows(left_lines, right_lines, 0, 0, prefix)
    _append_middle_line_rows(rows, left_lines, right_lines, prefix, left_end, right_end)
    if suffix:
        rows.extend(_equal_rows(left_lines, right_lines, left_end, right_end, suffix))
    return rows


async def search_similar_memories(request: Request) -> JSONResponse:
    """Run one bounded text-mode search in the current Scope for an active Atomic Memory."""

    query_params = request.query_params
    if len(query_params) != len(query_params.multi_items()):
        return _error_json(422, "invalid_request")
    try:
        scope = _validate_scope(query_params.get("scope"))
        artifact = _validate_artifact(query_params.get("artifact"))
        revision = positive_revision(query_params.get("revision"))
    except ReadError as error:
        return _error_json(error.status, error.code)

    period = _validate_period(query_params.get("period"))
    ctx = presentation(request)
    api = DashboardAPI(request)
    try:
        source = await api.atomic_memory_get(scope, artifact, revision)
        if source.get("state") != "active":
            return _error_json(409, "memory_not_active")
        query_text, truncated = prepare_search_query(str(source.get("text") or ""))
        if not query_text:
            candidates: list[dict[str, Any]] = []
        else:
            result = await api.read(
                "/v1/atomic-memory/search",
                {
                    "scope_id": scope,
                    "query": query_text,
                    "mode": "text",
                    "limit": SIMILAR_SEARCH_LIMIT,
                },
            )
            candidates = filter_similar_candidates(
                result.get("hits", []),
                source_artifact_id=artifact,
                scope=scope,
                language=ctx["language"],
                period=period,
                labels=ctx["t"],
            )
        source_kind = str(source.get("kind") or "")
        return JSONResponse(
            {
                "scope": scope,
                "source": {
                    "artifact_id": artifact,
                    "revision": revision,
                    "kind": source_kind,
                    "kind_label": ctx["t"].get(source_kind, source_kind),
                },
                "query_truncated": truncated,
                "query_limit": SIMILAR_QUERY_MAX_LENGTH,
                "candidates": candidates,
            },
            headers=_NO_STORE,
        )
    except ReadError as error:
        return _error_json(
            error.status,
            error.code,
            extra={"request_id": error.request_id} if error.request_id else None,
        )
    finally:
        await api.client.aclose()


def _resolve_compare_reads(
    left_res: dict[str, Any] | BaseException,
    right_res: dict[str, Any] | BaseException,
) -> tuple[dict[str, Any], dict[str, Any]] | JSONResponse:
    errors: list[tuple[str, ReadError]] = []
    for side, value in (("left", left_res), ("right", right_res)):
        if isinstance(value, BaseException):
            if not isinstance(value, Exception):
                raise value
            errors.append((side, value if isinstance(value, ReadError) else ReadError.from_exception(value)))
    if not errors and isinstance(left_res, dict) and isinstance(right_res, dict):
        return left_res, right_res
    for status in (401, 403):
        for _, error in errors:
            if error.status == status:
                return _error_json(
                    error.status,
                    error.code,
                    extra={"request_id": error.request_id} if error.request_id else None,
                )
    missing = [side for side, error in errors if error.status == 404]
    if missing:
        return _error_json(404, "revision_unavailable", extra={"missing": missing})
    first = errors[0][1]
    return _error_json(
        first.status,
        first.code,
        extra={"request_id": first.request_id} if first.request_id else None,
    )


async def compare_memories(request: Request) -> JSONResponse:
    """Compare the exact selected revisions of two distinct Atomic Memories in the current Scope."""

    query_params = request.query_params
    if len(query_params) != len(query_params.multi_items()):
        return _error_json(422, "invalid_request")
    try:
        scope = _validate_scope(query_params.get("scope"))
        left_artifact = _validate_artifact(query_params.get("left_artifact"))
        left_revision = positive_revision(query_params.get("left_revision"))
        right_artifact = _validate_artifact(query_params.get("right_artifact"))
        right_revision = positive_revision(query_params.get("right_revision"))
    except ReadError as error:
        return _error_json(error.status, error.code)
    if left_artifact == right_artifact:
        return _error_json(422, "same_memory")

    ctx = presentation(request)
    api = DashboardAPI(request)
    try:
        left_res, right_res = await asyncio.gather(
            api.artifact_revision(scope, "atomic-memory", left_artifact, left_revision),
            api.artifact_revision(scope, "atomic-memory", right_artifact, right_revision),
            return_exceptions=True,
        )
    finally:
        await api.client.aclose()

    resolved = _resolve_compare_reads(left_res, right_res)
    if isinstance(resolved, JSONResponse):
        return resolved
    left_raw, right_raw = resolved
    if (
        left_raw.get("artifact_id") != left_artifact
        or left_raw.get("revision") != left_revision
        or right_raw.get("artifact_id") != right_artifact
        or right_raw.get("revision") != right_revision
    ):
        return _error_json(404, "revision_unavailable")

    left_content = left_raw["content"]
    right_content = right_raw["content"]
    left_kind = str(left_content.get("kind") or "")
    right_kind = str(right_content.get("kind") or "")
    left_text = str(left_content.get("text") or "")
    right_text = str(right_content.get("text") or "")

    return JSONResponse(
        {
            "scope": scope,
            "identical": left_text == right_text,
            "left": {
                "artifact_id": left_artifact,
                "revision": left_revision,
                "kind": left_kind,
                "kind_label": ctx["t"].get(left_kind, left_kind),
                "text": left_text,
            },
            "right": {
                "artifact_id": right_artifact,
                "revision": right_revision,
                "kind": right_kind,
                "kind_label": ctx["t"].get(right_kind, right_kind),
                "text": right_text,
            },
            "rows": build_side_by_side_diff(left_text, right_text),
        },
        headers=_NO_STORE,
    )
