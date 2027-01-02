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

"""Verify Dashboard similar-memory search and exact-revision side-by-side comparison."""

from __future__ import annotations

import asyncio
from time import perf_counter
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from powercontext.server.dashboard import memory_compare
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard


def _remember(client: TestClient, scope: str, text: str, *, kind: str = "constraint") -> dict[str, Any]:
    response = client.post(
        "/v1/memory/remember",
        json={"scope_id": scope, "kind": kind, "text": text},
    )
    assert response.status_code == 200, response.text
    return response.json()["records"][0]


def _update_memory(
    client: TestClient, scope: str, artifact_id: str, text: str, *, kind: str = "constraint"
) -> dict[str, Any]:
    path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}"
    current = client.get(path)
    assert current.status_code == 200, current.text
    updated = client.put(
        path,
        headers={"If-Match": current.headers["etag"]},
        json={"content": {"kind": kind, "text": text}},
    )
    assert updated.status_code == 200, updated.text
    return updated.json()


def test_prepare_search_query_respects_limit_and_reports_truncation() -> None:
    short_query, short_truncated = memory_compare.prepare_search_query("  Python 3.11 required.  ")
    assert short_query == "Python 3.11 required."
    assert short_truncated is False

    overlong = "Python 3.11 " * 900
    assert len(overlong) > memory_compare.SIMILAR_QUERY_MAX_LENGTH
    trimmed, was_truncated = memory_compare.prepare_search_query(overlong)
    assert was_truncated is True
    assert 1 <= len(trimmed) <= memory_compare.SIMILAR_QUERY_MAX_LENGTH


def test_side_by_side_diff_preserves_versions_punctuation_line_breaks_and_unicode() -> None:
    left = "Project requires Python 3.11 in CI.\n中文说明\uff1a默认部署在杭州集群。"
    right = "Project requires Python 3.12 in CI!\n中文说明\uff1a默认部署在上海集群。"
    rows = memory_compare.build_side_by_side_diff(left, right)
    assert len(rows) == 2

    first_left = rows[0]["left"]
    first_right = rows[0]["right"]
    assert first_left["marker"] == "-"
    assert first_right["marker"] == "+"
    assert {"kind": "remove", "text": "3.11"} in first_left["segments"]
    assert {"kind": "add", "text": "3.12"} in first_right["segments"]
    assert {"kind": "remove", "text": "."} in first_left["segments"]
    assert {"kind": "add", "text": "!"} in first_right["segments"]

    second_left = rows[1]["left"]
    second_right = rows[1]["right"]
    assert {"kind": "remove", "text": "杭州"} in second_left["segments"]
    assert {"kind": "add", "text": "上海"} in second_right["segments"]
    assert "".join(seg["text"] for seg in second_left["segments"]) == "中文说明\uff1a默认部署在杭州集群。"
    assert "".join(seg["text"] for seg in second_right["segments"]) == "中文说明\uff1a默认部署在上海集群。"


