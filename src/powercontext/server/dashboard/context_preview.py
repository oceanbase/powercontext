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

"""Preview bounded context preparation for the current Scope without side-effect drift."""

from __future__ import annotations

import hashlib
import json
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from powercontext.builtin.runtime.receipt import PreparedContextReceipt
from powercontext.http._generated.models import PreparedContextReceipt as PublicReceipt
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.preferences import presentation
from powercontext.server.dashboard.session import same_origin

MIN_MAX_BYTES = 512
MAX_MAX_BYTES = 32768
DEFAULT_MAX_BYTES = 4096
MAX_QUERY_LENGTH = 8192
MAX_SCOPE_LENGTH = 256
MAX_REQUEST_BODY_BYTES = 64 * 1024
MAX_RECEIPT_BYTES = 8192

BUDGET_OMISSION_REASONS = frozenset({"no_fitting_truncation", "below_min_bytes"})


@dataclass(frozen=True)
class PreviewFamilySpec:
    """Single source of truth mapping a Dashboard choice to prepare request and receipt families."""

    choice_id: str
    request_family: str
    receipt_family: str
    default_limit: int
    label_key: str


# Fixed section order and bounded limits summing to 8 (default context_assembly_max_entries).
FAMILY_SPECS: tuple[PreviewFamilySpec, ...] = (
    PreviewFamilySpec(
        choice_id="memory",
        request_family="memory",
        receipt_family="atomic-memory",
        default_limit=3,
        label_key="preview_family_memory",
    ),
    PreviewFamilySpec(
        choice_id="experience",
        request_family="experience",
        receipt_family="experience",
        default_limit=2,
        label_key="preview_family_experience",
    ),
    PreviewFamilySpec(
        choice_id="profile",
        request_family="profile",
        receipt_family="profile",
        default_limit=1,
        label_key="preview_family_profile",
    ),
    PreviewFamilySpec(
        choice_id="topic-memory",
        request_family="topic-memory",
        receipt_family="topic-memory",
        default_limit=2,
        label_key="preview_family_topic_memory",
    ),
)
FAMILY_BY_CHOICE: dict[str, PreviewFamilySpec] = {spec.choice_id: spec for spec in FAMILY_SPECS}
FAMILY_ORDER: tuple[str, ...] = tuple(spec.choice_id for spec in FAMILY_SPECS)


@dataclass(frozen=True)
class PreviewRequest:
    """Validated preview submission for one explicit /v1/context/prepare call."""

    scope_id: str
    query: str
    family_specs: tuple[PreviewFamilySpec, ...]
    max_bytes: int

    @property
    def receipt_families(self) -> frozenset[str]:
        return frozenset(spec.receipt_family for spec in self.family_specs)


class PreviewValidationError(ValueError):
    """Structured per-field validation failure matching inline UI errors."""

    def __init__(self, fields: dict[str, str]) -> None:
        self.fields = fields
        super().__init__("invalid preview request")


class MalformedPrepareResponseError(ValueError):
    """Raised when /v1/context/prepare returns an unexpected JSON shape."""


