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

"""Preview bounded context preparation for the current Scope on explicit submission."""

from __future__ import annotations

import hashlib
import json
from contextlib import suppress
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from powercontext.builtin.runtime.models import PreparedContext
from powercontext.builtin.runtime.receipt import PreparedContextReceipt
from powercontext.http._generated.models import PreparedContextReceipt as PublicReceipt
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.presenters import artifact_destination
from powercontext.server.dashboard.session import same_origin

MIN_BUDGET_BYTES = 512
MAX_BUDGET_BYTES = 32768
DEFAULT_BUDGET_BYTES = 8000
MAX_QUERY_CHARS = 8192
MAX_REQUEST_BODY_BYTES = 64 * 1024

# Fixed section order and default limits totaling 8 (matching default context_assembly_max_entries).
# Atomic Memory maps to "memory" in assembly.sections even when receipt items say "atomic-memory".
FAMILY_SPECS: tuple[tuple[str, int], ...] = (
    ("memory", 3),
    ("experience", 2),
    ("profile", 1),
    ("topic-memory", 2),
)
DEFAULT_MAX_ENTRIES = sum(limit for _, limit in FAMILY_SPECS)
VALID_FAMILIES = frozenset(family for family, _ in FAMILY_SPECS)
DEFAULT_FAMILIES: tuple[str, ...] = ("memory", "experience")

_REQUEST_TO_RECEIPT_FAMILY = {
    "memory": "atomic-memory",
    "experience": "experience",
    "profile": "profile",
    "topic-memory": "topic-memory",
}
_BUDGET_OMISSION_REASONS = frozenset({"no_fitting_truncation", "below_min_bytes"})


def _parse_budget(raw: Any) -> tuple[int | None, str | None]:
    if isinstance(raw, bool):
        return None, "invalid"
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None, "invalid"
        if text[0] in {"+", "-"}:
            digits = text[1:]
            if not digits or not digits.isascii() or not digits.isdecimal():
                return None, "invalid"
        elif not text.isascii() or not text.isdecimal():
            return None, "invalid"
        value = int(text)
    else:
        return None, "invalid"
    if not MIN_BUDGET_BYTES <= value <= MAX_BUDGET_BYTES:
        return None, "out_of_range"
    return value, None


def _parse_families(raw_families: Any) -> tuple[set[str], str | None]:
    if not isinstance(raw_families, list):
        return set(), "invalid"
    if not raw_families:
        return set(), "empty"
    selected: set[str] = set()
    for item in raw_families:
        if not isinstance(item, str) or item not in VALID_FAMILIES:
            return set(), "invalid"
        selected.add(item)
    return selected, None


def configured_max_entries(request: Request) -> int:
    """Return the active Runtime's configured context_assembly_max_entries policy."""
    application = getattr(request.app.state, "application", None)
    value = getattr(application, "context_assembly_max_entries", None)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return DEFAULT_MAX_ENTRIES


def fit_section_limits(
    selected_families: tuple[str, ...],
    max_entries: int = DEFAULT_MAX_ENTRIES,
) -> list[dict[str, Any]] | None:
    """Fit selected family section limits to max_entries while keeping defaults when they fit."""
    if max_entries < 1 or len(selected_families) > max_entries:
        return None
    spec_map = dict(FAMILY_SPECS)
    defaults = [spec_map[family] for family in selected_families]
    if sum(defaults) <= max_entries:
        return [{"family": family, "limit": limit} for family, limit in zip(selected_families, defaults, strict=True)]

    limits = [1] * len(selected_families)
    remaining = max_entries - len(selected_families)
    while remaining > 0:
        progressed = False
        for index, cap in enumerate(defaults):
            if limits[index] < cap and remaining > 0:
                limits[index] += 1
                remaining -= 1
                progressed = True
        if not progressed:
            break
    return [{"family": family, "limit": limit} for family, limit in zip(selected_families, limits, strict=True)]


def page_context(request: Request) -> dict[str, Any]:
    """Build template context for GET /dashboard/context-preview."""
    max_entries = configured_max_entries(request)
    return {
        "min_budget": MIN_BUDGET_BYTES,
        "max_budget": MAX_BUDGET_BYTES,
        "default_budget": DEFAULT_BUDGET_BYTES,
        "max_query_chars": MAX_QUERY_CHARS,
        "max_entries": max_entries,
        "default_total_entries": DEFAULT_MAX_ENTRIES,
        "family_specs": tuple((family, min(limit, max_entries)) for family, limit in FAMILY_SPECS),
        "default_families": DEFAULT_FAMILIES[:max_entries],
    }


