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

"""Find suggestions by text and compare exact Atomic Memory revisions."""

import re
from collections.abc import Iterator
from difflib import Match, SequenceMatcher
from typing import Any

from fastapi import Query, Request
from fastapi.responses import HTMLResponse

from powercontext.server.dashboard.api import DashboardAPI, ReadError, segment
from powercontext.server.dashboard.preferences import presentation

_QUERY_LIMIT = 8192
# Keep dotted versions together. Match punctuation, line breaks and non-Latin characters losslessly.
_TOKENS = re.compile(r"[vV]?\d+(?:\.\d+)+|[a-zA-Z0-9_]+|[ \t]+|\r\n|.", re.DOTALL)


def _matching_blocks(left: list[str], right: list[str]) -> list[Match]:
    """Keep the standard alignment unless an offset recovers more unchanged text."""
    matcher = SequenceMatcher(None, left, right)
    blocks = matcher.get_matching_blocks()
    # The multiset overlap is an upper bound. No alignment can improve on it.
    if matcher.ratio() == matcher.quick_ratio():
        return blocks

    # The frequency filter can hide an entire run between two edits. Probe both
    # ends for a shift, bounding each local search to 32 x 32 tokens or lines.
    window = 32
    first = SequenceMatcher(None, left[:window], right[:window]).find_longest_match()
    last = SequenceMatcher(None, left[-window:][::-1], right[-window:][::-1]).find_longest_match()
    delta = len(left) - len(right)
    # Try at most four linear scans, including alignment by start or end.
    offsets = (0, delta, first.a - first.b, delta - last.a + last.b)
    best = sum(block.size for block in blocks)
    for offset in dict.fromkeys(offsets):
        i, j = max(offset, 0), max(-offset, 0)
        if min(len(left) - i, len(right) - j) <= best:
            continue
        candidate = []
        matched = 0
        while i < len(left) and j < len(right):
            if left[i] != right[j]:
                i += 1
                j += 1
                continue
            start = i
            while i < len(left) and j < len(right) and left[i] == right[j]:
                i += 1
                j += 1
            size = i - start
            candidate.append(Match(start, j - size, size))
            matched += size
        if matched > best:
            blocks = [*candidate, Match(len(left), len(right), 0)]
            best = matched
    return blocks


def _aligned_chunks(left: list[str], right: list[str]) -> Iterator[tuple[str, str]]:
    """Keep equal edges even when frequent lines or tokens are ignored by SequenceMatcher."""
    start = 0
    left_end, right_end = len(left), len(right)
    while start < min(left_end, right_end) and left[start] == right[start]:
        start += 1
    while start < min(left_end, right_end) and left[left_end - 1] == right[right_end - 1]:
        left_end -= 1
        right_end -= 1

    if start:
        prefix = "".join(left[:start])
        yield prefix, prefix
    a, b = left[start:left_end], right[start:right_end]
    old = new = 0
    for i, j, size in _matching_blocks(a, b):
        if old < i or new < j:
            yield "".join(a[old:i]), "".join(b[new:j])
        if size:
            same = "".join(a[i : i + size])
            yield same, same
        old, new = i + size, j + size
    if left_end < len(left):
        suffix = "".join(left[left_end:])
        yield suffix, suffix


def _changes(left: str, right: str) -> tuple[list[tuple[bool, str]], list[tuple[bool, str]]]:
    if left == right:
        return [(False, left)], [(False, right)]
    before, after = [], []
    # Keep unchanged rows together. Only refine replaced blocks down to words and versions.
    for old, new in _aligned_chunks(left.splitlines(keepends=True), right.splitlines(keepends=True)):
        if old and new and old != new:
            parts = _aligned_chunks(_TOKENS.findall(old), _TOKENS.findall(new))
        else:
            parts = ((old, new),)
        for original, replacement in parts:
            changed = original != replacement
            if original:
                before.append((changed, original))
            if replacement:
                after.append((changed, replacement))
    return before, after


async def _exact(api: DashboardAPI, scope: str, artifact: str, revision: int) -> dict[str, Any]:
    value = await api.artifact_revision(scope, "atomic-memory", artifact, revision)
    if (value["scope_id"], value["family"], value["artifact_id"], value["revision"]) != (
        scope,
        "atomic-memory",
        artifact,
        revision,
    ):
        raise ReadError(404, "not_found")
    return api.artifact_record(value)


async def _suggestions(api: DashboardAPI, scope: str, source: dict[str, Any]) -> list[dict[str, Any]]:
    artifact = source["artifact_id"]
    state = await api.read(f"/v1/scopes/{segment(scope)}/artifacts/atomic-memory/{segment(artifact)}/state")
    if state["state"] != "active":
        raise ReadError(409, "inactive_memory")
    result = await api.read(
        "/v1/atomic-memory/search",
        {"scope_id": scope, "query": source["text"][:_QUERY_LIMIT], "mode": "text", "limit": 6},
    )
    seen = {artifact}
    suggestions = []
    for hit in result["hits"]:
        memory = hit["memory"]
        ref = memory["artifact"]
        if memory["state"] != "active" or ref["family"] != "atomic-memory" or ref["artifact_id"] in seen:
            continue
        seen.add(ref["artifact_id"])
        suggestions.append({**memory, **ref})
        if len(suggestions) == 5:
            break
    return suggestions


async def similar_memories(
    request: Request,
    scope: str = Query(min_length=1, max_length=256),
    artifact: str = Query(min_length=1, max_length=128),
    revision: int = Query(ge=1),
    other: str | None = Query(default=None, min_length=1, max_length=128),
    other_revision: int | None = Query(default=None, ge=1),
) -> HTMLResponse:
    """Serve only the requested comparison or one bounded search through the Dashboard session."""
    from powercontext.server.dashboard.routes import ENV

    headers = {"Cache-Control": "no-store"}
    if (other is None) != (other_revision is None) or other == artifact:
        return HTMLResponse(status_code=422, headers=headers)
    api = DashboardAPI(request)
    try:
        source = await _exact(api, scope, artifact, revision)
        ctx = presentation(request)
        if other is not None and other_revision is not None:
            target = await _exact(api, scope, other, other_revision)
            # Exact Artifact shares may outlive access to the Scope used to discover suggestions.
            await api.authorize_scope(scope, "dashboard_compare_memories")
            ctx.update(target=target, changes=_changes(source["text"], target["text"]))
        else:
            ctx.update(
                target=None,
                suggestions=await _suggestions(api, scope, source),
                shortened=len(source["text"]) > _QUERY_LIMIT,
                query_limit=_QUERY_LIMIT,
            )
        html = ENV.get_template("components/similar-memories-result.html").render(**ctx, scope=scope, source=source)
        return HTMLResponse(html, headers=headers)
    except ReadError as error:
        if error.code == "inactive_memory":
            headers["X-Dashboard-Memory-Inactive"] = "1"
        return HTMLResponse(status_code=error.status, headers=headers)
    finally:
        await api.client.aclose()
