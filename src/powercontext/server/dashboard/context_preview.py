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
from collections.abc import Callable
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

# UI choice (also the prepare request family) -> (receipt family, section limit), in fixed section order.
# Limits sum to 8, the default context_assembly_max_entries.
FAMILIES: dict[str, tuple[str, int]] = {
    "memory": ("atomic-memory", 3),
    "experience": ("experience", 2),
    "profile": ("profile", 1),
    "topic-memory": ("topic-memory", 2),
}
BUDGET_OMISSION_REASONS = frozenset({"no_fitting_truncation", "below_min_bytes"})
# Receipt family -> Dashboard reading page for selected Artifact links.
ARTIFACT_PAGES = {"atomic-memory": "notes", "experience": "experience", "profile": "profile", "topic-memory": "topics"}
SHARED_LABELS = ("context_truncated", "context_full", "context_request_id", "unknown_value")


@dataclass(frozen=True)
class PreviewRequest:
    """Validated preview submission for one explicit /v1/context/prepare call."""

    scope_id: str
    query: str
    families: tuple[str, ...]
    max_bytes: int


class PreviewValidationError(ValueError):
    """Structured per-field validation failure matching inline UI errors."""

    def __init__(self, fields: dict[str, str]) -> None:
        self.fields = fields
        super().__init__("invalid preview request")


def _field_errors(raw: dict[str, Any]) -> dict[str, str]:
    errors: dict[str, str] = {}
    scope_id, query, families, max_bytes = (raw.get(key) for key in ("scope_id", "query", "families", "max_bytes"))
    if (
        not isinstance(scope_id, str)
        or not scope_id.strip()
        or len(scope_id) > MAX_SCOPE_LENGTH
        or any(ord(char) < 32 or ord(char) == 127 for char in scope_id)
    ):
        errors["scope_id"] = "invalid_scope"
    if not isinstance(query, str) or not query.strip():
        errors["query"] = "query_required"
    elif len(query) > MAX_QUERY_LENGTH:
        errors["query"] = "query_too_long"
    if not isinstance(families, list) or not families:
        errors["families"] = "families_required"
    elif not all(isinstance(family, str) and family in FAMILIES for family in families):
        errors["families"] = "invalid_family"
    if max_bytes is None or max_bytes == "":
        errors["max_bytes"] = "budget_required"
    elif isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
        errors["max_bytes"] = "budget_invalid"
    elif not MIN_MAX_BYTES <= max_bytes <= MAX_MAX_BYTES:
        errors["max_bytes"] = "budget_range"
    return errors


def validate_preview_payload(raw: Any) -> PreviewRequest:
    """Validate incoming preview JSON strictly before calling /v1/context/prepare."""
    if not isinstance(raw, dict) or set(raw) - {"scope_id", "query", "families", "max_bytes"}:
        raise PreviewValidationError({"form": "invalid_request"})
    if errors := _field_errors(raw):
        raise PreviewValidationError(errors)
    return PreviewRequest(
        scope_id=raw["scope_id"],
        query=raw["query"],
        families=tuple(family for family in FAMILIES if family in raw["families"]),
        max_bytes=raw["max_bytes"],
    )


def build_prepare_request(req: PreviewRequest) -> dict[str, Any]:
    """Build the exact POST /v1/context/prepare body for a preview request."""
    sections = [{"family": family, "limit": FAMILIES[family][1]} for family in req.families]
    return {
        "scope_id": req.scope_id,
        "query": req.query,
        "max_bytes": req.max_bytes,
        "include_receipt": True,
        "assembly": {"format": "markdown", "sections": sections},
    }


