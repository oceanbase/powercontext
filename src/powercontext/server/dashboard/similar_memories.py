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

"""Suggest active Atomic Memories with similar wording and compare two exact revisions, without writing."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import Query, Request
from fastapi.responses import HTMLResponse

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.preferences import presentation
from powercontext.server.dashboard.presenters import memory_view
from powercontext.server.dashboard.text_comparison import compare_texts

# SearchAtomicMemoryRequest.query accepts this many characters.
QUERY_LIMIT = 8_192
SHOWN = 5
# One more than shown, because the starting memory usually matches its own text.
SEARCH_LIMIT = SHOWN + 1

ScopeId = Annotated[str, Query(min_length=1, max_length=256, pattern=r".*\S.*")]
ArtifactId = Annotated[str, Query(min_length=1, max_length=128)]
Revision = Annotated[int, Query(ge=1, lt=10**18)]


async def find_similar(request: Request, scope: ScopeId, artifact: ArtifactId, revision: Revision) -> HTMLResponse:
    """Search once with the text of the opened revision and suggest other memories in the same Scope."""
    api = DashboardAPI(request)
    try:
        await api.authorize_scope(scope, "dashboard_similar_memories")
        (source,), missing = await _exact_revisions(api, scope, (artifact, revision))
        if source is None:
            return _fragment(request, scope, 404, missing=missing)
        if source["state"] != "active":
            return _fragment(request, scope, 409, inactive=source)
        text = source["text"].strip()
        result = await api.read(
            "/v1/atomic-memory/search",
            {"scope_id": scope, "query": text[:QUERY_LIMIT], "mode": "text", "limit": SEARCH_LIMIT},
        )
        return _fragment(
            request,
            scope,
            source=source,
            suggestions=_suggestions(result, artifact),
            shortened=(QUERY_LIMIT, len(text)) if len(text) > QUERY_LIMIT else None,
        )
    except ReadError as error:
        return _failure(error)
    finally:
        await api.client.aclose()


async def compare_similar(
    request: Request,
    scope: ScopeId,
    artifact: ArtifactId,
    revision: Revision,
    other: ArtifactId,
    other_revision: Revision,
) -> HTMLResponse:
    """Compare the selected revisions, even when either memory has changed since the search."""
    api = DashboardAPI(request)
    try:
        if artifact == other:
            raise ReadError(422, "invalid_request")  # noqa: TRY301
        await api.authorize_scope(scope, "dashboard_similar_memories")
        sides, missing = await _exact_revisions(api, scope, (artifact, revision), (other, other_revision))
        if missing:
            return _fragment(request, scope, 404, missing=missing)
        comparison = await asyncio.to_thread(compare_texts, *(side["text"] for side in sides if side))
        return _fragment(request, scope, sides=sides, comparison=comparison)
    except ReadError as error:
        return _failure(error)
    finally:
        await api.client.aclose()


async def _exact_revisions(
    api: DashboardAPI, scope: str, *refs: tuple[str, int]
) -> tuple[list[dict[str, Any] | None], list[tuple[str, int]]]:
    """Read each exact revision and name the ones that no longer exist instead of substituting another."""

    async def read(artifact: str, revision: int) -> dict[str, Any] | None:
        try:
            return await api.atomic_memory_get(scope, artifact, revision)
        except ReadError as error:
            if error.status in {404, 410}:
                return None
            raise

    values = await asyncio.gather(*(read(*ref) for ref in refs))
    return values, [ref for ref, value in zip(refs, values, strict=True) if value is None]


def _suggestions(result: dict[str, Any], artifact: str) -> list[dict[str, Any]]:
    """Keep the returned order, one entry per other active memory."""
    others: dict[str, dict[str, Any]] = {}
    for memory in memory_view({"items": [hit["memory"] for hit in result["hits"]]}):
        if memory["state"] == "active" and memory["artifact_id"] != artifact:
            others.setdefault(memory["artifact_id"], memory)
    return list(others.values())[:SHOWN]


def _fragment(request: Request, scope: str, status: int = 200, **values: Any) -> HTMLResponse:
    from powercontext.server.dashboard.routes import ENV

    ctx = presentation(request)

    def exact_url(artifact: str, revision: int) -> str:
        query = {"scope": scope, "artifact": artifact, "revision": revision, "lang": ctx["language"]}
        return f"/dashboard/notes?{urlencode(query)}#note-reading"

    def compare_url(source: dict[str, Any], other: dict[str, Any]) -> str:
        return "/dashboard/notes/similar/compare?" + urlencode({
            "scope": scope,
            "artifact": source["artifact_id"],
            "revision": source["revision"],
            "other": other["artifact_id"],
            "other_revision": other["revision"],
            "lang": ctx["language"],
        })

    names = dict.fromkeys(("missing", "inactive", "source", "comparison"))
    return HTMLResponse(
        ENV.get_template("components/similar-memories-result.html").render(
            **ctx, **{**names, **values}, exact_url=exact_url, compare_url=compare_url
        ),
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def _failure(error: ReadError) -> HTMLResponse:
    # The page script owns the message and the retry, so no upstream detail reaches the browser.
    return HTMLResponse(status_code=error.status, headers={"Cache-Control": "no-store"})
