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

"""Read similar Atomic Memories and compare two exact revisions in one Scope."""

from __future__ import annotations

import re
from collections.abc import Iterator
from itertools import accumulate, groupby, islice
from math import isqrt
from operator import itemgetter
from typing import Any

from pydantic import BaseModel, Field

from powercontext.http import ArtifactReference
from powercontext.limits import MAX_SCOPE_ID_LENGTH
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.presenters import memory_view

QUERY_LIMIT = 8192
# Keep dotted versions intact, but allow differences within unsegmented Chinese text.
_TOKEN = re.compile(r"\d+(?:\.\d+)*|[A-Za-z_]+|[ \t]+|.", re.DOTALL)


class MemorySelection(BaseModel, extra="forbid"):
    scope: str = Field(max_length=MAX_SCOPE_ID_LENGTH, pattern=r".*\S.*")
    source: ArtifactReference
    candidate: ArtifactReference | None = None


async def _active_revision(api: DashboardAPI, scope: str, ref: ArtifactReference) -> dict[str, Any]:
    memory = await api.atomic_memory_get(scope, ref.artifact_id, ref.revision)
    if memory["state"] != "active" or (memory["artifact_id"], memory["revision"]) != (ref.artifact_id, ref.revision):
        raise ReadError(410, "revision_unavailable")
    return memory


async def _suggestions(api: DashboardAPI, scope: str, source: dict[str, Any]) -> list[dict[str, Any]]:
    page = await api.read(
        "/v1/atomic-memory/search",
        {"scope_id": scope, "query": source["text"][:QUERY_LIMIT], "mode": "text", "limit": 6},
    )
    seen = {source["artifact_id"]}
    suggestions = []
    for hit in page["hits"]:
        memory = hit["memory"]
        identity = memory["artifact"]["artifact_id"]
        if memory["state"] != "active" or identity in seen:
            continue
        suggestions.append(memory)
        seen.add(identity)
        if len(suggestions) == 5:
            break
    return memory_view({"items": suggestions})


def _lcs_rows(before: list[str], after: list[str]) -> Iterator[int]:
    """Yield longest common subsequence rows in reverse order for traceback."""
    positions: dict[str, int] = {}
    for column, token in enumerate(after):
        positions[token] = positions.get(token, 0) | (1 << column)

    def advance(row: int, token: str) -> int:
        # Allison-Dix bit-parallel LCS. Set bits mark columns where the length
        # increases. Subtraction selects the first match in each interval.
        candidates = row | positions.get(token, 0)
        return candidates & ~(candidates - ((row << 1) | 1))

    # Save the row before each block and reconstruct one block at a time.
    # This keeps O(sqrt(n)) rows in memory even for two 8 KiB punctuation runs.
    step = max(1, isqrt(len(before)))
    rows = accumulate(before, advance, initial=0)
    checkpoints = list(islice(rows, 0, len(before), step))
    for base in reversed(range(0, len(before), step)):
        block = list(accumulate(before[base : base + step], advance, initial=checkpoints.pop()))
        yield from reversed(block[1:])


def _changed_tokens(before: list[str], after: list[str]) -> tuple[list[bool], list[bool]]:
    """Keep a longest common subsequence without discarding frequent tokens."""
    i, j = len(before), len(after)
    removed, added = [True] * i, [True] * j
    while i and j and before[i - 1] == after[j - 1]:
        i -= 1
        j -= 1
        removed[i] = added[j] = False
    start = 0
    while start < min(i, j) and before[start] == after[start]:
        removed[start] = added[start] = False
        start += 1

    if start == min(i, j):
        return removed, added

    for row in _lcs_rows(before[start:i], after[start:j]):
        i -= 1
        while j > start:
            if before[i] == after[j - 1]:
                j -= 1
                removed[i] = added[j] = False
                break
            if row & (1 << (j - 1 - start)):
                # Moving left would shorten the subsequence. Move up instead.
                break
            j -= 1
        if j == start:
            break
    return removed, added


def _runs(tokens: list[str], changed: list[bool]) -> list[tuple[bool, str]]:
    return [
        (mark, "".join(token for token, _ in group))
        for mark, group in groupby(zip(tokens, changed, strict=True), key=itemgetter(1))
    ]


def _differences(left: str, right: str) -> tuple[list[tuple[bool, str]], list[tuple[bool, str]]]:
    """Mark changed runs without inserting characters into either original text."""
    if left == right:
        return [(False, left)], [(False, right)]
    before, after = _TOKEN.findall(left), _TOKEN.findall(right)
    # Break ties consistently when the same pair is opened in reverse.
    if left < right:
        removed, added = _changed_tokens(before, after)
    else:
        added, removed = _changed_tokens(after, before)
    return _runs(before, removed), _runs(after, added)


async def load_comparison(api: DashboardAPI, selection: MemorySelection) -> dict[str, Any]:
    scope, source, candidate = selection.scope, selection.source, selection.candidate
    if source.family != "atomic-memory" or (
        candidate and (candidate.family != "atomic-memory" or candidate.artifact_id == source.artifact_id)
    ):
        raise ReadError(422, "invalid_request")

    await api.authorize_scope(scope, "dashboard_memory_comparison")
    left = await _active_revision(api, scope, source)
    if candidate is None:
        return {
            "source": left,
            "suggestions": await _suggestions(api, scope, left),
            "shortened": len(left["text"]) > QUERY_LIMIT,
        }

    right = await _active_revision(api, scope, candidate)
    removed, added = _differences(left["text"], right["text"])
    return {"sides": [(left, removed), (right, added)], "identical": left["text"] == right["text"]}