def test_detail_view_shows_similar_action_only_for_active_memory_without_auto_search(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Similar UI gating")["scope_id"]
    active = _remember(dashboard, scope, "Project requires Python 3.11.")
    active_ref = active["artifact"]
    forgotten = _remember(dashboard, scope, "Legacy Python 3.9 note.")
    forgotten_ref = forgotten["artifact"]
    forget_resp = dashboard.post(
        "/v1/atomic-memory/lifecycle",
        json={
            "scope_id": scope,
            "state": "forgotten",
            "target": {"artifact": forgotten_ref, "state_version": forgotten["state_version"]},
        },
    )
    assert forget_resp.status_code == 200, forget_resp.text

    search_calls: list[str] = []
    original_read = DashboardAPI.read

    async def spy_read(self: DashboardAPI, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if path == "/v1/atomic-memory/search":
            search_calls.append(path)
        return await original_read(self, path, payload)

    monkeypatch.setattr(DashboardAPI, "read", spy_read)

    active_page = dashboard.get(
        "/dashboard/notes",
        params={
            "scope": scope,
            "artifact": active_ref["artifact_id"],
            "revision": active_ref["revision"],
            "lang": "en",
        },
    )
    assert active_page.status_code == 200
    assert "data-memory-similar" in active_page.text
    assert "Find similar memories" in active_page.text
    assert search_calls == []

    forgotten_page = dashboard.get(
        "/dashboard/notes",
        params={
            "scope": scope,
            "note_state": "forgotten",
            "artifact": forgotten_ref["artifact_id"],
            "revision": forgotten_ref["revision"],
            "lang": "en",
        },
    )
    assert forgotten_page.status_code == 200
    assert "data-memory-similar" not in forgotten_page.text

    inactive_api = dashboard.get(
        "/dashboard/notes/similar",
        params={"scope": scope, "artifact": forgotten_ref["artifact_id"], "revision": forgotten_ref["revision"]},
    )
    assert inactive_api.status_code == 409
    assert inactive_api.headers["cache-control"] == "no-store"
    assert inactive_api.json()["error"]["code"] == "memory_not_active"


def test_similar_search_is_bounded_text_mode_excludes_self_all_revisions_dedupes_and_isolates_scope(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope_a = create_scope(dashboard, "Similar Scope A")["scope_id"]
    scope_b = create_scope(dashboard, "Similar Scope B")["scope_id"]

    start = _remember(dashboard, scope_a, "Project requires Python 3.11 for runtime builds.")
    start_id = start["artifact"]["artifact_id"]
    # Revise the starting memory so rev 1 is historical while rev 2 is current.
    _update_memory(dashboard, scope_a, start_id, "Project requires Python 3.11 for runtime builds and tests.")

    peers: list[str] = []
    for minor in ("3.12", "3.13", "3.10", "3.11", "3.14", "3.15"):
        rec = _remember(dashboard, scope_a, f"Project requires Python {minor} for runtime builds.")
        peers.append(rec["artifact"]["artifact_id"])

    other_scope_rec = _remember(dashboard, scope_b, "Project requires Python 3.11 for runtime builds.")
    other_scope_id = other_scope_rec["artifact"]["artifact_id"]

    captured: list[tuple[str, dict[str, Any] | None]] = []
    original_read = DashboardAPI.read

    async def spy_read(self: DashboardAPI, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if path == "/v1/atomic-memory/search":
            captured.append((path, payload))
        return await original_read(self, path, payload)

    monkeypatch.setattr(DashboardAPI, "read", spy_read)

    # Search from historical revision 1 of the active starting memory.
    response = dashboard.get(
        "/dashboard/notes/similar",
        params={"scope": scope_a, "artifact": start_id, "revision": 1, "lang": "en"},
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert len(captured) == 1
    assert captured[0][1] == {
        "scope_id": scope_a,
        "query": "Project requires Python 3.11 for runtime builds.",
        "mode": "text",
        "limit": 6,
    }

    body = response.json()
    assert body["scope"] == scope_a
    assert body["query_truncated"] is False
    candidates = body["candidates"]
    assert 1 <= len(candidates) <= 5
    candidate_ids = [item["artifact_id"] for item in candidates]
    assert start_id not in candidate_ids
    assert other_scope_id not in candidate_ids
    assert len(candidate_ids) == len(set(candidate_ids))
    for item in candidates:
        assert item["preview"]
        parsed = urlsplit(item["href"])
        assert parsed.path == "/dashboard/notes"
        params = parse_qs(parsed.query)
        assert params["scope"] == [scope_a]
        assert params["artifact"] == [item["artifact_id"]]
        assert params["revision"] == [str(item["revision"])]


def test_filter_similar_candidates_discards_inactive_foreign_self_and_duplicates() -> None:
    hits = [
        {
            "memory": {
                "artifact": {"family": "atomic-memory", "artifact_id": "art_self", "revision": 3},
                "state": "active",
                "kind": "fact",
                "text": "self newer rev",
            }
        },
        {
            "memory": {
                "artifact": {"family": "atomic-memory", "artifact_id": "art_forgotten", "revision": 1},
                "state": "forgotten",
                "kind": "fact",
                "text": "inactive hit",
            }
        },
        {
            "memory": {
                "scope_id": "scope-other",
                "artifact": {"family": "atomic-memory", "artifact_id": "art_foreign", "revision": 1},
                "state": "active",
                "kind": "fact",
                "text": "foreign scope hit",
            }
        },
        {
            "memory": {
                "artifact": {"family": "atomic-memory", "artifact_id": "art_one", "revision": 2},
                "state": "active",
                "kind": "constraint",
                "text": "first occurrence",
            }
        },
        {
            "memory": {
                "artifact": {"family": "atomic-memory", "artifact_id": "art_one", "revision": 1},
                "state": "active",
                "kind": "constraint",
                "text": "duplicate artifact",
            }
        },
    ]
    filtered = memory_compare.filter_similar_candidates(
        hits,
        source_artifact_id="art_self",
        scope="scope-current",
        language="en",
        period="7d",
        labels={"constraint": "Constraint"},
    )
    assert [item["artifact_id"] for item in filtered] == ["art_one"]
    assert filtered[0]["revision"] == 2
    assert filtered[0]["kind_label"] == "Constraint"


def test_similar_search_reports_truncation_notice_when_exceeding_limit(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Truncated query")["scope_id"]
    first = _remember(dashboard, scope, "Python 3.11 environment requirement with extra trailing details.")
    _remember(dashboard, scope, "Python 3.12 environment requirement.")
    monkeypatch.setattr(memory_compare, "SIMILAR_QUERY_MAX_LENGTH", 20)

    response = dashboard.get(
        "/dashboard/notes/similar",
        params={"scope": scope, "artifact": first["artifact"]["artifact_id"], "revision": 1, "lang": "en"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["query_truncated"] is True
    assert body["query_limit"] == 20


def test_compare_reads_exact_selected_revisions_after_candidate_update_and_blocks_cross_scope(
    dashboard: TestClient,
) -> None:
    scope_a = create_scope(dashboard, "Compare Scope A")["scope_id"]
    scope_b = create_scope(dashboard, "Compare Scope B")["scope_id"]

    left = _remember(dashboard, scope_a, "Service requires Python 3.11.", kind="constraint")
    right = _remember(dashboard, scope_a, "Service requires Python 3.12.", kind="fact")
    same_text = _remember(dashboard, scope_a, "Service requires Python 3.11.", kind="constraint")
    foreign = _remember(dashboard, scope_b, "Service requires Python 3.12.", kind="fact")

    left_id = left["artifact"]["artifact_id"]
    right_id = right["artifact"]["artifact_id"]
    same_id = same_text["artifact"]["artifact_id"]
    foreign_id = foreign["artifact"]["artifact_id"]

    # Update right candidate to revision 2 AFTER selection of revision 1.
    _update_memory(dashboard, scope_a, right_id, "Service requires Python 3.13.", kind="fact")

    # Comparing exact revision 1 MUST still return revision 1 ("Python 3.12"), not revision 2 ("Python 3.13").
    compared = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope_a,
            "left_artifact": left_id,
            "left_revision": 1,
            "right_artifact": right_id,
            "right_revision": 1,
            "lang": "en",
        },
    )
    assert compared.status_code == 200, compared.text
    assert compared.headers["cache-control"] == "no-store"
    payload = compared.json()
    assert payload["identical"] is False
    assert payload["left"]["artifact_id"] == left_id
    assert payload["left"]["revision"] == 1
    assert payload["left"]["kind"] == "constraint"
    assert payload["right"]["artifact_id"] == right_id
    assert payload["right"]["revision"] == 1
    assert payload["right"]["kind"] == "fact"
    assert payload["right"]["text"] == "Service requires Python 3.12."
    assert "3.13" not in payload["right"]["text"]

    # Identical text comparison under a different artifact_id.
    identical_resp = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope_a,
            "left_artifact": left_id,
            "left_revision": 1,
            "right_artifact": same_id,
            "right_revision": 1,
            "lang": "en",
        },
    )
    assert identical_resp.status_code == 200, identical_resp.text
    assert identical_resp.json()["identical"] is True

    # Missing revision MUST return 404 revision_unavailable (never substitute head).
    missing_rev = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope_a,
            "left_artifact": left_id,
            "left_revision": 1,
            "right_artifact": right_id,
            "right_revision": 99,
        },
    )
    assert missing_rev.status_code == 404
    assert missing_rev.json()["error"]["code"] == "revision_unavailable"

    # Cross-Scope artifact MUST return 404 (never expose another Scope).
    cross_scope = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope_a,
            "left_artifact": left_id,
            "left_revision": 1,
            "right_artifact": foreign_id,
            "right_revision": 1,
        },
    )
    assert cross_scope.status_code == 404
    assert "3.12" not in cross_scope.text

    # Same artifact_id is rejected with 422.
    same_artifact = dashboard.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope_a,
            "left_artifact": left_id,
            "left_revision": 1,
            "right_artifact": left_id,
            "right_revision": 1,
        },
    )
    assert same_artifact.status_code == 422
    assert same_artifact.json()["error"]["code"] == "same_memory"

    # Verify read-only: left rev 1 and right rev 2 remain completely unchanged.
    assert dashboard.get(f"/v1/scopes/{scope_a}/artifacts/atomic-memory/{left_id}").json()["revision"] == 1
    assert dashboard.get(f"/v1/scopes/{scope_a}/artifacts/atomic-memory/{right_id}").json()["revision"] == 2


