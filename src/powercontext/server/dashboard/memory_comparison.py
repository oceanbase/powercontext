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
from difflib import SequenceMatcher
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


def _differences(left: str, right: str) -> tuple[list[tuple[bool, str]], list[tuple[bool, str]]]:
    """Mark changed runs without inserting characters into either original text."""
    before, after = _TOKEN.findall(left), _TOKEN.findall(right)
    removed, added = [], []
    for change, i, j, start, end in SequenceMatcher(None, before, after).get_opcodes():
        if i != j:
            removed.append((change != "equal", "".join(before[i:j])))
        if start != end:
            added.append((change != "equal", "".join(after[start:end])))
    return removed, added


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