def parse_preview_request(
    payload: Any,
    *,
    max_entries: int = DEFAULT_MAX_ENTRIES,
) -> tuple[dict[str, Any] | None, tuple[str, ...], dict[str, str]]:
    """Validate preview inputs and build an exact POST /v1/context/prepare payload."""
    if not isinstance(payload, dict):
        return None, (), {"request": "invalid"}
    errors: dict[str, str] = {}

    scope_id = payload.get("scope_id")
    if not isinstance(scope_id, str) or not scope_id.strip() or len(scope_id) > 256:
        errors["scope_id"] = "invalid"

    query = payload.get("query")
    if not isinstance(query, str) or not query.strip():
        errors["query"] = "blank"
    elif len(query) > MAX_QUERY_CHARS:
        errors["query"] = "too_long"

    selected_set, families_error = _parse_families(payload.get("families"))
    if families_error is not None:
        errors["families"] = families_error
    elif len(selected_set) > max_entries:
        errors["families"] = "too_many"

    budget, budget_error = _parse_budget(payload.get("max_bytes"))
    if budget_error is not None:
        errors["max_bytes"] = budget_error

    if errors or budget is None or not isinstance(scope_id, str) or not isinstance(query, str):
        return None, (), errors

    requested_families = tuple(family for family, _ in FAMILY_SPECS if family in selected_set)
    ordered_sections = fit_section_limits(requested_families, max_entries=max_entries)
    if ordered_sections is None:
        return None, (), {"families": "too_many"}
    prepare_payload = {
        "scope_id": scope_id,
        "query": query,
        "max_bytes": budget,
        "include_receipt": True,
        "assembly": {
            "format": "markdown",
            "sections": ordered_sections,
        },
    }
    return prepare_payload, requested_families, {}


