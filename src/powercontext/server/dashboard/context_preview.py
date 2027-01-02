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

"""Explicit, opt-in Context Preview handler calling POST /v1/context/prepare."""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from powercontext.server.dashboard.api import DashboardAPI, ReadError

FAMILY_ORDER: tuple[str, ...] = ("memory", "experience", "profile", "topic-memory")
MIN_MAX_BYTES = 512
MAX_MAX_BYTES = 32768
DEFAULT_MAX_BYTES = 4096
MAX_QUERY_CHARS = 8192
_BUDGET_OMISSION_REASONS = frozenset({
    "below_min_bytes",
    "no_fitting_truncation",
})


class PreviewValidationError(ValueError):
    """Structured field error returned as HTTP 422 without executing preparation."""

    def __init__(self, field: str, code: str) -> None:
        super().__init__(code)
        self.field = field
        self.code = code


def validate_preview_payload(raw: object) -> tuple[str, str, list[str], int]:
    """Validate preview form payload strictly before calling /v1/context/prepare."""
    if not isinstance(raw, dict):
        raise PreviewValidationError("request", "invalid_request")
    scope_id = raw.get("scope_id")
    if not isinstance(scope_id, str) or not scope_id.strip() or len(scope_id) > 256:
        raise PreviewValidationError("scope_id", "missing_scope")
    query = raw.get("query")
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS:
        raise PreviewValidationError("query", "blank_query")
    families_raw = raw.get("families")
    if not isinstance(families_raw, list) or not families_raw:
        raise PreviewValidationError("families", "no_family_selected")
    if not all(isinstance(item, str) and item in FAMILY_ORDER for item in families_raw):
        raise PreviewValidationError("families", "invalid_family")
    chosen = set(families_raw)
    ordered_families = [family for family in FAMILY_ORDER if family in chosen]
    max_bytes = raw.get("max_bytes")
    if type(max_bytes) is not int or not (MIN_MAX_BYTES <= max_bytes <= MAX_MAX_BYTES):
        raise PreviewValidationError("max_bytes", "invalid_budget")
    return scope_id, query, ordered_families, max_bytes