def validate_receipt(raw_receipt: Any, *, content: str | None, requested_max_bytes: int) -> PreparedContextReceipt:
    """Validate receipt schema, byte accounting, and content digest against the returned text."""
    encoded = json.dumps(raw_receipt, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_RECEIPT_BYTES:
        raise ValueError
    PublicReceipt.model_validate_json(encoded)
    receipt = PreparedContextReceipt.model_validate_json(encoded)
    data = None if content is None else content.encode("utf-8")
    if (
        receipt.requested_max_bytes != requested_max_bytes
        or receipt.used_bytes != len(data or b"")
        or receipt.used_bytes > receipt.requested_max_bytes
        or receipt.content_digest != (None if data is None else "sha256:" + hashlib.sha256(data).hexdigest())
    ):
        raise ValueError
    return receipt


def _omissions(receipt: PreparedContextReceipt, keep: Callable[[str], bool]) -> list[dict[str, Any]]:
    return [
        {"family": group.family, "reason": group.reason, "count": group.count}
        for group in receipt.omitted
        if keep(group.reason)
    ]


def classify_empty_result(receipt: PreparedContextReceipt | None, requested: frozenset[str]) -> dict[str, Any]:
    """Explain an empty response strictly from verified receipt evidence without guessing."""
    unknown: dict[str, Any] = {"kind": "unknown", "reasons": []}
    if receipt is None:
        return unknown
    if budget := _omissions(receipt, lambda reason: reason in BUDGET_OMISSION_REASONS):
        return {"kind": "budget_omitted", "reasons": budget}
    other = _omissions(receipt, lambda reason: reason not in BUDGET_OMISSION_REASONS | {"not_retrieved"})
    if other:
        return {"kind": "candidates_omitted", "reasons": other}
    retrieval = receipt.retrieval
    if (
        any(search.outcome != "completed" for search in retrieval.searches)
        or any(recall_round.outcome != "completed" for recall_round in retrieval.rounds)
        or any(rerank.outcome != "selected" for rerank in retrieval.reranks)
    ):
        return unknown
    not_retrieved = {group.family for group in receipt.omitted if group.reason == "not_retrieved"}
    searched = {search.family for search in retrieval.searches}
    if requested and requested <= not_retrieved and requested <= searched:
        return {"kind": "no_matches", "reasons": []}
    return unknown


def _artifact_url(scope_id: str, family: str, artifact_id: str, revision: int, language: str) -> str | None:
    page = ARTIFACT_PAGES.get(family)
    if page is None:
        return None
    params: dict[str, Any] = {"scope": scope_id, "lang": language}
    if page == "topics":
        params.update(topic_artifact=artifact_id, topic_revision=revision)
    elif page == "profile":
        params["revision"] = revision
    else:
        params.update(artifact=artifact_id, revision=revision)
    return f"/dashboard/{page}?" + urlencode(params)


def _project_receipt(receipt: PreparedContextReceipt, language: str) -> dict[str, Any]:
    selected = []
    for item in receipt.selected:
        if (address := item.artifact_address) is None:
            continue
        artifact = address.artifact
        selected.append({
            "kind": item.kind,
            "scope_id": address.scope_id,
            "family": artifact.family,
            "artifact_id": artifact.artifact_id,
            "revision": artifact.revision,
            "rendered_bytes": item.rendered_bytes,
            "truncated": item.truncated,
            "url": _artifact_url(address.scope_id, artifact.family, artifact.artifact_id, artifact.revision, language),
        })
    return {"receipt_id": receipt.receipt_id, "selected": selected, "omitted": _omissions(receipt, lambda _: True)}


def project_prepare_response(
    req: PreviewRequest, payload: Any, *, language: str = "en", request_id: str | None = None
) -> dict[str, Any]:
    """Project a validated /v1/context/prepare payload into the Dashboard preview contract."""
    payload = payload if isinstance(payload, dict) else {}
    status, content, reported = payload.get("status"), payload.get("content"), payload.get("content_bytes")
    if (
        not ((status == "ready" and isinstance(content, str)) or (status == "empty" and content is None))
        or isinstance(reported, bool)
        or not isinstance(reported, int)
        or reported < 0
    ):
        raise ValueError

    receipt: PreparedContextReceipt | None = None
    receipt_status = "unavailable"
    if payload.get("receipt") is not None:
        try:
            receipt = validate_receipt(payload["receipt"], content=content, requested_max_bytes=req.max_bytes)
            receipt_status = "available"
        except (ValueError, TypeError, ValidationError, RecursionError):
            receipt_status = "invalid"

    requested = frozenset(FAMILIES[family][0] for family in req.families)
    return {
        "scope_id": req.scope_id,
        "status": status,
        "content": content,
        "actual_utf8_bytes": 0 if content is None else len(content.encode("utf-8")),
        "requested_max_bytes": req.max_bytes,
        "receipt_status": receipt_status,
        "receipt": None if receipt is None else _project_receipt(receipt, language),
        "empty_explanation": classify_empty_result(receipt, requested) if status == "empty" else None,
        "request_id": request_id,
    }


def preview_page_context(ctx: dict[str, Any]) -> dict[str, Any]:
    """Provide static template & JS configuration for /dashboard/context-preview (zero credentials)."""
    t = ctx["t"]
    return {
        "run_url": "/dashboard/context-preview/run",
        "login_url": ctx["link"]("context-preview"),
        "scope_id": ctx["scope"] or "",
        "min_bytes": MIN_MAX_BYTES,
        "max_bytes": MAX_MAX_BYTES,
        "default_bytes": DEFAULT_MAX_BYTES,
        "max_query_length": MAX_QUERY_LENGTH,
        "families": [
            {"id": family, "limit": limit, "label": t["preview_family_" + family.replace("-", "_")]}
            for family, (_, limit) in FAMILIES.items()
        ],
        "labels": {
            key: value
            for key, value in t.items()
            if key.startswith(("preview_", "context_omit_")) or key in SHARED_LABELS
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
        preview_req = validate_preview_payload(json.loads(body.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _json_error(422, "invalid_request")
    except PreviewValidationError as error:
        return _json_error(422, "invalid_request", fields=error.fields)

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
    language = presentation(request)["language"]
    try:
        projected = project_prepare_response(preview_req, response.json(), language=language, request_id=request_id)
    except ValueError:
        return _json_error(502, "invalid_response", request_id=request_id)
    return JSONResponse(projected, headers={"Cache-Control": "no-store"})
