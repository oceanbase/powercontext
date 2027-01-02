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

"""Verify explicit similar-memory search and exact-revision side-by-side comparison in the Dashboard."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from html import unescape
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from powercontext.builtin.runtime.atomic_memory import ScopedAtomicMemory
from powercontext.server.dashboard.memory_compare import (
    MAX_SIMILAR_QUERY_LENGTH,
    DiffSegment,
    diff_memory_texts,
    prepare_similar_query,
    select_similar_hits,
)
from powercontext.server.dashboard.routes import router as dashboard_router
from tests.e2e.test_access_control_regressions import _grant, _resource, _scope, _server
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard


def _create_memory(client: TestClient, scope: str, text: str, *, kind: str = "fact") -> dict[str, Any]:
    response = client.post(
        f"/v1/scopes/{scope}/artifacts",
        json={
            "family": "atomic-memory",
            "content": {
                "schema": "powercontext.atomic-memory.v1",
                "kind": kind,
                "text": text,
            },
        },
    )
    assert response.status_code == 201, response.text
    return {**response.json(), "etag": response.headers["ETag"]}


def _replace_memory(
    client: TestClient, scope: str, artifact_id: str, text: str, *, etag: str, kind: str = "fact"
) -> dict[str, Any]:
    response = client.put(
        f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}",
        headers={"If-Match": etag},
        json={"content": {"kind": kind, "text": text}},
    )
    assert response.status_code == 200, response.text
    return {**response.json(), "etag": response.headers["ETag"]}


def _forget_memory(client: TestClient, scope: str, artifact_id: str, revision: int) -> None:
    state = client.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/state")
    assert state.status_code == 200, state.text
    payload = state.json()
    response = client.post(
        "/v1/atomic-memory/lifecycle",
        json={
            "scope_id": scope,
            "target": {
                "artifact": {"family": "atomic-memory", "artifact_id": artifact_id, "revision": revision},
                "state_version": payload["state_version"],
            },
            "state": "forgotten",
        },
    )
    assert response.status_code == 200, response.text


def _mock_dashboard_app(
    *,
    memories: dict[tuple[str, str, int], dict[str, Any]],
    states: dict[tuple[str, str], dict[str, Any]],
    search_handler: Any,
    scopes: set[str] | None = None,
) -> tuple[FastAPI, list[dict[str, Any]]]:
    """Build a minimal FastAPI app mounting the real Dashboard router over controlled /v1 routes."""
    app = FastAPI()
    app.state.access_mode = "disabled"
    app.state.access_control = None
    app.include_router(dashboard_router, prefix="/dashboard")
    search_calls: list[dict[str, Any]] = []
    allowed_scopes = set(scopes) if scopes is not None else {scope for scope, _, _ in memories}

    @app.get("/v1/scopes/{scope_id}")
    async def get_scope(scope_id: str) -> JSONResponse:
        if scope_id not in allowed_scopes:
            return JSONResponse({"error": {"code": "not_found"}}, status_code=404)
        return JSONResponse({"scope_id": scope_id, "title": scope_id, "summary": "", "parent_scope_id": None})

    @app.get("/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/revisions/{revision}")
    async def get_revision(scope_id: str, artifact_id: str, revision: int) -> JSONResponse:
        entry = memories.get((scope_id, artifact_id, revision))
        if entry is None:
            return JSONResponse({"error": {"code": "not_found"}}, status_code=404)
        return JSONResponse({
            "artifact_id": artifact_id,
            "revision": revision,
            "content": {"kind": entry["kind"], "text": entry["text"]},
            "sources": [],
            "artifacts": [],
        })

    @app.get("/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/state")
    async def get_state(scope_id: str, artifact_id: str) -> JSONResponse:
        state = states.get((scope_id, artifact_id))
        if state is None:
            return JSONResponse({"error": {"code": "not_found"}}, status_code=404)
        return JSONResponse(state)

    @app.post("/v1/atomic-memory/search")
    async def search_atomic_memory(request: Request) -> JSONResponse:
        body = await request.json()
        search_calls.append(body)
        return search_handler(body)

    return app, search_calls


def test_prepare_similar_query_clamps_and_reports_shortening() -> None:
    short = prepare_similar_query("  Python 3.11 required  ")
    assert short.text == "Python 3.11 required"
    assert short.shortened is False
    assert short.original_length == len("Python 3.11 required")
    assert short.used_length == short.original_length

    oversized = "A" * (MAX_SIMILAR_QUERY_LENGTH + 250)
    clamped = prepare_similar_query(oversized)
    assert clamped.shortened is True
    assert clamped.original_length == MAX_SIMILAR_QUERY_LENGTH + 250
    assert clamped.used_length == MAX_SIMILAR_QUERY_LENGTH
    assert len(clamped.text) == MAX_SIMILAR_QUERY_LENGTH
    assert clamped.max_length == MAX_SIMILAR_QUERY_LENGTH


def test_select_similar_hits_excludes_starting_id_deduplicates_and_caps_at_five() -> None:
    def hit(artifact_id: str, revision: int, text: str, *, state: str = "active", kind: str = "fact") -> dict[str, Any]:
        return {
            "memory": {
                "artifact": {"family": "atomic-memory", "artifact_id": artifact_id, "revision": revision},
                "kind": kind,
                "text": text,
                "state": state,
                "state_version": 0,
                "merged_into_id": None,
            },
            "score": 0.016,
            "matched_by": ["text"],
        }

    raw_hits = [
        hit("start", 1, "starting rev 1"),
        hit("start", 2, "starting rev 2"),
        hit("m-inactive", 1, "forgotten memory", state="forgotten"),
        hit("m1", 3, "first match"),
        hit("m1", 2, "duplicate of m1 at older rev"),
        hit("m2", 1, "second match"),
        hit("m3", 4, "third match"),
        hit("m4", 1, "fourth match"),
        hit("m5", 2, "fifth match"),
        hit("m6", 1, "sixth match should be excluded"),
    ]
    selected = select_similar_hits(raw_hits, exclude_artifact_id="start")
    assert [(item["artifact_id"], item["revision"]) for item in selected] == [
        ("m1", 3),
        ("m2", 1),
        ("m3", 4),
        ("m4", 1),
        ("m5", 2),
    ]


def test_detail_view_runs_zero_searches_and_only_shows_action_for_active_memories(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Active-only action scope")["scope_id"]
    active = _create_memory(dashboard, scope, "Project requires Python 3.11.")
    forgotten = _create_memory(dashboard, scope, "Old preference about Python 3.9.")
    _forget_memory(dashboard, scope, forgotten["artifact_id"], forgotten["revision"])

    search_calls = 0
    original_search = ScopedAtomicMemory.search

    async def spy_search(self: ScopedAtomicMemory, *args: Any, **kwargs: Any) -> Any:
        nonlocal search_calls
        search_calls += 1
        return await original_search(self, *args, **kwargs)

    monkeypatch.setattr(ScopedAtomicMemory, "search", spy_search)
    active_page = dashboard.get(
        "/dashboard/notes",
        params={"scope": scope, "artifact": active["artifact_id"], "revision": active["revision"], "lang": "en"},
    )
    assert active_page.status_code == 200
    assert search_calls == 0
    assert "data-memory-compare" in active_page.text
    assert "data-similar-search" in active_page.text
    assert "Find similar memories" in active_page.text
    assert "/dashboard/static/memory-compare.js" in active_page.text
    # Existing detail controls remain present and usable alongside the new read-only action.
    assert "Sources for this revision" in active_page.text
    assert "Revisions and changes" in active_page.text
    assert "Record identity and references" in active_page.text

    forgotten_page = dashboard.get(
        "/dashboard/notes",
        params={
            "scope": scope,
            "note_state": "forgotten",
            "artifact": forgotten["artifact_id"],
            "revision": forgotten["revision"],
            "lang": "en",
        },
    )
    assert forgotten_page.status_code == 200
    assert search_calls == 0
    assert "data-memory-compare" not in forgotten_page.text

    # Direct call to /dashboard/notes/similar for a forgotten memory refuses without searching.
    rejected = dashboard.get(
        "/dashboard/notes/similar",
        params={
            "scope": scope,
            "artifact": forgotten["artifact_id"],
            "revision": forgotten["revision"],
            "lang": "en",
        },
    )
    assert rejected.status_code == 409
    assert search_calls == 0
    assert "only for active memories" in rejected.text


def test_python_version_scenario_exact_revisions_identical_and_scope_isolation(dashboard: TestClient) -> None:
    scope_a = create_scope(dashboard, "Python env scope A")["scope_id"]
    scope_b = create_scope(dashboard, "Python env scope B")["scope_id"]

    m_py311 = _create_memory(
        dashboard,
        scope_a,
        "This project requires Python 3.11 for local development and CI.",
        kind="fact",
    )
    m_py312 = _create_memory(
        dashboard,
        scope_a,
        "This project requires Python 3.12 for local development and CI.",
        kind="decision",
    )
    m_identical = _create_memory(
        dashboard,
        scope_a,
        "This project requires Python 3.11 for local development and CI.",
        kind="preference",
    )
    m_other_scope = _create_memory(
        dashboard,
        scope_b,
        "This project requires Python 3.11 for local development and CI.",
        kind="fact",
    )

    # Confirm no embedding provider is configured, yet text search succeeds.
    assert cast(Any, dashboard.app).state.application.atomic_memory._application.embedding_model is None

    # Execute explicit similar search for m_py311 in scope_a.
    similar = dashboard.get(
        "/dashboard/notes/similar",
        params={"scope": scope_a, "artifact": m_py311["artifact_id"], "revision": m_py311["revision"], "lang": "en"},
    )
    assert similar.status_code == 200, similar.text
    assert similar.headers["cache-control"] == "no-store"
    assert f'data-hit-artifact="{m_py311["artifact_id"]}"' not in similar.text
    assert f'data-hit-artifact="{m_py312["artifact_id"]}"' in similar.text
    assert f'data-hit-artifact="{m_identical["artifact_id"]}"' in similar.text
    assert m_other_scope["artifact_id"] not in similar.text
    # No duplicate probability or automatic conflict verdict is displayed.
    assert "%" not in similar.text
    assert "conflict" not in similar.text.lower()
    # Exact revision links are present.
    assert f"artifact={m_py312['artifact_id']}&amp;revision={m_py312['revision']}" in similar.text

    # Compare Python 3.11 vs Python 3.12 side by side.
    compared_diff = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope_a,
            "left_artifact": m_py311["artifact_id"],
            "left_revision": m_py311["revision"],
            "right_artifact": m_py312["artifact_id"],
            "right_revision": m_py312["revision"],
            "lang": "en",
        },
    )
    assert compared_diff.status_code == 200, compared_diff.text
    assert compared_diff.headers["cache-control"] == "no-store"
    assert f'<code class="memory-compare-artifact-id">{m_py311["artifact_id"]}</code>' in compared_diff.text
    assert f'<code class="memory-compare-artifact-id">{m_py312["artifact_id"]}</code>' in compared_diff.text
    assert "Revision 1" in compared_diff.text
    assert "Fact" in compared_diff.text or "fact" in compared_diff.text
    assert "Decision" in compared_diff.text or "decision" in compared_diff.text
    assert 'data-compare-changed="1"' in compared_diff.text
    # Version numbers stay intact and additions/removals are marked without relying on color.
    assert '<del class="memory-compare-del">3.11</del>' in compared_diff.text
    assert '<ins class="memory-compare-ins">3.12</ins>' in compared_diff.text
    assert '<span class="memory-compare-sign" aria-hidden="true">-</span>' in compared_diff.text
    assert '<span class="memory-compare-sign" aria-hidden="true">+</span>' in compared_diff.text

    # Compare identical texts under different IDs (and different kinds).
    compared_same = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope_a,
            "left_artifact": m_py311["artifact_id"],
            "left_revision": m_py311["revision"],
            "right_artifact": m_identical["artifact_id"],
            "right_revision": m_identical["revision"],
            "lang": "en",
        },
    )
    assert compared_same.status_code == 200, compared_same.text
    assert 'data-compare-identical="1"' in compared_same.text
    assert "Identical text" in compared_same.text
    assert f'<code class="memory-compare-artifact-id">{m_py311["artifact_id"]}</code>' in compared_same.text
    assert f'<code class="memory-compare-artifact-id">{m_identical["artifact_id"]}</code>' in compared_same.text

    # Updating m_py312 to revision 2 MUST NOT cause comparison of revision 1 to substitute revision 2.
    m_py312_v2 = _replace_memory(
        dashboard,
        scope_a,
        m_py312["artifact_id"],
        "This project requires Python 3.13 for local development and CI.",
        etag=m_py312["etag"],
        kind="decision",
    )
    assert m_py312_v2["revision"] == 2
    pinned = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope_a,
            "left_artifact": m_py311["artifact_id"],
            "left_revision": 1,
            "right_artifact": m_py312["artifact_id"],
            "right_revision": 1,
            "lang": "en",
        },
    )
    assert pinned.status_code == 200, pinned.text
    assert '<ins class="memory-compare-ins">3.12</ins>' in pinned.text
    assert "3.13" not in pinned.text

    # Requesting an unavailable revision explains clearly and never substitutes another revision.
    missing_rev = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope_a,
            "left_artifact": m_py311["artifact_id"],
            "left_revision": 1,
            "right_artifact": m_py312["artifact_id"],
            "right_revision": 99,
            "lang": "en",
        },
    )
    assert missing_rev.status_code == 404
    assert 'data-compare-unavailable="1"' in missing_rev.text
    assert m_py312["artifact_id"] in missing_rev.text
    assert "Revision 99" in missing_rev.text
    assert "No other revision or Scope entry was substituted." in missing_rev.text
    assert "3.12" not in missing_rev.text and "3.13" not in missing_rev.text

    # Attempting to compare against an entry from another Scope never exposes it.
    cross_scope = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope_a,
            "left_artifact": m_py311["artifact_id"],
            "left_revision": 1,
            "right_artifact": m_other_scope["artifact_id"],
            "right_revision": 1,
            "lang": "en",
        },
    )
    assert cross_scope.status_code == 404
    assert 'data-compare-unavailable="1"' in cross_scope.text
    assert m_other_scope["artifact_id"] in cross_scope.text
    assert "This project requires Python 3.11" not in cross_scope.text


def test_diff_preserves_chinese_punctuation_version_numbers_and_line_breaks(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Chinese multiline diff scope")["scope_id"]
    left_text = "服务运行环境：Python 3.11，依赖 uv 0.5.1。\n部署前必须执行检查。\n仅保留这一行。"  # noqa: RUF001
    right_text = "服务运行环境：Python 3.12，依赖 uv 0.5.1！\n部署前必须执行完整检查。\n新增说明行。"  # noqa: RUF001

    diff = diff_memory_texts(left_text, right_text)
    assert diff.identical is False
    assert len(diff.rows) == 3
    assert any(seg.kind == "remove" and seg.text == "3.11" for seg in diff.rows[0].left.segments)
    assert any(seg.kind == "add" and seg.text == "3.12" for seg in diff.rows[0].right.segments)
    assert any(seg.kind == "remove" and seg.text == "。" for seg in diff.rows[0].left.segments)
    assert any(seg.kind == "add" and seg.text == "！" for seg in diff.rows[0].right.segments)  # noqa: RUF001
    assert any(seg.kind == "add" and seg.text == "完整" for seg in diff.rows[1].right.segments)

    m1 = _create_memory(dashboard, scope, left_text, kind="fact")
    m2 = _create_memory(dashboard, scope, right_text, kind="fact")
    response = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope,
            "left_artifact": m1["artifact_id"],
            "left_revision": 1,
            "right_artifact": m2["artifact_id"],
            "right_revision": 1,
            "lang": "zh",
        },
    )
    assert response.status_code == 200, response.text
    assert "存在正文差异" in response.text
    assert '<del class="memory-compare-del">3.11</del>' in response.text
    assert '<ins class="memory-compare-ins">3.12</ins>' in response.text
    assert '<ins class="memory-compare-ins">完整</ins>' in response.text
    assert '<del class="memory-compare-del">。</del>' in response.text
    assert '<ins class="memory-compare-ins">！</ins>' in response.text  # noqa: RUF001
    assert response.text.count('<tr class="memory-compare-row') == 3


def test_empty_result_is_distinct_from_failed_search_and_retry_uses_single_bounded_call() -> None:
    scope = "scope-controlled"
    long_text = "Python 3.11 requirement " + ("detail " * 1300)
    assert len(long_text) > MAX_SIMILAR_QUERY_LENGTH

    memories = {
        (scope, "mem-start", 1): {"kind": "fact", "text": long_text},
        (scope, "mem-other", 2): {"kind": "decision", "text": "Python 3.12 requirement detail."},
    }
    states = {
        (scope, "mem-start"): {
            "artifact": {"family": "atomic-memory", "artifact_id": "mem-start", "revision": 1},
            "state": "active",
            "state_version": 0,
            "merged_into_id": None,
        },
    }
    mode = {"behavior": "empty"}

    def handle_search(body: dict[str, Any]) -> JSONResponse:
        if mode["behavior"] == "empty":
            return JSONResponse({"mode": "text", "hits": []})
        if mode["behavior"] == "fail":
            return JSONResponse({"error": {"code": "service_unavailable"}}, status_code=503)
        return JSONResponse({
            "mode": "text",
            "hits": [
                {
                    "memory": {
                        "artifact": {"family": "atomic-memory", "artifact_id": "mem-start", "revision": 2},
                        "kind": "fact",
                        "text": "updated self should be excluded",
                        "state": "active",
                        "state_version": 1,
                        "merged_into_id": None,
                    },
                    "score": 0.016,
                    "matched_by": ["text"],
                },
                {
                    "memory": {
                        "artifact": {"family": "atomic-memory", "artifact_id": "mem-other", "revision": 2},
                        "kind": "decision",
                        "text": "Python 3.12 requirement detail.",
                        "state": "active",
                        "state_version": 0,
                        "merged_into_id": None,
                    },
                    "score": 0.015,
                    "matched_by": ["text"],
                },
            ],
        })

    app, search_calls = _mock_dashboard_app(memories=memories, states=states, search_handler=handle_search)
    with TestClient(app) as client:
        # 1. Empty search result: distinct empty state, visible shortened-query notice, bounded single call.
        empty_res = client.get(
            "/dashboard/notes/similar",
            params={"scope": scope, "artifact": "mem-start", "revision": 1, "lang": "en"},
        )
        assert empty_res.status_code == 200
        assert 'data-similar-empty="1"' in empty_res.text
        assert 'data-similar-error="1"' not in empty_res.text
        assert "data-similar-retry" not in empty_res.text
        assert 'data-query-shortened="1"' in empty_res.text
        assert f"of {len(long_text.strip())} characters" in empty_res.text
        assert len(search_calls) == 1
        assert search_calls[0]["scope_id"] == scope
        assert search_calls[0]["mode"] == "text"
        assert search_calls[0]["limit"] == 6
        assert len(search_calls[0]["query"]) <= MAX_SIMILAR_QUERY_LENGTH

        # 2. Failed search: distinct failure state with Retry button.
        mode["behavior"] = "fail"
        failed_res = client.get(
            "/dashboard/notes/similar",
            params={"scope": scope, "artifact": "mem-start", "revision": 1, "lang": "en"},
        )
        assert failed_res.status_code == 503
        assert 'data-similar-error="1"' in failed_res.text
        assert 'data-similar-empty="1"' not in failed_res.text
        assert "data-similar-retry" in failed_res.text
        assert len(search_calls) == 2

        # 3. Retry after recovery executes one bounded search and returns deduplicated suggestion.
        mode["behavior"] = "ok"
        retry_res = client.get(
            "/dashboard/notes/similar",
            params={"scope": scope, "artifact": "mem-start", "revision": 1, "lang": "en"},
        )
        assert retry_res.status_code == 200
        assert len(search_calls) == 3
        assert search_calls[2]["mode"] == "text"
        assert search_calls[2]["limit"] == 6
        assert 'data-hit-artifact="mem-other"' in retry_res.text
        assert 'data-hit-artifact="mem-start"' not in retry_res.text


def test_searching_and_comparing_are_strictly_read_only(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Read-only verification scope")["scope_id"]
    m1 = _create_memory(dashboard, scope, "Database migrations require explicit approval for Python 3.11.")
    m2 = _create_memory(dashboard, scope, "Database migrations require explicit approval for Python 3.12.")

    # Attach tags to m1 so we verify tags remain untouched as well.
    initial_tags = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{m1['artifact_id']}/tags")
    assert initial_tags.status_code == 200, initial_tags.text
    tag_res = dashboard.put(
        f"/v1/scopes/{scope}/artifacts/atomic-memory/{m1['artifact_id']}/tags",
        headers={"If-Match": initial_tags.headers["ETag"]},
        json={"tags": ["environment", "python"]},
    )
    assert tag_res.status_code == 200, tag_res.text

    def snapshot(artifact_id: str) -> dict[str, Any]:
        head = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}").json()
        state = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/state").json()
        tags = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/tags").json()
        return {"head": head, "state": state, "tags": tags}

    before_m1 = snapshot(m1["artifact_id"])
    before_m2 = snapshot(m2["artifact_id"])

    sim = dashboard.get(
        "/dashboard/notes/similar",
        params={"scope": scope, "artifact": m1["artifact_id"], "revision": 1, "lang": "en"},
    )
    assert sim.status_code == 200
    cmp = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope,
            "left_artifact": m1["artifact_id"],
            "left_revision": 1,
            "right_artifact": m2["artifact_id"],
            "right_revision": 1,
            "lang": "en",
        },
    )
    assert cmp.status_code == 200

    assert snapshot(m1["artifact_id"]) == before_m1
    assert snapshot(m2["artifact_id"]) == before_m2


def test_signed_in_dashboard_session_flow_without_credentials_in_scripts(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Session cookie compare scope")["scope_id"]
    m1 = _create_memory(dashboard, scope, "CI runtime targets Python 3.11 on Linux.")
    m2 = _create_memory(dashboard, scope, "CI runtime targets Python 3.12 on Linux.")
    token = dashboard.headers["Authorization"].removeprefix("Bearer ")

    # Use a fresh client with NO Authorization header — only the Dashboard login session cookie.
    with TestClient(dashboard.app) as browser:
        # Unauthenticated requests are rejected with 401.
        assert (
            browser.get(
                "/dashboard/notes/similar",
                params={"scope": scope, "artifact": m1["artifact_id"], "revision": 1},
            ).status_code
            == 401
        )
        assert (
            browser.get(
                "/dashboard/notes/compare",
                params={
                    "scope": scope,
                    "left_artifact": m1["artifact_id"],
                    "left_revision": 1,
                    "right_artifact": m2["artifact_id"],
                    "right_revision": 1,
                },
            ).status_code
            == 401
        )

        # Sign in through the Dashboard session endpoint.
        sign_in = browser.post(
            "/dashboard/session",
            data={"token": token},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert sign_in.status_code == 303
        assert "powercontext_dashboard_token=" in sign_in.headers["set-cookie"]

        # Complete the full flow with only the session cookie.
        detail = browser.get(
            "/dashboard/notes",
            params={"scope": scope, "artifact": m1["artifact_id"], "revision": 1, "lang": "en"},
        )
        assert detail.status_code == 200
        assert token not in detail.text
        assert "Authorization" not in detail.text

        js_asset = browser.get("/dashboard/static/memory-compare.js")
        assert js_asset.status_code == 200
        assert token not in js_asset.text
        assert "Bearer" not in js_asset.text
        assert "powercontext_dashboard_token" not in js_asset.text
        assert "credentials: 'same-origin'" in js_asset.text

        sim = browser.get(
            "/dashboard/notes/similar",
            params={"scope": scope, "artifact": m1["artifact_id"], "revision": 1, "lang": "en"},
        )
        assert sim.status_code == 200
        assert token not in sim.text
        assert f'data-hit-artifact="{m2["artifact_id"]}"' in sim.text

        # Extract the actual compare URL rendered in the HTML fragment and follow it.
        marker = 'data-compare-url="'
        assert marker in sim.text
        raw_url = unescape(sim.text.split(marker, 1)[1].split('"', 1)[0])
        parsed = urlsplit(raw_url)
        assert parsed.path == "/dashboard/notes/compare"
        assert parse_qs(parsed.query)["right_artifact"] == [m2["artifact_id"]]

        compared = browser.get(raw_url)
        assert compared.status_code == 200
        assert token not in compared.text
        assert '<del class="memory-compare-del">3.11</del>' in compared.text
        assert '<ins class="memory-compare-ins">3.12</ins>' in compared.text

        # Signing out / losing session immediately revokes access to both endpoints.
        browser.cookies.clear()
        assert browser.get(raw_url).status_code == 401
        assert (
            browser.get(
                "/dashboard/notes/similar",
                params={"scope": scope, "artifact": m1["artifact_id"], "revision": 1},
            ).status_code
            == 401
        )


def test_artifact_only_grant_hides_action_and_denies_scope_search_and_compare(tmp_path) -> None:
    async def scenario() -> None:
        async with _server(tmp_path) as (app, client, _access):
            app.include_router(dashboard_router, prefix="/dashboard")
            scope_id = await _scope(client)
            created = await client.post(
                f"/v1/scopes/{scope_id}/artifacts",
                json={
                    "family": "atomic-memory",
                    "content": {
                        "schema": "powercontext.atomic-memory.v1",
                        "kind": "fact",
                        "text": "Private project uses Python 3.11.",
                    },
                },
            )
            assert created.status_code == 201, created.text
            m1 = created.json()
            created_two = await client.post(
                f"/v1/scopes/{scope_id}/artifacts",
                json={
                    "family": "atomic-memory",
                    "content": {
                        "schema": "powercontext.atomic-memory.v1",
                        "kind": "fact",
                        "text": "Private project uses Python 3.12.",
                    },
                },
            )
            assert created_two.status_code == 201, created_two.text
            m2 = created_two.json()

            # Grant reader ONLY access to m1 (no scope.read).
            await _grant(
                client, scope_id, "reader", "artifact.viewer", _resource(scope_id, "atomic-memory", m1["artifact_id"])
            )
            reader_headers = {"Authorization": "Bearer reader"}

            detail = await client.get(
                "/dashboard/notes",
                headers=reader_headers,
                params={"scope": scope_id, "artifact": m1["artifact_id"], "revision": 1, "lang": "en"},
            )
            assert detail.status_code == 200, detail.text
            assert "Private project uses Python 3.11." in detail.text
            # Record-only view must NOT expose Scope-wide similar search.
            assert "data-memory-compare" not in detail.text

            # Direct calls to similar/compare are denied with 403 access-lost markers.
            sim_denied = await client.get(
                "/dashboard/notes/similar",
                headers=reader_headers,
                params={"scope": scope_id, "artifact": m1["artifact_id"], "revision": 1, "lang": "en"},
            )
            assert sim_denied.status_code == 403
            assert 'data-similar-access-lost="1"' in sim_denied.text

            cmp_denied = await client.get(
                "/dashboard/notes/compare",
                headers=reader_headers,
                params={
                    "scope": scope_id,
                    "left_artifact": m1["artifact_id"],
                    "left_revision": 1,
                    "right_artifact": m2["artifact_id"],
                    "right_revision": 1,
                    "lang": "en",
                },
            )
            assert cmp_denied.status_code == 403
            assert 'data-compare-access-lost="1"' in cmp_denied.text
            assert "Python 3.12" not in cmp_denied.text

            # Grant scope.viewer to another user, verify compare works, then revoke and verify access loss.
            binding = await _grant(client, scope_id, "member", "scope.viewer")
            member_headers = {"Authorization": "Bearer member"}
            allowed_cmp = await client.get(
                "/dashboard/notes/compare",
                headers=member_headers,
                params={
                    "scope": scope_id,
                    "left_artifact": m1["artifact_id"],
                    "left_revision": 1,
                    "right_artifact": m2["artifact_id"],
                    "right_revision": 1,
                    "lang": "en",
                },
            )
            assert allowed_cmp.status_code == 200, allowed_cmp.text
            assert '<ins class="memory-compare-ins">3.12</ins>' in allowed_cmp.text

            revoked = await client.post(
                "/v1/access/bindings/revoke",
                json={
                    "binding_id": binding["binding_id"],
                    "expected_version": binding["version"],
                    "idempotency_key": "revoke-member-scope-viewer",
                },
            )
            assert revoked.status_code == 200, revoked.text
            revoked_cmp = await client.get(
                "/dashboard/notes/compare",
                headers=member_headers,
                params={
                    "scope": scope_id,
                    "left_artifact": m1["artifact_id"],
                    "left_revision": 1,
                    "right_artifact": m2["artifact_id"],
                    "right_revision": 1,
                    "lang": "en",
                },
            )
            assert revoked_cmp.status_code == 403
            assert 'data-compare-access-lost="1"' in revoked_cmp.text
            assert "Python 3.12" not in revoked_cmp.text

    asyncio.run(scenario())


@pytest.mark.parametrize("left_rev,right_rev", [("0", "1"), ("abc", "1"), ("1", "-2")])
def test_invalid_compare_and_same_artifact_requests_return_422(
    dashboard: TestClient, left_rev: str, right_rev: str
) -> None:
    scope = create_scope(dashboard, "Validation compare scope")["scope_id"]
    m1 = _create_memory(dashboard, scope, "Python 3.11 validation check.")

    bad_rev = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope,
            "left_artifact": m1["artifact_id"],
            "left_revision": left_rev,
            "right_artifact": "other-id",
            "right_revision": right_rev,
            "lang": "en",
        },
    )
    assert bad_rev.status_code == 422

    same_artifact = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope,
            "left_artifact": m1["artifact_id"],
            "left_revision": 1,
            "right_artifact": m1["artifact_id"],
            "right_revision": 1,
            "lang": "en",
        },
    )
    assert same_artifact.status_code == 422
    assert "two different memory revisions" in same_artifact.text


def test_compare_header_preserves_artifact_id_case_against_tabler_uppercase(dashboard: TestClient) -> None:
    scope = "scope-case"
    left_id = "art_Ab12cD"
    right_id = "art_Xy98zW"
    memories = {
        (scope, left_id, 1): {"kind": "fact", "text": "Use Python 3.11."},
        (scope, right_id, 1): {"kind": "decision", "text": "Use Python 3.12."},
    }
    app, _ = _mock_dashboard_app(
        memories=memories,
        states={},
        search_handler=lambda _body: JSONResponse({"mode": "text", "hits": []}),
    )
    with TestClient(app) as client:
        response = client.get(
            "/dashboard/notes/compare",
            params={
                "scope": scope,
                "left_artifact": left_id,
                "left_revision": 1,
                "right_artifact": right_id,
                "right_revision": 1,
                "lang": "en",
            },
        )
        assert response.status_code == 200, response.text
        assert f'<code class="memory-compare-artifact-id">{left_id}</code>' in response.text
        assert f'<code class="memory-compare-artifact-id">{right_id}</code>' in response.text

    css_res = dashboard.get("/dashboard/static/layout.css")
    assert css_res.status_code == 200
    assert ".memory-compare-table thead th.memory-compare-col-head" in css_res.text
    assert ".memory-compare-artifact-id { text-transform: none;" in css_res.text


def test_diff_and_panel_visibly_represent_line_ending_changes(dashboard: TestClient) -> None:
    crlf_vs_lf = diff_memory_texts("alpha\r\nbeta", "alpha\nbeta")
    assert crlf_vs_lf.identical is False
    assert crlf_vs_lf.changed_lines == 1
    assert len(crlf_vs_lf.rows) == 2
    assert crlf_vs_lf.rows[0].changed is True
    assert crlf_vs_lf.rows[0].left.marker == "-"
    assert crlf_vs_lf.rows[0].right.marker == "+"
    assert crlf_vs_lf.rows[0].left.segments == (
        DiffSegment("same", "alpha"),
        DiffSegment("remove", "CRLF", is_line_ending=True),
    )
    assert crlf_vs_lf.rows[0].right.segments == (
        DiffSegment("same", "alpha"),
        DiffSegment("add", "LF", is_line_ending=True),
    )
    assert crlf_vs_lf.rows[1].changed is False

    trailing_eol = diff_memory_texts("alpha\n", "alpha")
    assert trailing_eol.identical is False
    assert trailing_eol.changed_lines == 1
    assert trailing_eol.rows[0].left.segments == (
        DiffSegment("same", "alpha"),
        DiffSegment("remove", "LF", is_line_ending=True),
    )
    assert trailing_eol.rows[0].right.segments == (DiffSegment("same", "alpha"),)

    cr_vs_lf = diff_memory_texts("alpha\rbeta", "alpha\nbeta")
    assert cr_vs_lf.identical is False
    assert cr_vs_lf.rows[0].left.segments[-1] == DiffSegment("remove", "CR", is_line_ending=True)
    assert cr_vs_lf.rows[0].right.segments[-1] == DiffSegment("add", "LF", is_line_ending=True)

    identical_crlf = diff_memory_texts("alpha\r\nbeta", "alpha\r\nbeta")
    assert identical_crlf.identical is True
    assert identical_crlf.changed_lines == 0
    assert all(not row.changed for row in identical_crlf.rows)
    assert all(not seg.is_line_ending for row in identical_crlf.rows for seg in row.left.segments + row.right.segments)

    aligned = diff_memory_texts("alpha\r\nINSERTED\r\nbeta\r\ngamma", "alpha\nbeta\ngamma")
    assert aligned.identical is False
    assert aligned.removed_lines == 1
    assert aligned.changed_lines == 2
    assert len(aligned.rows) == 4
    assert aligned.rows[1].left.segments == (DiffSegment("remove", "INSERTED"),)
    assert aligned.rows[1].right.kind == "empty"
    assert aligned.rows[2].left.segments[0] == DiffSegment("same", "beta")
    assert aligned.rows[2].right.segments[0] == DiffSegment("same", "beta")
    assert aligned.rows[3].changed is False

    scope = create_scope(dashboard, "Line ending diff scope")["scope_id"]
    m_crlf = _create_memory(dashboard, scope, "Line one\r\nLine two")
    m_lf = _create_memory(dashboard, scope, "Line one\nLine two")
    response = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope,
            "left_artifact": m_crlf["artifact_id"],
            "left_revision": 1,
            "right_artifact": m_lf["artifact_id"],
            "right_revision": 1,
            "lang": "en",
        },
    )
    assert response.status_code == 200, response.text
    assert 'data-compare-changed="1"' in response.text
    assert '<tr class="memory-compare-row is-changed">' in response.text
    assert '<del class="memory-compare-del memory-compare-eol" data-line-ending="CRLF">CRLF</del>' in response.text
    assert '<ins class="memory-compare-ins memory-compare-eol" data-line-ending="LF">LF</ins>' in response.text


def test_memory_compare_script_clears_all_layouts_on_access_loss_and_clears_feedback_on_close() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute memory-compare.js")
    script_path = Path(__file__).resolve().parents[1] / "src/powercontext/server/dashboard/static/memory-compare.js"
    harness = r"""
