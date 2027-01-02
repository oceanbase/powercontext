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

"""Read related Atomic Memories and compare exact revisions within one Scope."""

from __future__ import annotations

import asyncio
import re
from difflib import SequenceMatcher
from os.path import commonprefix
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from powercontext.http import SearchAtomicMemoryResponse
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.navigation import positive_revision
from powercontext.server.dashboard.session import same_origin

_QUERY_LIMIT = 8192
_PREVIEW_LIMIT = 280
# Keep dotted versions together and preserve punctuation, CJK characters and all whitespace.
_TOKEN = re.compile(r"\d+(?:\.\d+)+|[A-Za-z_]+|\d+|\s+|.", re.DOTALL)


def _outer_change(before: str, after: str) -> tuple[list[tuple[bool, str]], list[tuple[bool, str]]]:
    """Highlight a single changed range for large texts without losing shared lines."""
    start = commonprefix((before, after))
    end = commonprefix((before[len(start) :][::-1], after[len(start) :][::-1]))[::-1]

    def spans(value: str) -> list[tuple[bool, str]]:
        middle = value[len(start) : len(value) - len(end)]
        return [(edited, part) for edited, part in ((False, start), (True, middle), (False, end)) if part]

    return spans(before), spans(after)


def _changes(before: str, after: str) -> tuple[list[tuple[bool, str]], list[tuple[bool, str]]]:
    """Return lossless spans. Avoid quadratic matching on unusually long records."""
    if before == after:
        return [(False, before)], [(False, after)]
    if len(before) + len(after) > 32_768:
        return _outer_change(before, after)
    left, right = _TOKEN.findall(before), _TOKEN.findall(after)
    if len(left) * len(right) > 4_000_000:
        return _outer_change(before, after)
    old, new = [], []
    for op, i, j, a, b in SequenceMatcher(None, left, right, autojunk=False).get_opcodes():
        if i != j:
            old.append((op != "equal", "".join(left[i:j])))
        if a != b:
            new.append((op != "equal", "".join(right[a:b])))
    return old, new


async def _exact(api: DashboardAPI, scope: str, artifact: str, revision: int) -> dict[str, Any]:
    note = await api.atomic_memory_get(scope, artifact, revision)
    if note["artifact_id"] != artifact or note["revision"] != revision or note["state"] != "active":
        raise ReadError(404, "revision_unavailable")
    return {"id": artifact, "revision": revision, "kind": note["kind"], "text": note["text"]}


async def _suggest(api: DashboardAPI, scope: str, artifact: str, revision: int) -> dict[str, Any]:
    source = await _exact(api, scope, artifact, revision)
    text = source["text"]
    response = await api.read(
        "/v1/atomic-memory/search",
        {"scope_id": scope, "query": text[:_QUERY_LIMIT], "mode": "text", "limit": 6},
    )
    seen = {artifact}
    matches = []
    for hit in SearchAtomicMemoryResponse.model_validate(response).hits[:6]:
        memory = hit.memory
        ref = memory.artifact
        if memory.state != "active" or ref.family != "atomic-memory" or ref.artifact_id in seen:
            continue
        seen.add(ref.artifact_id)
        matches.append({
            "id": ref.artifact_id,
            "revision": ref.revision,
            "kind": memory.kind,
            "preview": memory.text[:_PREVIEW_LIMIT] + ("…" if len(memory.text) > _PREVIEW_LIMIT else ""),
        })
        if len(matches) == 5:
            break
    return {"shortened": len(text) > _QUERY_LIMIT, "matches": matches}


async def _compare(
    api: DashboardAPI, scope: str, artifact: str, revision: int, other: str, other_revision: int
) -> dict[str, Any]:
    first, second = await asyncio.gather(
        _exact(api, scope, artifact, revision), _exact(api, scope, other, other_revision)
    )
    before, after = first.pop("text"), second.pop("text")
    first["changes"], second["changes"] = _changes(before, after)
    return {"identical": before == after, "sides": [first, second]}


async def related(request: Request, *, compare: bool) -> Response:
    if not same_origin(request):
        return Response(status_code=403)
    form = await request.form()
    scope, artifact, other = (str(form.get(key) or "") for key in ("scope", "artifact", "other"))
    identifiers = (scope, artifact, other) if compare else (scope, artifact)
    if (
        any(value in {"", ".", ".."} for value in identifiers)
        or len(scope) > 256
        or len(artifact) > 128
        or (compare and (other == artifact or len(other) > 128))
    ):
        return Response(status_code=422)
    api = DashboardAPI(request)
    try:
        revision = positive_revision(str(form.get("revision") or ""))
        if compare:
            other_revision = positive_revision(str(form.get("other_revision") or ""))
            result = await _compare(api, scope, artifact, revision, other, other_revision)
        else:
            result = await _suggest(api, scope, artifact, revision)
        return JSONResponse(result, headers={"Cache-Control": "private, no-store"})
    except ReadError as error:
        return Response(status_code=error.status if error.status in {401, 403, 404, 410, 422} else 503)
    except (ValueError, KeyError, TypeError):
        return Response(status_code=502)
    finally:
        await api.client.aclose()