def _has_control_chars(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _validate_scope_id(raw: Any) -> tuple[str | None, str | None]:
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_SCOPE_LENGTH or _has_control_chars(raw):
        return None, "invalid_scope"
    return raw, None


def _validate_query(raw: Any) -> tuple[str | None, str | None]:
    if not isinstance(raw, str) or not raw.strip():
        return None, "query_required"
    if len(raw) > MAX_QUERY_LENGTH:
        return None, "query_too_long"
    return raw, None


def _validate_families(raw: Any) -> tuple[tuple[PreviewFamilySpec, ...], str | None]:
    if not isinstance(raw, list) or not raw:
        return (), "families_required"
    selected: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or item not in FAMILY_BY_CHOICE:
            return (), "invalid_family"
        selected.add(item)
    ordered = tuple(spec for spec in FAMILY_SPECS if spec.choice_id in selected)
    return ordered, None


def _validate_max_bytes(raw: Any) -> tuple[int | None, str | None]:
    if raw is None or raw == "":
        return None, "budget_required"
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None, "budget_invalid"
    if not MIN_MAX_BYTES <= raw <= MAX_MAX_BYTES:
        return None, "budget_range"
    return raw, None


def validate_preview_payload(raw: Any) -> PreviewRequest:
    """Validate incoming preview JSON strictly before calling /v1/context/prepare."""
    if not isinstance(raw, dict):
        raise PreviewValidationError({"form": "invalid_request"})
    unexpected = set(raw) - {"scope_id", "query", "families", "max_bytes"}
    if unexpected:
        raise PreviewValidationError({"form": "invalid_request"})

    fields: dict[str, str] = {}
    scope_id, scope_error = _validate_scope_id(raw.get("scope_id"))
    if scope_error is not None:
        fields["scope_id"] = scope_error

    query, query_error = _validate_query(raw.get("query"))
    if query_error is not None:
        fields["query"] = query_error

    family_specs, families_error = _validate_families(raw.get("families"))
    if families_error is not None:
        fields["families"] = families_error

    max_bytes, budget_error = _validate_max_bytes(raw.get("max_bytes"))
    if budget_error is not None:
        fields["max_bytes"] = budget_error

    if fields or scope_id is None or query is None or max_bytes is None:
        raise PreviewValidationError(fields)

    return PreviewRequest(
        scope_id=scope_id,
        query=query,
        family_specs=family_specs,
        max_bytes=max_bytes,
    )


def build_prepare_request(req: PreviewRequest) -> dict[str, Any]:
    """Build the exact POST /v1/context/prepare body for a preview request."""
    return {
        "scope_id": req.scope_id,
        "query": req.query,
        "max_bytes": req.max_bytes,
        "include_receipt": True,
        "assembly": {
            "format": "markdown",
            "sections": [{"family": spec.request_family, "limit": spec.default_limit} for spec in req.family_specs],
        },
    }


def validate_receipt(raw_receipt: Any, *, content: str | None, actual_bytes: int) -> PreparedContextReceipt:
    """Validate receipt schema, byte accounting, and content digest against the returned text."""
    encoded = json.dumps(raw_receipt, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_RECEIPT_BYTES:
        raise ValueError
    PublicReceipt.model_validate_json(encoded)
    receipt = PreparedContextReceipt.model_validate_json(encoded)
    expected_digest = None if content is None else "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
    if (
        receipt.used_bytes != actual_bytes
        or receipt.used_bytes > receipt.requested_max_bytes
        or receipt.content_digest != expected_digest
    ):
        raise ValueError
    return receipt


def classify_empty_result(
    receipt: PreparedContextReceipt | None,
    requested_receipt_families: frozenset[str],
) -> dict[str, Any]:
    """Explain an empty response strictly from verified receipt evidence without guessing."""
    if receipt is None:
        return {"kind": "unknown", "reasons": []}

    budget_omissions = [
        {"family": group.family, "reason": group.reason, "count": group.count}
        for group in receipt.omitted
        if group.reason in BUDGET_OMISSION_REASONS
    ]
    if budget_omissions:
        return {"kind": "budget_omitted", "reasons": budget_omissions}

    other_omissions = [
        {"family": group.family, "reason": group.reason, "count": group.count}
        for group in receipt.omitted
        if group.reason not in BUDGET_OMISSION_REASONS and group.reason != "not_retrieved"
    ]
    if other_omissions:
        return {"kind": "candidates_omitted", "reasons": other_omissions}

    searches_incomplete = any(search.outcome != "completed" for search in receipt.retrieval.searches)
    rounds_incomplete = any(recall_round.outcome != "completed" for recall_round in receipt.retrieval.rounds)
    reranks_not_selected = any(rerank.outcome != "selected" for rerank in receipt.retrieval.reranks)
    if searches_incomplete or rounds_incomplete or reranks_not_selected:
        return {"kind": "unknown", "reasons": []}

    not_retrieved_families = {group.family for group in receipt.omitted if group.reason == "not_retrieved"}
    completed_search_families = {
        search.family for search in receipt.retrieval.searches if search.outcome == "completed"
    }
    if (
        requested_receipt_families
        and requested_receipt_families.issubset(not_retrieved_families)
        and requested_receipt_families.issubset(completed_search_families)
    ):
        return {"kind": "no_matches", "reasons": []}

    return {"kind": "unknown", "reasons": []}


def _artifact_url(scope_id: str, family: str, artifact_id: str, revision: int, *, language: str) -> str | None:
    params: dict[str, Any] = {"scope": scope_id, "lang": language}
    if family == "topic-memory":
        params.update(topic_artifact=artifact_id, topic_revision=revision)
        return "/dashboard/topics?" + urlencode(params)
    if family == "profile":
        params["revision"] = revision
        return "/dashboard/profile?" + urlencode(params)
    page = {
        "atomic-memory": "notes",
        "experience": "experience",
        "skill": "skill",
        "handoff": "handoff-detail",
    }.get(family)
    if page is None:
        return None
    params.update(artifact=artifact_id, revision=revision)
    return f"/dashboard/{page}?" + urlencode(params)


def _project_receipt(receipt: PreparedContextReceipt, *, language: str) -> dict[str, Any]:
    selected_rows: list[dict[str, Any]] = []
    for item in receipt.selected:
        if item.artifact_address is not None:
            artifact = item.artifact_address.artifact
            selected_rows.append({
                "kind": item.kind,
                "source_type": "artifact",
                "scope_id": item.artifact_address.scope_id,
                "family": artifact.family,
                "artifact_id": artifact.artifact_id,
                "revision": artifact.revision,
                "rendered_bytes": item.rendered_bytes,
                "truncated": item.truncated,
                "url": _artifact_url(
                    item.artifact_address.scope_id,
                    artifact.family,
                    artifact.artifact_id,
                    artifact.revision,
                    language=language,
                ),
            })
        elif item.code_evidence is not None:
            code = item.code_evidence
            selected_rows.append({
                "kind": item.kind,
                "source_type": "code",
                "scope_id": code.scope_id,
                "family": "code",
                "path": code.path,
                "start_line": code.start_line,
                "end_line": code.end_line,
                "rendered_bytes": item.rendered_bytes,
                "truncated": item.truncated,
                "url": None,
            })

    return {
        "receipt_id": receipt.receipt_id,
        "requested_max_bytes": receipt.requested_max_bytes,
        "used_bytes": receipt.used_bytes,
        "truncated": receipt.truncated,
        "selected": selected_rows,
        "omitted": [
            {"family": group.family, "reason": group.reason, "count": group.count} for group in receipt.omitted
        ],
    }


def project_prepare_response(
    req: PreviewRequest,
    payload: Any,
    *,
    language: str = "en",
    request_id: str | None = None,
) -> dict[str, Any]:
    """Project a validated /v1/context/prepare payload into the Dashboard preview contract."""
    if not isinstance(payload, dict):
        raise MalformedPrepareResponseError
    status = payload.get("status")
    content = payload.get("content")
    reported_bytes = payload.get("content_bytes")
    if status not in {"ready", "empty"}:
        raise MalformedPrepareResponseError
    if status == "ready" and not isinstance(content, str):
        raise MalformedPrepareResponseError
    if status == "empty" and content is not None:
        raise MalformedPrepareResponseError
    if isinstance(reported_bytes, bool) or not isinstance(reported_bytes, int) or reported_bytes < 0:
        raise MalformedPrepareResponseError

    actual_utf8_bytes = 0 if content is None else len(content.encode("utf-8"))
    raw_receipt = payload.get("receipt")
    receipt: PreparedContextReceipt | None = None
    if raw_receipt is None:
        receipt_status = "unavailable"
    else:
        try:
            receipt = validate_receipt(raw_receipt, content=content, actual_bytes=actual_utf8_bytes)
            receipt_status = "available"
        except (ValueError, TypeError, ValidationError, RecursionError):
            receipt_status = "invalid"

    return {
        "scope_id": req.scope_id,
        "status": status,
        "content": content,
        "actual_utf8_bytes": actual_utf8_bytes,
        "reported_content_bytes": reported_bytes,
        "requested_max_bytes": req.max_bytes,
        "requested_sections": [
            {"family": spec.request_family, "limit": spec.default_limit} for spec in req.family_specs
        ],
        "receipt_status": receipt_status,
        "receipt": None if receipt is None else _project_receipt(receipt, language=language),
        "empty_explanation": (classify_empty_result(receipt, req.receipt_families) if status == "empty" else None),
        "request_id": request_id,
    }


def preview_page_context(ctx: dict[str, Any]) -> dict[str, Any]:
    """Provide static template & JS configuration for /dashboard/context-preview (zero credentials)."""
    t = ctx["t"]
    return {
        "run_url": "/dashboard/context-preview/run",
        "login_url": ctx["link"]("context-preview"),
        "scope_id": ctx["scope"] or "",
        "language": ctx["language"],
        "min_bytes": MIN_MAX_BYTES,
        "max_bytes": MAX_MAX_BYTES,
        "default_bytes": DEFAULT_MAX_BYTES,
        "max_query_length": MAX_QUERY_LENGTH,
        "families": [
            {
                "choice_id": spec.choice_id,
                "request_family": spec.request_family,
                "receipt_family": spec.receipt_family,
                "default_limit": spec.default_limit,
                "label": t[spec.label_key],
            }
            for spec in FAMILY_SPECS
        ],
        "labels": {
            key: t[key]
            for key in (
                "context_ready",
                "context_empty",
                "context_truncated",
                "context_full",
                "context_omit_duplicate",
                "context_omit_blank",
                "context_omit_family_limit",
                "context_omit_entry_limit",
                "context_omit_below_min_bytes",
                "context_omit_no_fitting_truncation",
                "context_omit_rerank_not_selected",
                "context_omit_not_retrieved",
                "context_request_id",
                "unknown_value",
                "preview_submit",
                "preview_submitting",
                "preview_error_query_required",
                "preview_error_query_too_long",
                "preview_error_families_required",
                "preview_error_invalid_family",
                "preview_error_budget_required",
                "preview_error_budget_invalid",
                "preview_error_budget_range",
                "preview_error_invalid_request",
                "preview_denied_401_title",
                "preview_denied_401_body",
                "preview_denied_403_title",
                "preview_denied_403_body",
                "preview_sign_in_again",
                "preview_not_found_title",
                "preview_not_found_body",
                "preview_service_failure_title",
                "preview_service_failure_body",
                "preview_stale_notice",
                "preview_status_ready",
                "preview_status_empty",
                "preview_receipt_available",
                "preview_receipt_unavailable",
                "preview_receipt_invalid",
                "preview_receipt_unavailable_notice",
                "preview_receipt_invalid_notice",
                "preview_empty_budget_omitted",
                "preview_empty_candidates_omitted",
                "preview_empty_no_matches",
                "preview_empty_unknown",
                "preview_empty_unknown_no_receipt",
                "preview_copy_button",
                "preview_copy_success",
                "preview_copy_failed",
                "preview_selected_empty",
                "preview_omitted_empty",
                "preview_receipt_id",
                "preview_family_memory",
                "preview_family_experience",
                "preview_family_profile",
                "preview_family_topic_memory",
                "preview_bytes_of_budget",
                "preview_bytes_exact",
                "preview_not_retrieved_marker",
                "preview_scope_prefix",
            )
        },
    }


def _json_error(
    status: int, code: str, *, fields: dict[str, str] | None = None, request_id: str | None = None
) -> JSONResponse:
    error: dict[str, Any] = {"code": code}
    if fields:
        error["fields"] = fields
    if request_id:
        error["request_id"] = request_id
    return JSONResponse({"error": error}, status_code=status, headers={"Cache-Control": "no-store"})


async def run_context_preview(request: Request) -> JSONResponse:
    """Execute one explicit POST /v1/context/prepare call using the browser's Dashboard session."""
    if not same_origin(request):
        return _json_error(403, "cross_origin_request")

    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > MAX_REQUEST_BODY_BYTES - len(body):
            return _json_error(413, "request_too_large")
        body.extend(chunk)

    try:
        raw = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _json_error(422, "invalid_request")

    try:
        preview_req = validate_preview_payload(raw)
    except PreviewValidationError as error:
        return _json_error(422, "invalid_request", fields=error.fields)

    language = presentation(request)["language"]
    api = DashboardAPI(request)
    try:
        response = await api.send("POST", "/v1/context/prepare", build_prepare_request(preview_req))
    except ReadError as error:
        return _json_error(error.status, error.code, request_id=error.request_id)
    finally:
        await api.client.aclose()

    request_id = response.headers.get("X-PowerContext-Request-ID")
    if response.status_code != 200:
        code = "service_unavailable"
        with suppress(ValueError, KeyError, TypeError):
            code = response.json()["error"]["code"]
        return _json_error(response.status_code, code, request_id=request_id)

    try:
        payload = response.json()
        projected = project_prepare_response(preview_req, payload, language=language, request_id=request_id)
    except (ValueError, MalformedPrepareResponseError):
        return _json_error(502, "invalid_response", request_id=request_id)

    return JSONResponse(projected, status_code=200, headers={"Cache-Control": "no-store"})