const fs = require('node:fs');
const assert = require('node:assert/strict');

function attrToDatasetKey(name) {
  return name.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
}

function selectorAttr(selector) {
  const match = selector.match(/^\[([a-z0-9-]+)\]$/i);
  if (!match) throw new Error(`Unsupported selector: ${selector}`);
  return match[1];
}

class FakeElement {
  constructor(tagName, attrs = {}) {
    this.tagName = tagName.toUpperCase();
    this.attrs = {};
    this.dataset = {};
    this.children = [];
    this.parentNode = null;
    this.textContent = '';
    this.hidden = false;
    this.disabled = false;
    this.isConnected = true;
    this.listeners = new Map();
    for (const [key, value] of Object.entries(attrs)) {
      this.setAttribute(key, value);
    }
  }

  setAttribute(name, value) {
    const str = String(value);
    this.attrs[name] = str;
    if (name.startsWith('data-')) {
      this.dataset[attrToDatasetKey(name)] = str;
    }
  }

  removeAttribute(name) {
    delete this.attrs[name];
    if (name.startsWith('data-')) {
      delete this.dataset[attrToDatasetKey(name)];
    }
  }

  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
  }

  appendChild(child) {
    if (child && child.isFragment) {
      for (const item of child.children) this.appendChild(item);
      return child;
    }
    child.parentNode = this;
    child.isConnected = this.isConnected;
    this.children.push(child);
    return child;
  }

  replaceChildren(...nodes) {
    for (const child of this.children) child.parentNode = null;
    this.children = [];
    for (const node of nodes) this.appendChild(node);
  }

  contains(target) {
    let cur = target;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode;
    }
    return false;
  }

  matches(selector) {
    return selector.split(',').some(part => {
      const attr = selectorAttr(part.trim());
      return Object.prototype.hasOwnProperty.call(this.attrs, attr);
    });
  }

  closest(selector) {
    let cur = this;
    while (cur) {
      if (cur.matches(selector)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }

  querySelectorAll(selector) {
    const found = [];
    const walk = node => {
      for (const child of node.children) {
        if (child.matches(selector)) found.push(child);
        walk(child);
      }
    };
    walk(this);
    return found;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }

  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }

  click() {
    let cur = this;
    const event = { target: this, preventDefault() {} };
    while (cur) {
      for (const fn of cur.listeners.get('click') || []) fn(event);
      cur = cur.parentNode;
    }
  }
}