def test_similar_and_compare_distinguish_empty_from_auth_and_service_errors(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Similar errors")["scope_id"]
    lonely = _remember(dashboard, scope, "Completely unique standalone memory entry.")
    lonely_id = lonely["artifact"]["artifact_id"]

    empty = dashboard.get(
        "/dashboard/notes/similar",
        params={"scope": scope, "artifact": lonely_id, "revision": 1, "lang": "en"},
    )
    assert empty.status_code == 200
    assert empty.json()["candidates"] == []

    # Unauthenticated request returns 401 with no-store.
    unauth = dashboard.get(
        "/dashboard/notes/similar",
        params={"scope": scope, "artifact": lonely_id, "revision": 1},
        headers={"Authorization": ""},
    )
    assert unauth.status_code == 401
    assert unauth.headers["cache-control"] == "no-store"

    # Simulated 503 search failure returns 503 (distinct from empty 200).
    original_read = DashboardAPI.read

    async def fail_search(self: DashboardAPI, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if path == "/v1/atomic-memory/search":
            raise ReadError(503, "service_unavailable")
        return await original_read(self, path, payload)

    monkeypatch.setattr(DashboardAPI, "read", fail_search)
    failed = dashboard.get(
        "/dashboard/notes/similar",
        params={"scope": scope, "artifact": lonely_id, "revision": 1},
    )
    assert failed.status_code == 503
    assert failed.headers["cache-control"] == "no-store"


def test_large_repetitive_diff_is_bounded_and_preserves_full_text() -> None:
    # 1. Single-line 8 KB+ repetitive text differing in the middle (affix trimming).
    prefix = "alpha beta " * 400
    suffix = " gamma delta" * 400
    left_single = f"{prefix}Python 3.11{suffix}"
    right_single = f"{prefix}Python 3.12{suffix}"
    start = perf_counter()
    rows_single = memory_compare.build_side_by_side_diff(left_single, right_single)
    assert perf_counter() - start < 0.2
    assert len(rows_single) == 1
    assert {"kind": "remove", "text": "3.11"} in rows_single[0]["left"]["segments"]
    assert {"kind": "add", "text": "3.12"} in rows_single[0]["right"]["segments"]
    assert "".join(seg["text"] for seg in rows_single[0]["left"]["segments"]) == left_single
    assert "".join(seg["text"] for seg in rows_single[0]["right"]["segments"]) == right_single

    # 2. Single-line 8 KB+ completely differing repetitive tokens exceeding cell budget.
    left_budget = "a b " * 2100
    right_budget = "c d " * 2100
    start = perf_counter()
    rows_budget = memory_compare.build_side_by_side_diff(left_budget, right_budget)
    assert perf_counter() - start < 0.2
    assert "".join(seg["text"] for seg in rows_budget[0]["left"]["segments"]) == left_budget
    assert "".join(seg["text"] for seg in rows_budget[0]["right"]["segments"]) == right_budget

    # 3. Multi-line repetitive text exceeding line cell budget while preserving affixes and full text.
    shared_head = ["header line"] * 20
    shared_tail = ["footer line"] * 20
    left_multi = "\n".join([*shared_head, *(["left a", "left b"] * 150), *shared_tail])
    right_multi = "\n".join([*shared_head, *(["right c", "right d"] * 150), *shared_tail])
    start = perf_counter()
    rows_multi = memory_compare.build_side_by_side_diff(left_multi, right_multi)
    assert perf_counter() - start < 0.2
    assert rows_multi[0]["left"]["kind"] == "equal"
    assert rows_multi[-1]["left"]["kind"] == "equal"
    reconstructed_left = "\n".join(
        "".join(seg["text"] for seg in row["left"]["segments"]) for row in rows_multi if row["left"] is not None
    )
    reconstructed_right = "\n".join(
        "".join(seg["text"] for seg in row["right"]["segments"]) for row in rows_multi if row["right"] is not None
    )
    assert reconstructed_left == left_multi
    assert reconstructed_right == right_multi


def test_cumulative_inline_budget_bounds_multiline_8kb_and_16kb_diffs_and_preserves_equal_rows() -> None:
    # 1. Multi-line 8 KB (32 lines x 125 "a " vs "b ") and 16 KB (64 lines x 125 "a " vs "b ").
    for line_count in (32, 64):
        left_text = "\n".join(f"line-{i}: " + ("a " * 125) for i in range(line_count))
        right_text = "\n".join(f"line-{i}: " + ("b " * 125) for i in range(line_count))
        start = perf_counter()
        rows = memory_compare.build_side_by_side_diff(left_text, right_text)
        assert perf_counter() - start < 0.2
        assert len(rows) == line_count
        reconstructed_left = "\n".join("".join(seg["text"] for seg in row["left"]["segments"]) for row in rows)
        reconstructed_right = "\n".join("".join(seg["text"] for seg in row["right"]["segments"]) for row in rows)
        assert reconstructed_left == left_text
        assert reconstructed_right == right_text

    # 2. Identical paired lines inside line-budget fallback emit kind="equal" and marker=" ".
    left_lines = [f"left-{i}" for i in range(300)]
    right_lines = [f"right-{i}" for i in range(300)]
    left_lines[150] = "identical middle line"
    right_lines[150] = "identical middle line"
    rows = memory_compare.build_side_by_side_diff("\n".join(left_lines), "\n".join(right_lines))
    assert rows[150]["left"]["kind"] == "equal"
    assert rows[150]["left"]["marker"] == " "
    assert rows[150]["right"]["kind"] == "equal"
    assert rows[150]["right"]["marker"] == " "
    assert rows[150]["left"]["segments"] == [{"kind": "equal", "text": "identical middle line"}]


def test_duplicate_query_params_rejected_with_422(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Dup params")["scope_id"]
    mem_a = _remember(dashboard, scope, "Memory A Python 3.11.")
    mem_b = _remember(dashboard, scope, "Memory B Python 3.12.")
    id_a = mem_a["artifact"]["artifact_id"]
    id_b = mem_b["artifact"]["artifact_id"]

    dup_similar = dashboard.get(
        f"/dashboard/notes/similar?scope={scope}&scope={scope}&artifact={id_a}&revision=1",
    )
    assert dup_similar.status_code == 422
    assert dup_similar.headers["cache-control"] == "no-store"
    assert dup_similar.json()["error"]["code"] == "invalid_request"

    dup_compare = dashboard.get(
        f"/dashboard/notes/compare?scope={scope}&left_artifact={id_a}&left_revision=1"
        f"&right_artifact={id_b}&right_revision=1&right_revision=2",
    )
    assert dup_compare.status_code == 422
    assert dup_compare.headers["cache-control"] == "no-store"
    assert dup_compare.json()["error"]["code"] == "invalid_request"


def test_resolve_compare_reads_propagates_cancelled_error_and_preserves_exception_type() -> None:
    with pytest.raises(asyncio.CancelledError):
        memory_compare._resolve_compare_reads(asyncio.CancelledError(), {"artifact_id": "a", "revision": 1})

    timeout_resp = memory_compare._resolve_compare_reads(TimeoutError("deadline"), {"artifact_id": "a", "revision": 1})
    assert not isinstance(timeout_resp, tuple)
    assert timeout_resp.status_code == 503
