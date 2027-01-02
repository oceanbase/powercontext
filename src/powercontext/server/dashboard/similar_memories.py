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

"""Read-only text search for similar Atomic Memories and exact-revision side-by-side comparison."""

from __future__ import annotations

import difflib
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import JSONResponse

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.navigation import positive_revision

MAX_QUERY_CHARS = 8192
SEARCH_LIMIT = 6
MAX_SUGGESTIONS = 5
PREVIEW_CHARS = 240


def prepare_query(text: str) -> tuple[str, bool]:
    """Bound search text to the API limit and report visibly if shortened."""
    if len(text) > MAX_QUERY_CHARS:
        return text[:MAX_QUERY_CHARS], True
    return text, False


def filter_suggestions(
    hits: list[dict[str, Any]],
    *,
    scope: str,
    self_artifact_id: str,
    self_revision: int,
    lang: str,
) -> list[dict[str, Any]]:
    """Exclude self across all revisions, keep active entries, dedupe by artifact ID, cap at 5."""
    seen: set[str] = set()
    suggestions: list[dict[str, Any]] = []
    safe_lang = lang if lang in {"en", "zh"} else "en"
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        memory = hit.get("memory")
        if not isinstance(memory, dict):
            continue
        if memory.get("state") != "active":
            continue
        artifact = memory.get("artifact")
        if not isinstance(artifact, dict):
            continue
        artifact_id = str(artifact.get("artifact_id") or "")
        revision = artifact.get("revision")
        if not artifact_id or type(revision) is not int or revision < 1:
            continue
        if artifact_id == self_artifact_id or artifact_id in seen:
            continue
        seen.add(artifact_id)
        text = str(memory.get("text") or "")
        preview = text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS] + "…"
        detail_url = (
            "/dashboard/notes?"
            + urlencode({
                "scope": scope,
                "artifact": artifact_id,
                "revision": str(revision),
                "lang": safe_lang,
            })
            + "#note-reading"
        )
        suggestions.append({
            "artifact_id": artifact_id,
            "revision": revision,
            "kind": str(memory.get("kind") or ""),
            "text_preview": preview,
            "detail_url": detail_url,
            "self_revision": self_revision,
        })
        if len(suggestions) >= MAX_SUGGESTIONS:
            break
    return suggestions


def _diff_row(line: str, marker: str, status: str) -> dict[str, str]:
    # A keepends=True line is nonempty, even when its only content is a line break.
    body = line.splitlines()[0]
    row = {
        "marker": marker,
        "status": status,
        "left": "" if marker == "+" else body,
        "right": "" if marker == "-" else body,
    }
    if marker != "=":
        ending = line[len(body) :]
        labels = {"": "EOF", "\r\n": "CRLF", "\n": "LF", "\r": "CR"}
        row["ending"] = labels[ending] if ending in labels else f"U+{ord(ending):04X}"
    return row


def _append_diff_opcode(
    rows: list[dict[str, str]],
    tag: str,
    left_slice: list[str],
    right_slice: list[str],
) -> None:
    if tag == "equal":
        rows.extend(_diff_row(line, "=", "same") for line in left_slice)
        return
    if tag in {"delete", "replace"}:
        rows.extend(_diff_row(line, "-", "removed") for line in left_slice)
    if tag in {"insert", "replace"}:
        rows.extend(_diff_row(line, "+", "added") for line in right_slice)