def _validate_receipt(raw_receipt: Any, prepared: PreparedContext) -> PreparedContextReceipt:
    encoded = json.dumps(raw_receipt, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 8192:
        raise ValueError("receipt_oversized")
    PublicReceipt.model_validate_json(encoded)
    receipt = PreparedContextReceipt.model_validate_json(encoded)
    digest = (
        None if prepared.content is None else "sha256:" + hashlib.sha256(prepared.content.encode("utf-8")).hexdigest()
    )
    if (
        receipt.used_bytes != prepared.content_bytes
        or receipt.used_bytes > receipt.requested_max_bytes
        or receipt.content_digest != digest
    ):
        raise ValueError("receipt_mismatch")
    return receipt


def classify_empty_reason(
    receipt: PreparedContextReceipt | None,
    requested_families: tuple[str, ...],
) -> dict[str, Any]:
    """Explain an empty response only to the extent supported by the returned receipt."""
    if receipt is None:
        return {"kind": "unknown", "reasons": []}

    budget_reasons = list(
        dict.fromkeys(group.reason for group in receipt.omitted if group.reason in _BUDGET_OMISSION_REASONS)
    )
    if budget_reasons:
        return {"kind": "budget_omission", "reasons": budget_reasons}

    expected_families = {_REQUEST_TO_RECEIPT_FAMILY[family] for family in requested_families}
    completed_families = {search.family for search in receipt.retrieval.searches if search.outcome == "completed"}
    failed_families = {search.family for search in receipt.retrieval.searches if search.outcome == "failed"}
    omitted_reasons = {group.reason for group in receipt.omitted}
    not_retrieved_families = {group.family for group in receipt.omitted if group.reason == "not_retrieved"}
    if (
        not receipt.selected
        and expected_families
        and expected_families.issubset(completed_families)
        and not (expected_families & failed_families)
        and omitted_reasons == {"not_retrieved"}
        and expected_families.issubset(not_retrieved_families)
    ):
        return {"kind": "no_matches", "reasons": ["not_retrieved"]}

    return {"kind": "unknown", "reasons": []}


def _project_receipt(receipt: PreparedContextReceipt, ctx: dict[str, Any]) -> dict[str, Any]:
    selected: list[dict[str, Any]] = []
    for item in receipt.selected:
        if item.artifact_address is not None:
            ref = item.artifact_address.artifact.model_dump(mode="json")
            scope_id = item.artifact_address.scope_id
            selected.append({
                "kind": item.kind,
                "scope_id": scope_id,
                "family": ref["family"],
                "artifact_id": ref["artifact_id"],
                "revision": ref["revision"],
                "rendered_bytes": item.rendered_bytes,
                "truncated": item.truncated,
                "url": artifact_destination(ctx, ref, scope=scope_id),
            })
        elif item.code_evidence is not None:
            code = item.code_evidence
            selected.append({
                "kind": "code",
                "scope_id": code.scope_id,
                "path": code.path,
                "start_line": code.start_line,
                "end_line": code.end_line,
                "rendered_bytes": item.rendered_bytes,
                "truncated": item.truncated,
                "url": None,
            })

    omitted = [
        {
            "family": group.family,
            "reason": group.reason,
            "count": group.count,
        }
        for group in receipt.omitted
    ]
    return {
        "receipt_id": receipt.receipt_id,
        "requested_max_bytes": receipt.requested_max_bytes,
        "used_bytes": receipt.used_bytes,
        "truncated": receipt.truncated,
        "selected": selected,
        "omitted": omitted,
    }


def project_preview_response(
    raw: Any,
    *,
    scope_id: str,
    requested_families: tuple[str, ...],
    budget_bytes: int,
    request_id: str | None,
    ctx: dict[str, Any],
) -> dict[str, Any]:
    """Normalize a successful POST /v1/context/prepare payload without altering content."""
    if not isinstance(raw, dict):
        raise TypeError("unexpected_response")
    status = raw.get("status")
    content = raw.get("content")
    if status not in {"ready", "empty"}:
        raise ValueError("unexpected_status")
    if status == "ready" and not isinstance(content, str):
        raise ValueError("unexpected_content")
    if status == "empty" and content is not None and not isinstance(content, str):
        raise ValueError("unexpected_content")

    actual_bytes = 0 if content is None else len(content.encode("utf-8"))
    prepared = PreparedContext(status=status, content=content, content_bytes=actual_bytes)

    receipt: PreparedContextReceipt | None = None
    receipt_state = "missing"
    raw_receipt = raw.get("receipt")
    if raw_receipt is not None:
        try:
            receipt = _validate_receipt(raw_receipt, prepared)
            receipt_state = "available"
        except (ValueError, RecursionError):
            receipt = None
            receipt_state = "invalid"

    empty_reason = classify_empty_reason(receipt, requested_families) if status == "empty" else None
    return {
        "scope_id": scope_id,
        "status": status,
        "content": content,
        "content_bytes": actual_bytes,
        "budget_bytes": budget_bytes,
        "requested_families": list(requested_families),
        "empty_reason": empty_reason,
        "receipt_state": receipt_state,
        "receipt": None if receipt is None else _project_receipt(receipt, ctx),
        "request_id": request_id,
    }


def _json_response(payload: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, headers={"Cache-Control": "no-store"})


async def run_preview(request: Request) -> JSONResponse:
    """Validate and forward one explicit context preview request through POST /v1/context/prepare."""
    from powercontext.server.dashboard.routes import initial_context

    if not same_origin(request):
        return _json_response({"error": {"code": "cross_origin_request"}}, status_code=403)

    body = await request.body()
    if len(body) > MAX_REQUEST_BODY_BYTES:
        return _json_response({"error": {"code": "payload_too_large"}}, status_code=413)
    try:
        parsed = json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, ValueError):
        return _json_response({"error": {"code": "invalid_request", "fields": {"request": "invalid"}}}, status_code=422)

    max_entries = configured_max_entries(request)
    prepare_payload, requested_families, errors = parse_preview_request(parsed, max_entries=max_entries)
    if errors or prepare_payload is None:
        return _json_response({"error": {"code": "invalid_request", "fields": errors}}, status_code=422)

    ctx = initial_context(request, "context-preview")
    ctx["scope"] = prepare_payload["scope_id"]
    api = DashboardAPI(request)
    try:
        response = await api.send("POST", "/v1/context/prepare", prepare_payload)
    except ReadError as error:
        return _json_response(
            {"error": {"code": error.code, "request_id": error.request_id}},
            status_code=error.status,
        )
    finally:
        await api.client.aclose()

    request_id = response.headers.get("X-PowerContext-Request-ID")
    if response.is_error:
        code = "service_unavailable"
        with suppress(ValueError, KeyError, TypeError):
            code = response.json()["error"]["code"]
        return _json_response(
            {"error": {"code": code, "request_id": request_id}},
            status_code=response.status_code,
        )

    try:
        result = project_preview_response(
            response.json(),
            scope_id=prepare_payload["scope_id"],
            requested_families=requested_families,
            budget_bytes=prepare_payload["max_bytes"],
            request_id=request_id,
            ctx=ctx,
        )
    except (ValueError, TypeError):
        return _json_response(
            {"error": {"code": "service_unavailable", "request_id": request_id}},
            status_code=503,
        )
    return _json_response(result, status_code=200)
