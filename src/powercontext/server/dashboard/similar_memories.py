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

"""Suggest related memories through one text search and compare two exact revisions."""

from __future__ import annotations

import asyncio
import difflib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse
from typing_extensions import override

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.navigation import positive_revision
from powercontext.server.dashboard.preferences import presentation

SEARCH_LIMIT = 6
MAX_CANDIDATES = 5
SEARCH_QUERY_MAX_CHARS = 8192  # SearchAtomicMemoryRequest.query.maxLength
PREVIEW_CHARS = 280
DIFF_MATCH_BUDGET = 2_000_000

_TOKEN = re.compile(
    r"[vV]?\d+(?:\.\d+)+(?:[-+][0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?"
    r"|[A-Za-z0-9_]+"
    r"|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af\U00020000-\U0002fa1f]"
    r"|[ \t]+"
    r"|.",
    re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class PreparedQuery:
    query: str
    original_chars: int
    used_chars: int
    shortened: bool


@dataclass(frozen=True, slots=True)
class DiffSegment:
    kind: Literal["same", "remove", "add"]
    text: str


@dataclass(frozen=True, slots=True)
class DiffRow:
    kind: Literal["same", "remove", "add", "change"]
    left_lineno: int | None
    right_lineno: int | None
    left: tuple[DiffSegment, ...]
    right: tuple[DiffSegment, ...]


@dataclass(frozen=True, slots=True)
class SideBySideDiff:
    identical: bool
    line_endings_only: bool
    rows: tuple[DiffRow, ...]


def prepare_search_query(text: str, limit: int = SEARCH_QUERY_MAX_CHARS) -> PreparedQuery:
    raw = text.strip()
    if len(raw) <= limit:
        return PreparedQuery(raw, len(raw), len(raw), shortened=False)
    query = raw[:limit].rstrip() or raw[:limit]
    return PreparedQuery(query, len(raw), len(query), shortened=True)


def similar_candidates(hits: list[dict[str, Any]], *, exclude_artifact_id: str) -> list[dict[str, Any]]:
    """Keep the returned order of other active memories, one entry per artifact."""
    seen = {exclude_artifact_id}
    candidates = []
    for hit in hits:
        memory = hit["memory"]
        artifact_id = memory["artifact"]["artifact_id"]
        if artifact_id in seen or memory["state"] != "active":
            continue
        seen.add(artifact_id)
        text = memory["text"]
        candidates.append({
            "artifact_id": artifact_id,
            "revision": memory["artifact"]["revision"],
            "kind": memory["kind"],
            "text": text,
            "preview": text[:PREVIEW_CHARS],
            "preview_cut": len(text) > PREVIEW_CHARS,
        })
        if len(candidates) == MAX_CANDIDATES:
            break
    return candidates


def tokenize(line: str) -> list[str]:
    return _TOKEN.findall(line)


def _merge(segments: list[DiffSegment]) -> tuple[DiffSegment, ...]:
    merged: list[DiffSegment] = []
    for segment in segments:
        if not segment.text:
            continue
        if merged and merged[-1].kind == segment.kind:
            merged[-1] = DiffSegment(segment.kind, merged[-1].text + segment.text)
        else:
            merged.append(segment)
    return tuple(merged)


class _DiffMatcher(difflib.SequenceMatcher[str]):
    """Share one work budget across line alignment and all inline comparisons."""

    a: Sequence[str]
    b: Sequence[str]

    def __init__(self) -> None:
        super().__init__(autojunk=False)
        self.remaining = DIFF_MATCH_BUDGET

    @override
    def find_longest_match(
        self, alo: int = 0, ahi: int | None = None, blo: int = 0, bhi: int | None = None
    ) -> difflib.Match:
        # Each subproblem can revisit the entire right-hand index for every left-hand item.
        cost = ((len(self.a) if ahi is None else ahi) - alo) * len(self.b)
        if cost > self.remaining:
            return difflib.Match(alo, blo, 0)
        self.remaining -= cost
        return super().find_longest_match(alo, ahi, blo, bhi)


def _paired_rows(matcher: _DiffMatcher, left: str, right: str, left_lineno: int, right_lineno: int) -> list[DiffRow]:
    if left == right:
        segments = _merge([DiffSegment("same", left)])
        return [DiffRow("same", left_lineno, right_lineno, segments, segments)]
    left_tokens, right_tokens = tokenize(left), tokenize(right)
    if len(left_tokens) * len(right_tokens) > matcher.remaining:
        return [
            DiffRow("remove", left_lineno, None, _merge([DiffSegment("remove", left)]), ()),
            DiffRow("add", None, right_lineno, (), _merge([DiffSegment("add", right)])),
        ]
    left_segments: list[DiffSegment] = []
    right_segments: list[DiffSegment] = []
    matcher.set_seqs(left_tokens, right_tokens)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        before, after = "".join(left_tokens[i1:i2]), "".join(right_tokens[j1:j2])
        if tag == "equal":
            left_segments.append(DiffSegment("same", before))
            right_segments.append(DiffSegment("same", after))
        else:
            left_segments.append(DiffSegment("remove", before))
            right_segments.append(DiffSegment("add", after))
    return [DiffRow("change", left_lineno, right_lineno, _merge(left_segments), _merge(right_segments))]


def compare_texts(left: str, right: str) -> SideBySideDiff:
    """Align lines, then mark changed tokens inside paired lines."""
    # Keep the visible CR marker and the empty row after a trailing line break.
    left_lines, right_lines = (re.split(r"\n|(?<=\r)(?!\n)", text) for text in (left, right))
    rows: list[DiffRow] = []
    matcher = _DiffMatcher()
    matcher.set_seqs(left_lines, right_lines)
    for _, i1, i2, j1, j2 in matcher.get_opcodes():
        paired = min(i2 - i1, j2 - j1)
        for offset in range(paired):
            i, j = i1 + offset, j1 + offset
            rows.extend(_paired_rows(matcher, left_lines[i], right_lines[j], i + 1, j + 1))
        rows.extend(
            DiffRow("remove", i + 1, None, _merge([DiffSegment("remove", left_lines[i])]), ())
            for i in range(i1 + paired, i2)
        )
        rows.extend(
            DiffRow("add", None, j + 1, (), _merge([DiffSegment("add", right_lines[j])]))
            for j in range(j1 + paired, j2)
        )
    identical = left == right
    return SideBySideDiff(
        identical=identical,
        line_endings_only=not identical and re.sub(r"\r\n?", "\n", left) == re.sub(r"\r\n?", "\n", right),
        rows=tuple(rows),
    )


def _artifact(value: str) -> str:
    if not 1 <= len(value) <= 128 or any(not 33 <= ord(char) <= 126 for char in value):
        raise ReadError(422, "invalid_request")
    return value


def _scope(request: Request) -> str:
    query = request.query_params
    scope = query.get("scope", "")
    if len(query) != len(query.multi_items()) or not scope.strip() or len(scope) > 256:
        raise ReadError(422, "invalid_request")
    return scope


def _response(template: str, status: int, **values: Any) -> HTMLResponse:
    from powercontext.server.dashboard.routes import ENV

    return HTMLResponse(
        ENV.get_template(template).render(status=status, **values),
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def _revision_link(scope: str, artifact_id: str, revision: int, language: str) -> str:
    return "/dashboard/notes?" + urlencode({
        "scope": scope,
        "artifact": artifact_id,
        "revision": revision,
        "lang": language,
    })


async def similar_memories(request: Request) -> HTMLResponse:
    query = request.query_params
    ctx = presentation(request)
    identity = {
        "scope": query.get("scope", ""),
        "artifact": query.get("artifact", ""),
        "revision": query.get("revision", ""),
    }
    api = DashboardAPI(request)
    prepared = None
    try:
        async with asyncio.timeout(20):
            scope = _scope(request)
            artifact = _artifact(identity["artifact"])
            revision = positive_revision(query.get("revision"))
            source = await api.atomic_memory_get(scope, artifact, revision)
            if source["state"] != "active":
                return _response("components/note-similar-results.html", 409, **ctx, identity=identity, prepared=None)
            prepared = prepare_search_query(source["text"], SEARCH_QUERY_MAX_CHARS)
            result = await api.read(
                "/v1/atomic-memory/search",
                {"scope_id": scope, "query": prepared.query, "mode": "text", "limit": SEARCH_LIMIT},
            )
        candidates = similar_candidates(result["hits"], exclude_artifact_id=artifact)
        return _response(
            "components/note-similar-results.html",
            200,
            **ctx,
            identity=identity,
            prepared=prepared,
            limit=SEARCH_QUERY_MAX_CHARS,
            candidates=candidates,
            links=[
                _revision_link(scope, item["artifact_id"], item["revision"], ctx["language"]) for item in candidates
            ],
        )
    except (ReadError, TimeoutError) as error:
        status = error.status if isinstance(error, ReadError) else 503
        return _response("components/note-similar-results.html", status, **ctx, identity=identity, prepared=prepared)
    finally:
        await api.client.aclose()


def _selected_pair(request: Request) -> tuple[str, list[tuple[str, int]]]:
    query = request.query_params
    scope = _scope(request)
    sides = [
        (_artifact(query.get(f"{side}_artifact", "")), positive_revision(query.get(f"{side}_revision")))
        for side in ("left", "right")
    ]
    if sides[0][0] == sides[1][0]:
        raise ReadError(422, "invalid_request")
    return scope, sides


async def _read_pair(
    api: DashboardAPI, scope: str, sides: list[tuple[str, int]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read both exact revisions, or name each side that is unavailable without substituting another."""
    values = await asyncio.gather(
        *(api.atomic_memory_get(scope, artifact, revision) for artifact, revision in sides),
        return_exceptions=True,
    )
    errors = [value for value in values if isinstance(value, BaseException)]
    for status in (401, 403):
        if any(isinstance(error, ReadError) and error.status == status for error in errors):
            raise ReadError(status, "access_denied")
    unavailable = [
        {"artifact_id": artifact, "revision": revision}
        for (artifact, revision), value in zip(sides, values, strict=True)
        if isinstance(value, ReadError) and value.status in {404, 410}
    ]
    if unavailable:
        return [], unavailable
    if errors:
        raise ReadError(503, "service_unavailable")
    return cast(list[dict[str, Any]], values), []


async def compare_memories(request: Request) -> HTMLResponse:
    query = request.query_params
    ctx = presentation(request)
    identity = {
        key: query.get(key, "")
        for key in ("scope", "left_artifact", "left_revision", "right_artifact", "right_revision")
    }
    api = DashboardAPI(request)
    try:
        async with asyncio.timeout(20):
            scope, sides = _selected_pair(request)
            await api.authorize_scope(scope, "dashboard_scope")
            values, unavailable = await _read_pair(api, scope, sides)
        if unavailable:
            return _response(
                "components/note-similar-compare.html", 404, **ctx, identity=identity, unavailable=unavailable
            )
        left, right = values
        return _response(
            "components/note-similar-compare.html",
            200,
            **ctx,
            identity=identity,
            unavailable=[],
            left=left,
            right=right,
            links=[_revision_link(scope, item["artifact_id"], item["revision"], ctx["language"]) for item in values],
            diff=compare_texts(left["text"], right["text"]),
        )
    except (ReadError, TimeoutError) as error:
        status = error.status if isinstance(error, ReadError) else 503
        return _response("components/note-similar-compare.html", status, **ctx, identity=identity, unavailable=[])
    finally:
        await api.client.aclose()