def compute_line_diff(left_text: str, right_text: str) -> dict[str, Any]:
    """Build accessible non-color line-by-line diff rows preserving exact text and line breaks."""
    if left_text == right_text:
        return {
            "identical": True,
            "rows": [{"marker": "=", "status": "same", "left": line, "right": line} for line in left_text.splitlines()],
        }
    left_lines = left_text.splitlines(keepends=True)
    right_lines = right_text.splitlines(keepends=True)
    matcher = difflib.SequenceMatcher(a=left_lines, b=right_lines, autojunk=False)
    rows: list[dict[str, str]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        _append_diff_opcode(rows, tag, left_lines[i1:i2], right_lines[j1:j2])
    return {"identical": False, "rows": rows}


async def _run_text_search(
    api: DashboardAPI, scope: str, query_text: str
) -> tuple[list[Any] | None, JSONResponse | None]:
    headers = {"Cache-Control": "no-store"}
    try:
        response = await api.send(
            "POST",
            "/v1/atomic-memory/search",
            {"scope_id": scope, "query": query_text, "mode": "text", "limit": SEARCH_LIMIT},
        )
    except ReadError as error:
        if error.status in {401, 403}:
            return None, JSONResponse({"outcome": "denied"}, status_code=error.status, headers=headers)
        return None, JSONResponse({"outcome": "error"}, status_code=503, headers=headers)
    if response.status_code in {401, 403}:
        return None, JSONResponse({"outcome": "denied"}, status_code=response.status_code, headers=headers)
    if response.status_code != 200:
        return None, JSONResponse({"outcome": "error"}, status_code=502, headers=headers)
    try:
        raw_hits = response.json().get("hits")
    except (ValueError, AttributeError):
        return None, JSONResponse({"outcome": "error"}, status_code=502, headers=headers)
    if not isinstance(raw_hits, list):
        return None, JSONResponse({"outcome": "error"}, status_code=502, headers=headers)
    return raw_hits, None


async def search_similar_memories(api: DashboardAPI, request: Request) -> JSONResponse:
    """Run one bounded text search (no embeddings) for an active Atomic Memory."""
    headers = {"Cache-Control": "no-store"}
    scope = request.query_params.get("scope") or ""
    artifact_id = request.query_params.get("artifact") or ""
    revision_raw = request.query_params.get("revision") or ""
    lang = request.query_params.get("lang") or "en"
    if not scope or not artifact_id or not revision_raw:
        return JSONResponse({"outcome": "invalid"}, status_code=422, headers=headers)
    try:
        revision = positive_revision(revision_raw)
    except ReadError:
        return JSONResponse({"outcome": "invalid"}, status_code=422, headers=headers)

    try:
        source = await api.atomic_memory_get(scope, artifact_id, revision)
    except ReadError as error:
        if error.status in {401, 403}:
            return JSONResponse({"outcome": "denied"}, status_code=error.status, headers=headers)
        if error.status == 404:
            return JSONResponse({"outcome": "unavailable"}, status_code=404, headers=headers)
        return JSONResponse({"outcome": "error"}, status_code=502, headers=headers)

    if source.get("state") != "active":
        return JSONResponse({"outcome": "inactive"}, status_code=422, headers=headers)

    query_text, truncated = prepare_query(str(source.get("text") or ""))
    if not query_text.strip():
        return JSONResponse(
            {"outcome": "empty", "query_truncated": truncated, "suggestions": []},
            status_code=200,
            headers=headers,
        )

    raw_hits, error_response = await _run_text_search(api, scope, query_text)
    if error_response is not None or raw_hits is None:
        return error_response or JSONResponse({"outcome": "error"}, status_code=502, headers=headers)

    suggestions = filter_suggestions(
        raw_hits,
        scope=scope,
        self_artifact_id=artifact_id,
        self_revision=revision,
        lang=lang,
    )
    return JSONResponse(
        {
            "outcome": "ok" if suggestions else "empty",
            "query_truncated": truncated,
            "suggestions": suggestions,
        },
        status_code=200,
        headers=headers,
    )


async def compare_memory_revisions(api: DashboardAPI, request: Request) -> JSONResponse:
    """Read two exact revisions inside the same Scope and return an accessible side-by-side diff."""
    headers = {"Cache-Control": "no-store"}
    scope = request.query_params.get("scope") or ""
    left_id = request.query_params.get("left_artifact") or ""
    left_rev_raw = request.query_params.get("left_revision") or ""
    right_id = request.query_params.get("right_artifact") or ""
    right_rev_raw = request.query_params.get("right_revision") or ""
    if not scope or not left_id or not right_id or not left_rev_raw or not right_rev_raw:
        return JSONResponse({"outcome": "invalid"}, status_code=422, headers=headers)
    if left_id == right_id:
        return JSONResponse({"outcome": "same_artifact"}, status_code=422, headers=headers)
    try:
        left_rev = positive_revision(left_rev_raw)
        right_rev = positive_revision(right_rev_raw)
    except ReadError:
        return JSONResponse({"outcome": "invalid"}, status_code=422, headers=headers)

    try:
        left = await api.atomic_memory_get(scope, left_id, left_rev)
        right = await api.atomic_memory_get(scope, right_id, right_rev)
    except ReadError as error:
        if error.status in {401, 403}:
            return JSONResponse({"outcome": "denied"}, status_code=error.status, headers=headers)
        if error.status == 404:
            return JSONResponse({"outcome": "unavailable"}, status_code=404, headers=headers)
        return JSONResponse({"outcome": "error"}, status_code=502, headers=headers)

    left_text = str(left.get("text") or "")
    right_text = str(right.get("text") or "")
    diff = compute_line_diff(left_text, right_text)
    return JSONResponse(
        {
            "outcome": "ok",
            "left": {
                "artifact_id": str(left["artifact_id"]),
                "revision": int(left["revision"]),
                "kind": str(left.get("kind") or ""),
                "text": left_text,
            },
            "right": {
                "artifact_id": str(right["artifact_id"]),
                "revision": int(right["revision"]),
                "kind": str(right.get("kind") or ""),
                "text": right_text,
            },
            "identical": diff["identical"],
            "rows": diff["rows"],
        },
        status_code=200,
        headers=headers,
    )