def _extract_selected(receipt: dict[str, Any]) -> list[dict[str, Any]]:
    raw_items = receipt.get("selected")
    if not isinstance(raw_items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        address = item.get("artifact_address")
        if isinstance(address, dict) and isinstance(address.get("artifact"), dict):
            artifact = address["artifact"]
            out.append({
                "kind": str(item.get("kind") or artifact.get("family") or ""),
                "source_scope_id": str(address.get("scope_id") or ""),
                "artifact_id": str(artifact.get("artifact_id") or ""),
                "revision": artifact.get("revision"),
                "rendered_bytes": item.get("rendered_bytes"),
                "truncated": bool(item.get("truncated")),
            })
        elif isinstance(item.get("code_evidence"), dict):
            evidence = item["code_evidence"]
            out.append({
                "kind": "code",
                "source_scope_id": str(evidence.get("scope_id") or ""),
                "artifact_id": str(evidence.get("path") or ""),
                "revision": None,
                "rendered_bytes": item.get("rendered_bytes"),
                "truncated": bool(item.get("truncated")),
            })
    return out


def _extract_omitted(receipt: dict[str, Any]) -> list[dict[str, Any]]:
    raw_items = receipt.get("omitted")
    if not isinstance(raw_items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        out.append({
            "family": str(item.get("family") or ""),
            "reason": str(item.get("reason") or ""),
            "count": item.get("count", 0),
        })
    return out


def _extract_searches(receipt: dict[str, Any]) -> list[dict[str, Any]]:
    retrieval = receipt.get("retrieval")
    if not isinstance(retrieval, dict):
        return []
    raw_searches = retrieval.get("searches")
    if not isinstance(raw_searches, list):
        return []
    return [item for item in raw_searches if isinstance(item, dict)]


def _classify_empty_reason(
    receipt: dict[str, Any] | None,
    omitted: list[dict[str, Any]],
) -> str:
    if receipt is None:
        return "unknown"
    if any(str(item.get("reason") or "") in _BUDGET_OMISSION_REASONS for item in omitted):
        return "budget_omitted"
    if omitted:
        return "omitted"
    searches = _extract_searches(receipt)
    if searches and all(str(s.get("outcome") or "") == "completed" for s in searches):
        return "no_matches"
    return "unknown"


def _is_context_assembly_entry_limit(response: Any) -> bool:
    """Recognize Core's actionable total-entry limit rejection without leaking payloads."""
    try:
        payload = response.json()
    except (ValueError, AttributeError):
        return False
    if not isinstance(payload, dict):
        return False
    # Core may wrap the error envelope under an outer error object.\n    # Accept both the documented envelope and the legacy top-level shape.\n    candidates = [payload]\n    nested = payload.get("error")\n    if isinstance(nested, dict):\n        candidates.append(nested)\n    for candidate in candidates:\n        details = candidate.get("details")\n        if isinstance(details, dict) and details.get("reason") == "context-assembly-entry-limit":\n            return True\n        if candidate.get("reason") == "context-assembly-entry-limit":\n            return True\n    return False


def _build_preview_result(
    payload: dict[str, Any],
    *,
    requested_max_bytes: int,
    requested_families: list[str],
) -> dict[str, Any]:
    status = str(payload.get("status") or "empty")
    content = payload.get("content")
    exact_content = content if isinstance(content, str) else None
    content_bytes = payload.get("content_bytes")
    if type(content_bytes) is not int or content_bytes < 0:
        content_bytes = 0 if exact_content is None else len(exact_content.encode("utf-8"))
    raw_receipt = payload.get("receipt")
    receipt = raw_receipt if isinstance(raw_receipt, dict) else None
    selected = _extract_selected(receipt) if receipt is not None else []
    omitted = _extract_omitted(receipt) if receipt is not None else []
    empty_reason = _classify_empty_reason(receipt, omitted) if status == "empty" else None
    return {
        "outcome": status if status in {"ready", "empty"} else "empty",
        "content": exact_content,
        "content_bytes": content_bytes,
        "requested_max_bytes": requested_max_bytes,
        "requested_families": requested_families,
        "receipt_available": receipt is not None,
        "selected": selected,
        "omitted": omitted,
        "empty_reason": empty_reason,
    }


async def run_context_preview(api: DashboardAPI, request: Request) -> JSONResponse:
    """Validate and execute one explicit POST /v1/context/prepare call using the Dashboard session."""
    headers = {"Cache-Control": "no-store"}
    try:
        raw = json.loads(await request.body())
        scope_id, query, ordered_families, max_bytes = validate_preview_payload(raw)
    except json.JSONDecodeError:
        return JSONResponse(
            {"outcome": "validation_error", "field": "request", "code": "invalid_request"},
            status_code=422,
            headers=headers,
        )
    except PreviewValidationError as error:
        return JSONResponse(
            {"outcome": "validation_error", "field": error.field, "code": error.code},
            status_code=422,
            headers=headers,
        )

    prepare_body = {
        "scope_id": scope_id,
        "query": query,
        "max_bytes": max_bytes,
        "assembly": {"sections": [{"family": family, "limit": 1} for family in ordered_families]},
        "include_receipt": True,
    }
    try:
        response = await api.send("POST", "/v1/context/prepare", prepare_body)
    except ReadError as error:
        if error.status in {401, 403}:
            return JSONResponse({"outcome": "denied"}, status_code=error.status, headers=headers)
        return JSONResponse({"outcome": "error"}, status_code=503, headers=headers)

    if response.status_code in {401, 403}:
        return JSONResponse({"outcome": "denied"}, status_code=response.status_code, headers=headers)
    if response.status_code == 422 and _is_context_assembly_entry_limit(response):
        return JSONResponse(
            {
                "outcome": "validation_error",
                "field": "families",
                "code": "context_assembly_entry_limit",
            },
            status_code=422,
            headers=headers,
        )
    if response.status_code != 200:
        return JSONResponse({"outcome": "error"}, status_code=502, headers=headers)
    try:
        payload = response.json()
    except ValueError:
        return JSONResponse({"outcome": "error"}, status_code=502, headers=headers)
    if not isinstance(payload, dict):
        return JSONResponse({"outcome": "error"}, status_code=502, headers=headers)
    result = _build_preview_result(payload, requested_max_bytes=max_bytes, requested_families=ordered_families)
    return JSONResponse(result, status_code=200, headers=headers)
