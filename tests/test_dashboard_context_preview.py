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

"""Verify Dashboard context preview contract, validation, receipt projection, and access control."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from powercontext.builtin.authz import PrincipalRef
from powercontext.builtin.runtime.receipt import (
    OmittedGroup,
    PreparedContextReceipt,
    RecallRound,
    RerankConfig,
    RerankGroup,
    RetrievalEvidence,
    SearchGroup,
)
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.context_preview import (
    MAX_QUERY_LENGTH,
    PreviewValidationError,
    build_prepare_request,
    classify_empty_result,
    project_prepare_response,
    validate_preview_payload,
)
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.dashboard.preferences import CATALOGS
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard

STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "powercontext" / "server" / "dashboard" / "static"
SAME_ORIGIN = {"Origin": "http://testserver"}


def _make_receipt(
    *,
    content: str | None = None,
    requested_max_bytes: int = 4096,
    searches: tuple[SearchGroup, ...] = (),
    omitted: tuple[OmittedGroup, ...] = (),
    rounds: tuple[RecallRound, ...] = (RecallRound(round=0, outcome="completed", retained=True),),
    reranks: tuple[RerankGroup, ...] = (),
    rerank_configs: tuple[RerankConfig, ...] = (),
) -> PreparedContextReceipt:
    used_bytes = 0 if content is None else len(content.encode("utf-8"))
    digest = None if content is None else "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
    return PreparedContextReceipt(
        receipt_id=str(uuid4()),
        query_digest="sha256:" + "a" * 64,
        content_digest=digest,
        requested_max_bytes=requested_max_bytes,
        used_bytes=used_bytes,
        truncated=False,
        non_deterministic=False,
        retrieval=RetrievalEvidence(
            rounds=rounds,
            searches=searches,
            rerank_configs=rerank_configs,
            reranks=reranks,
        ),
        selected=(),
        omitted=omitted,
        stages=(),
    )


def test_i18n_catalog_parity_and_xss_safe_static_js() -> None:
    assert set(CATALOGS["en"]) == set(CATALOGS["zh"])
    preview_keys = [key for key in CATALOGS["en"] if key.startswith("preview_") or key == "context-preview"]
    assert len(preview_keys) >= 40
    for key in preview_keys:
        assert CATALOGS["en"][key].strip()
        assert CATALOGS["zh"][key].strip()

    for filename in ("context-preview-state.js", "context-preview.js"):
        source = (STATIC_DIR / filename).read_text(encoding="utf-8")
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            assert forbidden not in source, f"{forbidden} must not appear in {filename}"


@pytest.mark.parametrize("language", ["en", "zh"])
def test_opening_preview_page_makes_zero_prepare_calls_and_exposes_no_credentials(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    scope = create_scope(dashboard, "Preview read-only open")["scope_id"]
    token = dashboard.headers["Authorization"].removeprefix("Bearer ")
    original_send = DashboardAPI.send

    async def forbid_prepare(self: DashboardAPI, method: str, path: str, *args: Any, **kwargs: Any) -> httpx.Response:
        assert path != "/v1/context/prepare"
        return await original_send(self, method, path, *args, **kwargs)

    monkeypatch.setattr(DashboardAPI, "send", forbid_prepare)

    response = dashboard.get("/dashboard/context-preview", params={"scope": scope, "lang": language})
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert CATALOGS[language]["context-preview"] in response.text
    assert CATALOGS[language]["preview_disclosure"] in response.text
    assert "data-context-preview" in response.text
    assert 'hx-boost="false"' in response.text
    assert token not in response.text


@pytest.mark.parametrize(
    ("payload", "expected_field", "expected_code"),
    [
        ({"scope_id": "s1", "query": "", "families": ["memory"], "max_bytes": 4096}, "query", "query_required"),
        ({"scope_id": "s1", "query": "   \n\t ", "families": ["memory"], "max_bytes": 4096}, "query", "query_required"),
        (
            {"scope_id": "s1", "query": "x" * (MAX_QUERY_LENGTH + 1), "families": ["memory"], "max_bytes": 4096},
            "query",
            "query_too_long",
        ),
        ({"scope_id": "s1", "query": "hello", "families": [], "max_bytes": 4096}, "families", "families_required"),
        (
            {"scope_id": "s1", "query": "hello", "families": ["atomic-memory"], "max_bytes": 4096},
            "families",
            "invalid_family",
        ),
        (
            {"scope_id": "s1", "query": "hello", "families": ["memory"], "max_bytes": None},
            "max_bytes",
            "budget_required",
        ),
        (
            {"scope_id": "s1", "query": "hello", "families": ["memory"], "max_bytes": True},
            "max_bytes",
            "budget_invalid",
        ),
        (
            {"scope_id": "s1", "query": "hello", "families": ["memory"], "max_bytes": 512.5},
            "max_bytes",
            "budget_invalid",
        ),
        (
            {"scope_id": "s1", "query": "hello", "families": ["memory"], "max_bytes": "4096"},
            "max_bytes",
            "budget_invalid",
        ),
        ({"scope_id": "s1", "query": "hello", "families": ["memory"], "max_bytes": -512}, "max_bytes", "budget_range"),
        ({"scope_id": "s1", "query": "hello", "families": ["memory"], "max_bytes": 511}, "max_bytes", "budget_range"),
        ({"scope_id": "s1", "query": "hello", "families": ["memory"], "max_bytes": 32769}, "max_bytes", "budget_range"),
        (
            {"scope_id": "s1", "query": "hello", "families": ["memory"], "max_bytes": 4096, "extra": 1},
            "form",
            "invalid_request",
        ),
    ],
)
def test_validation_rejects_invalid_inputs_without_calling_prepare(
    dashboard: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
    expected_field: str,
    expected_code: str,
) -> None:
    with pytest.raises(PreviewValidationError) as exc_info:
        validate_preview_payload(payload)
    assert exc_info.value.fields[expected_field] == expected_code

    calls = 0

    async def fail_if_called(self: DashboardAPI, *args: Any, **kwargs: Any) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise AssertionError

    monkeypatch.setattr(DashboardAPI, "send", fail_if_called)
    response = dashboard.post("/dashboard/context-preview/run", json=payload, headers=SAME_ORIGIN)
    assert response.status_code == 422
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["error"]["fields"][expected_field] == expected_code
    assert calls == 0


def test_cross_origin_and_missing_origin_are_rejected(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "CSRF preview")["scope_id"]
    body = {"scope_id": scope, "query": "budget", "families": ["memory"], "max_bytes": 4096}

    missing = dashboard.post("/dashboard/context-preview/run", json=body)
    assert missing.status_code == 403
    assert missing.headers["Cache-Control"] == "no-store"
    assert missing.json()["error"]["code"] == "cross_origin_request"

    foreign = dashboard.post("/dashboard/context-preview/run", json=body, headers={"Origin": "https://evil.example"})
    assert foreign.status_code == 403
    assert foreign.headers["Cache-Control"] == "no-store"
    assert foreign.json()["error"]["code"] == "cross_origin_request"


def test_family_mapping_fixed_order_and_memory_vs_atomic_memory(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Family mapping")["scope_id"]
    assert (
        dashboard.post(
            "/v1/memory/remember",
            json={"scope_id": scope, "kind": "fact", "text": "Rollback playbook uses blue-green switch."},
        ).status_code
        == 200
    )

    captured_requests: list[dict[str, Any]] = []
    original_send = DashboardAPI.send

    async def spy_send(
        self: DashboardAPI,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        if path == "/v1/context/prepare" and payload is not None:
            captured_requests.append(payload)
        return await original_send(self, method, path, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", spy_send)

    # Pass families out of order with duplicates; builder must canonicalize and map memory -> atomic-memory.
    response = dashboard.post(
        "/dashboard/context-preview/run",
        json={
            "scope_id": scope,
            "query": "rollback playbook",
            "families": ["topic-memory", "profile", "experience", "memory", "memory"],
            "max_bytes": 4096,
        },
        headers=SAME_ORIGIN,
    )
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert len(captured_requests) == 1

    sent = captured_requests[0]
    assert sent["scope_id"] == scope
    assert sent["query"] == "rollback playbook"
    assert sent["max_bytes"] == 4096
    assert sent["include_receipt"] is True
    assert sent["assembly"] == {
        "format": "markdown",
        "sections": [
            {"family": "memory", "limit": 3},
            {"family": "experience", "limit": 2},
            {"family": "profile", "limit": 1},
            {"family": "topic-memory", "limit": 2},
        ],
    }

    body = response.json()
    assert body["status"] == "ready"
    assert body["receipt_status"] == "available"
    assert body["actual_utf8_bytes"] == len(body["content"].encode("utf-8"))
    assert body["requested_max_bytes"] == 4096
    selected = body["receipt"]["selected"]
    assert len(selected) == 1
    assert selected[0]["kind"] == "atomic-memory"
    assert selected[0]["family"] == "atomic-memory"
    assert selected[0]["revision"] == 1
    assert selected[0]["truncated"] is False
    assert selected[0]["url"].startswith("/dashboard/notes?")


def test_real_4096_vs_512_budget_comparison_with_two_memories_of_different_lengths(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Budget comparison")["scope_id"]
    short_memory = "Release checklist: verify migrations before rollout (检查迁移 🚀)."
    long_memory = (
        "Release checklist detailed runbook: "
        + "confirm schema version compatibility, validate rollback scripts, verify staging traffic, " * 12
        + "and record the deployment window."
    )
    for text in (short_memory, long_memory):
        created = dashboard.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text})
        assert created.status_code == 200, created.text

    large = dashboard.post(
        "/dashboard/context-preview/run",
        json={"scope_id": scope, "query": "release checklist", "families": ["memory"], "max_bytes": 4096},
        headers=SAME_ORIGIN,
    )
    assert large.status_code == 200, large.text
    large_data = large.json()
    assert large_data["status"] == "ready"
    assert large_data["receipt_status"] == "available"
    assert short_memory in large_data["content"]
    assert "Release checklist detailed runbook:" in large_data["content"]
    # Exact UTF-8 bytes must strictly exceed Python character count due to CJK and emoji.
    assert large_data["actual_utf8_bytes"] == len(large_data["content"].encode("utf-8"))
    assert large_data["actual_utf8_bytes"] > len(large_data["content"])
    assert large_data["actual_utf8_bytes"] <= 4096
    assert len(large_data["receipt"]["selected"]) == 2

    small = dashboard.post(
        "/dashboard/context-preview/run",
        json={"scope_id": scope, "query": "release checklist", "families": ["memory"], "max_bytes": 512},
        headers=SAME_ORIGIN,
    )
    assert small.status_code == 200, small.text
    small_data = small.json()
    assert small_data["requested_max_bytes"] == 512
    assert small_data["receipt_status"] == "available"
    assert small_data["actual_utf8_bytes"] <= 512
    if small_data["status"] == "empty":
        assert small_data["content"] is None
        assert small_data["actual_utf8_bytes"] == 0
        assert small_data["receipt"]["selected"] == []
        reasons = {group["reason"] for group in small_data["receipt"]["omitted"]}
        assert reasons & {"no_fitting_truncation", "below_min_bytes"}
        assert small_data["empty_explanation"]["kind"] == "budget_omitted"
    else:
        assert len(small_data["receipt"]["selected"]) < len(large_data["receipt"]["selected"])


def test_response_without_receipt_preserves_verbatim_text_and_makes_no_omission_assumptions(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "No receipt preview")["scope_id"]
    verbatim = "# Verbatim 上下文 🚀\n<script>alert('xss')</script>\n  trailing space "

    async def return_without_receipt(
        self: DashboardAPI, method: str, path: str, payload: dict[str, Any] | None = None, headers: Any = None
    ) -> httpx.Response:
        assert path == "/v1/context/prepare"
        return httpx.Response(
            200,
            json={
                "schema": "powercontext.prepared-context.v1",
                "status": "ready",
                "content": verbatim,
                "content_bytes": len(verbatim.encode("utf-8")),
            },
            headers={"X-PowerContext-Request-ID": "req-no-receipt"},
        )

    monkeypatch.setattr(DashboardAPI, "send", return_without_receipt)
    response = dashboard.post(
        "/dashboard/context-preview/run",
        json={"scope_id": scope, "query": "test", "families": ["memory"], "max_bytes": 4096},
        headers=SAME_ORIGIN,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ready"
    assert data["content"] == verbatim
    assert data["actual_utf8_bytes"] == len(verbatim.encode("utf-8"))
    assert data["receipt_status"] == "unavailable"
    assert data["receipt"] is None
    assert data["request_id"] == "req-no-receipt"


def test_tampered_receipt_marks_receipt_invalid_while_preserving_verbatim_text() -> None:
    req = validate_preview_payload({"scope_id": "s1", "query": "q", "families": ["memory"], "max_bytes": 4096})
    content = "Exact returned text"
    bad_receipt = _make_receipt(content="Different text").model_dump(mode="json", by_alias=True)
    projected = project_prepare_response(
        req,
        {
            "schema": "powercontext.prepared-context.v1",
            "status": "ready",
            "content": content,
            "content_bytes": len(content.encode("utf-8")),
            "receipt": bad_receipt,
        },
    )
    assert projected["content"] == content
    assert projected["actual_utf8_bytes"] == len(content.encode("utf-8"))
    assert projected["receipt_status"] == "invalid"
    assert projected["receipt"] is None


def test_receipt_mismatched_requested_max_bytes_marks_receipt_invalid() -> None:
    req = validate_preview_payload({"scope_id": "s1", "query": "q", "families": ["memory"], "max_bytes": 4096})
    content = "Exact returned text"
    mismatched_receipt = _make_receipt(content=content, requested_max_bytes=512).model_dump(mode="json", by_alias=True)
    projected = project_prepare_response(
        req,
        {
            "schema": "powercontext.prepared-context.v1",
            "status": "ready",
            "content": content,
            "content_bytes": len(content.encode("utf-8")),
            "receipt": mismatched_receipt,
        },
    )
    assert projected["content"] == content
    assert projected["actual_utf8_bytes"] == len(content.encode("utf-8"))
    assert projected["receipt_status"] == "invalid"
    assert projected["receipt"] is None


def test_empty_response_classification_matrix() -> None:
    families = frozenset({"atomic-memory"})

    # 1. No receipt -> unknown (never claims no matches or budget omission)
    assert classify_empty_result(None, families) == {"kind": "unknown", "reasons": []}

    # 2. Budget omission (no_fitting_truncation)
    budget_receipt = _make_receipt(
        requested_max_bytes=512,
        searches=(
            SearchGroup(
                round=0, family="atomic-memory", mode="fts", outcome="completed", fallback_reason="none", count=1
            ),
        ),
        omitted=(OmittedGroup(family="atomic-memory", reason="no_fitting_truncation", count=2),),
    )
    assert classify_empty_result(budget_receipt, families) == {
        "kind": "budget_omitted",
        "reasons": [{"family": "atomic-memory", "reason": "no_fitting_truncation", "count": 2}],
    }

    # 3. Non-budget exclusion (rerank_not_selected) -> candidates_omitted, NOT no_matches
    rerank_omitted = _make_receipt(
        searches=(
            SearchGroup(
                round=0, family="atomic-memory", mode="fts", outcome="completed", fallback_reason="none", count=1
            ),
        ),
        omitted=(OmittedGroup(family="atomic-memory", reason="rerank_not_selected", count=3),),
    )
    assert classify_empty_result(rerank_omitted, families) == {
        "kind": "candidates_omitted",
        "reasons": [{"family": "atomic-memory", "reason": "rerank_not_selected", "count": 3}],
    }

    # 4. True no matches: completed search + not_retrieved for every requested family, no failures
    no_matches_receipt = _make_receipt(
        searches=(
            SearchGroup(
                round=0, family="atomic-memory", mode="fts", outcome="completed", fallback_reason="none", count=1
            ),
        ),
        omitted=(OmittedGroup(family="atomic-memory", reason="not_retrieved", count=1),),
    )
    assert classify_empty_result(no_matches_receipt, families) == {"kind": "no_matches", "reasons": []}

    # 5. Search failed or not_run even with not_retrieved -> unknown (never claims no matches!)
    failed_search_receipt = _make_receipt(
        searches=(
            SearchGroup(round=0, family="atomic-memory", mode="fts", outcome="failed", fallback_reason="none", count=1),
        ),
        omitted=(OmittedGroup(family="atomic-memory", reason="not_retrieved", count=1),),
    )
    assert classify_empty_result(failed_search_receipt, families) == {"kind": "unknown", "reasons": []}

    not_run_receipt = _make_receipt(
        searches=(
            SearchGroup(
                round=0, family="atomic-memory", mode="none", outcome="not_run", fallback_reason="none", count=1
            ),
        ),
        omitted=(OmittedGroup(family="atomic-memory", reason="not_retrieved", count=1),),
    )
    assert classify_empty_result(not_run_receipt, families) == {"kind": "unknown", "reasons": []}


def test_real_no_matches_empty_response_on_empty_scope(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Empty matches scope")["scope_id"]
    response = dashboard.post(
        "/dashboard/context-preview/run",
        json={"scope_id": scope, "query": "nonexistent topic zebra", "families": ["memory"], "max_bytes": 4096},
        headers=SAME_ORIGIN,
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "empty"
    assert data["content"] is None
    assert data["actual_utf8_bytes"] == 0
    assert data["receipt_status"] == "available"
    assert data["empty_explanation"] == {"kind": "no_matches", "reasons": []}


def test_denied_401_403_and_service_failure_5xx_are_distinct_from_empty(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Auth and error distinction")["scope_id"]
    payload = {"scope_id": scope, "query": "budget", "families": ["memory"], "max_bytes": 4096}

    # 401: missing credentials (rejected at Dashboard auth middleware with Cache-Control: no-store)
    original_auth = dashboard.headers.pop("Authorization")
    try:
        unauth = dashboard.post("/dashboard/context-preview/run", json=payload, headers=SAME_ORIGIN)
        assert unauth.status_code == 401
        assert unauth.headers["Cache-Control"] == "no-store"
        assert "prepared" not in unauth.text.lower() or "token" in unauth.text.lower()
    finally:
        dashboard.headers["Authorization"] = original_auth

    # 403: authenticated principal without scope.read permission
    auth_provider = cast(FastAPI, dashboard.app).state.authentication_provider
    with monkeypatch.context() as restricted:
        restricted.setattr(auth_provider, "_principal", PrincipalRef(type="user", id="preview-denied-user"))
        forbidden = dashboard.post("/dashboard/context-preview/run", json=payload, headers=SAME_ORIGIN)
        assert forbidden.status_code == 403
        assert forbidden.headers["Cache-Control"] == "no-store"
        assert "error" in forbidden.json()

    # 422 from upstream without per-field details preserves status, code, and request_id
    async def fail_upstream_422(self: DashboardAPI, *args: Any, **kwargs: Any) -> httpx.Response:
        return httpx.Response(
            422,
            json={"error": {"code": "invalid_request"}},
            headers={"X-PowerContext-Request-ID": "req-422-upstream"},
        )

    monkeypatch.setattr(DashboardAPI, "send", fail_upstream_422)
    upstream_422 = dashboard.post("/dashboard/context-preview/run", json=payload, headers=SAME_ORIGIN)
    assert upstream_422.status_code == 422
    assert upstream_422.headers["Cache-Control"] == "no-store"
    assert upstream_422.json()["error"] == {"code": "invalid_request", "request_id": "req-422-upstream"}

    # 503: upstream failure
    async def fail_503(self: DashboardAPI, *args: Any, **kwargs: Any) -> httpx.Response:
        raise ReadError(503, "service_unavailable", "req-503")

    monkeypatch.setattr(DashboardAPI, "send", fail_503)
    unavailable = dashboard.post("/dashboard/context-preview/run", json=payload, headers=SAME_ORIGIN)
    assert unavailable.status_code == 503
    assert unavailable.headers["Cache-Control"] == "no-store"
    assert unavailable.json()["error"] == {"code": "service_unavailable", "request_id": "req-503"}

    # 502: malformed 200 payload
    async def bad_200(self: DashboardAPI, *args: Any, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, json={"status": "ready", "content": None, "content_bytes": 0})

    monkeypatch.setattr(DashboardAPI, "send", bad_200)
    malformed = dashboard.post("/dashboard/context-preview/run", json=payload, headers=SAME_ORIGIN)
    assert malformed.status_code == 502
    assert malformed.headers["Cache-Control"] == "no-store"
    assert malformed.json()["error"]["code"] == "invalid_response"


def test_build_prepare_request_pure_contract() -> None:
    req = validate_preview_payload({
        "scope_id": "project:demo",
        "query": "How should we roll back?",
        "families": ["profile", "memory"],
        "max_bytes": 2048,
    })
    assert build_prepare_request(req) == {
        "scope_id": "project:demo",
        "query": "How should we roll back?",
        "max_bytes": 2048,
        "include_receipt": True,
        "assembly": {
            "format": "markdown",
            "sections": [
                {"family": "memory", "limit": 3},
                {"family": "profile", "limit": 1},
            ],
        },
    }