function parseMiniFragment(html) {
  const fragment = { isFragment: true, children: [] };
  const root = new FakeElement('div');
  const dataAttrs = [...html.matchAll(/data-([a-z0-9-]+)="([^"]*)"/gi)];
  for (const [, name, value] of dataAttrs) {
    root.setAttribute(`data-${name}`, value);
  }
  if (html.includes('data-similar-fragment')) {
    root.setAttribute('data-similar-fragment', '');
    const btnA = new FakeElement('button', {
      'data-compare-trigger': '',
      'data-compare-url': '/dashboard/notes/compare?right=A',
      'aria-pressed': 'false',
    });
    const btnB = new FakeElement('button', {
      'data-compare-trigger': '',
      'data-compare-url': '/dashboard/notes/compare?right=B',
      'aria-pressed': 'false',
    });
    root.appendChild(btnA);
    root.appendChild(btnB);
  }
  if (html.includes('data-compare-fragment')) {
    root.setAttribute('data-compare-fragment', '');
    const closeBtn = new FakeElement('button', { 'data-compare-close': '' });
    root.appendChild(closeBtn);
  }
  fragment.children.push(root);
  fragment.querySelector = sel => (root.matches(sel) ? root : root.querySelector(sel));
  return fragment;
}

function makeCompareRoot(scope) {
  const root = new FakeElement('section', {
    'data-memory-compare': '',
    'data-scope': scope,
    'data-artifact': 'art_1',
    'data-revision': '1',
    'data-similar-url': `/dashboard/notes/similar?scope=${scope}`,
    'data-loading': 'Searching similar...',
    'data-error': 'Search failed',
    'data-denied': 'Access lost',
    'data-retry': 'Retry',
    'data-compare-loading': 'Loading comparison...',
    'data-compare-error': 'Compare failed',
  });
  const searchBtn = new FakeElement('button', { 'data-similar-search': '' });
  const feedback = new FakeElement('p', { 'data-similar-feedback': '' });
  feedback.hidden = true;
  const results = new FakeElement('div', { 'data-similar-results': '' });
  const panel = new FakeElement('div', { 'data-compare-panel': '' });
  root.appendChild(searchBtn);
  root.appendChild(feedback);
  root.appendChild(results);
  root.appendChild(panel);
  return { root, searchBtn, feedback, results, panel };
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const flush = () => new Promise(resolve => setTimeout(resolve, 0));

const wide = makeCompareRoot('scope-1');
const narrow = makeCompareRoot('scope-1');
const otherScope = makeCompareRoot('scope-2');
const allRoots = [wide.root, narrow.root, otherScope.root];
const docListeners = new Map();

global.location = { href: 'http://testserver/dashboard/notes', pathname: '/dashboard/notes' };
global.document = {
  querySelectorAll(selector) {
    if (selector === '[data-memory-compare]') return allRoots;
    return [];
  },
  createElement(tag) {
    if (tag === 'template') {
      const tpl = { content: null };
      Object.defineProperty(tpl, 'innerHTML', {
        set(html) {
          tpl.content = parseMiniFragment(html);
        },
      });
      return tpl;
    }
    return new FakeElement(tag);
  },
  addEventListener(type, fn) {
    if (!docListeners.has(type)) docListeners.set(type, []);
    docListeners.get(type).push(fn);
  },
};

const fetchQueue = [];
global.fetch = (url, opts) => {
  const next = fetchQueue.shift();
  assert.ok(next, `Unexpected fetch: ${url}`);
  return next(url, opts);
};

eval(fs.readFileSync(process.argv[1], 'utf8'));
for (const fn of docListeners.get('DOMContentLoaded') || []) fn();

const similarHtml = scope =>
  `<div data-similar-fragment data-scope="${scope}" data-artifact="art_1" data-revision="1"></div>`;
const compareHtml = scope =>
  `<section data-compare-fragment data-scope="${scope}" data-left-artifact="art_1" data-left-revision="1"></section>`;
const compareAccessLostHtml = scope =>
  `<section data-compare-fragment data-scope="${scope}" data-left-artifact="art_1" data-left-revision="1" data-compare-access-lost="1"></section>`;

(async () => {
  // Scenario 1: Open suggestions & comparison in wide layout, start a pending compare in wide,
  // then get a 401 from narrow search. Both layouts (and other scopes on 401) must clear and abort pending reads.
  fetchQueue.push(async () => ({ status: 200, text: async () => similarHtml('scope-1') }));
  wide.searchBtn.click();
  await flush();
  assert.equal(wide.results.children.length, 1);

  fetchQueue.push(async () => ({ status: 200, text: async () => compareHtml('scope-1') }));
  const wideCompareBtns = wide.results.querySelectorAll('[data-compare-trigger]');
  wideCompareBtns[0].click();
  await flush();
  assert.equal(wide.panel.children.length, 1);

  const pendingWideCompare = deferred();
  let wideCompareAborted = false;
  fetchQueue.push((_url, opts) => {
    opts.signal.addEventListener('abort', () => {
      wideCompareAborted = true;
    });
    return pendingWideCompare.promise;
  });
  wideCompareBtns[1].click();

  fetchQueue.push(async () => ({ status: 200, text: async () => similarHtml('scope-2') }));
  otherScope.searchBtn.click();
  await flush();
  assert.equal(otherScope.results.children.length, 1);

  fetchQueue.push(async () => ({ status: 401, text: async () => 'unauthorized' }));
  narrow.searchBtn.click();
  await flush();

  assert.equal(wideCompareAborted, true);
  assert.equal(narrow.results.children.length, 0);
  assert.equal(narrow.panel.children.length, 0);
  assert.equal(narrow.feedback.textContent, 'Access lost');
  assert.equal(wide.results.children.length, 0);
  assert.equal(wide.panel.children.length, 0);
  assert.equal(wide.feedback.textContent, 'Access lost');
  assert.equal(otherScope.results.children.length, 0);

  // Even if wide's late response resolves after abort, it must not repopulate the cleared panel.
  pendingWideCompare.resolve({ status: 200, text: async () => compareHtml('scope-1') });
  await flush();
  assert.equal(wide.panel.children.length, 0);

  // Scenario 2: 403 / access-lost fragment from narrow compare clears wide for same scope,
  // aborts wide's pending search, and leaves otherScope intact.
  fetchQueue.push(async () => ({ status: 200, text: async () => similarHtml('scope-1') }));
  wide.searchBtn.click();
  fetchQueue.push(async () => ({ status: 200, text: async () => similarHtml('scope-1') }));
  narrow.searchBtn.click();
  fetchQueue.push(async () => ({ status: 200, text: async () => similarHtml('scope-2') }));
  otherScope.searchBtn.click();
  await flush();

  fetchQueue.push(async () => ({ status: 200, text: async () => compareHtml('scope-1') }));
  wide.results.querySelectorAll('[data-compare-trigger]')[0].click();
  await flush();
  assert.equal(wide.panel.children.length, 1);

  const pendingWideSearch = deferred();
  let wideSearchAborted = false;
  fetchQueue.push((_url, opts) => {
    opts.signal.addEventListener('abort', () => {
      wideSearchAborted = true;
    });
    return pendingWideSearch.promise;
  });
  wide.searchBtn.click();

  fetchQueue.push(async () => ({ status: 404, text: async () => compareAccessLostHtml('scope-1') }));
  narrow.results.querySelectorAll('[data-compare-trigger]')[0].click();
  await flush();

  assert.equal(wideSearchAborted, true);
  assert.equal(wide.results.children.length, 0);
  assert.equal(wide.panel.children.length, 0);
  assert.equal(wide.feedback.textContent, 'Access lost');
  assert.equal(narrow.results.children.length, 0);
  assert.equal(narrow.panel.children.length, 0);
  assert.equal(narrow.feedback.textContent, 'Access lost');
  assert.equal(otherScope.results.children.length, 1);

  pendingWideSearch.resolve({ status: 200, text: async () => similarHtml('scope-1') });
  await flush();
  assert.equal(wide.results.children.length, 0);

  // Scenario 3: Load comparison A, start pending comparison B, close panel A before B finishes.
  // Loading feedback must clear immediately and stay cleared after B settles.
  fetchQueue.push(async () => ({ status: 200, text: async () => similarHtml('scope-1') }));
  wide.searchBtn.click();
  await flush();

  fetchQueue.push(async () => ({ status: 200, text: async () => compareHtml('scope-1') }));
  const buttons = wide.results.querySelectorAll('[data-compare-trigger]');
  buttons[0].click();
  await flush();
  assert.equal(wide.panel.children.length, 1);
  assert.equal(wide.feedback.hidden, true);

  const pendingCompareB = deferred();
  let compareBAborted = false;
  fetchQueue.push((_url, opts) => {
    opts.signal.addEventListener('abort', () => {
      compareBAborted = true;
    });
    return pendingCompareB.promise;
  });
  buttons[1].click();
  assert.equal(wide.feedback.textContent, 'Loading comparison...');
  assert.equal(wide.feedback.hidden, false);

  const closeBtn = wide.panel.querySelector('[data-compare-close]');
  assert.ok(closeBtn);
  closeBtn.click();

  assert.equal(compareBAborted, true);
  assert.equal(wide.panel.children.length, 0);
  assert.equal(buttons[0].getAttribute('aria-pressed'), 'false');
  assert.equal(buttons[1].getAttribute('aria-pressed'), 'false');
  assert.equal(wide.feedback.textContent, '');
  assert.equal(wide.feedback.hidden, true);

  pendingCompareB.reject(new Error('aborted'));
  await flush();
  assert.equal(wide.panel.children.length, 0);
  assert.equal(wide.feedback.textContent, '');
  assert.equal(wide.feedback.hidden, true);

  // Scenario 4: Closing a panel while a search is still in-flight preserves the search loading status.
  fetchQueue.push(async () => ({ status: 200, text: async () => compareHtml('scope-1') }));
  buttons[0].click();
  await flush();
  const pendingSearch = deferred();
  fetchQueue.push(() => pendingSearch.promise);
  wide.searchBtn.click();
  assert.equal(wide.feedback.textContent, 'Searching similar...');
  wide.panel.querySelector('[data-compare-close]').click();
  assert.equal(wide.panel.children.length, 0);
  assert.equal(wide.feedback.textContent, 'Searching similar...');
  assert.equal(wide.feedback.hidden, false);
  pendingSearch.resolve({ status: 200, text: async () => similarHtml('scope-1') });
  await flush();
  assert.equal(wide.feedback.textContent, '');
  assert.equal(wide.feedback.hidden, true);

  console.log(JSON.stringify({ ok: true }));
})().catch(error => {
  console.error(error);
  process.exit(1);
});
"""
    result = subprocess.run(
        [node, "-e", harness, str(script_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert json.loads(result.stdout.strip()) == {"ok": True}
