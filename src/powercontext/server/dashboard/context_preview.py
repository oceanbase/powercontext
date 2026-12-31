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

"""Prepare context for one explicitly submitted question and show the service result unchanged."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from starlette.datastructures import FormData

from powercontext.builtin.runtime.models import PREPARED_CONTEXT_SCHEMA, PreparedContext
from powercontext.builtin.runtime.receipt import PreparedContextReceipt
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.context_diagnostics import validated_receipt
from powercontext.server.dashboard.presenters import artifact_destination
from powercontext.server.dashboard.session import same_origin

PREVIEW_FAMILIES = ("memory", "experience", "profile", "topic-memory")
MIN_BUDGET_BYTES, MAX_BUDGET_BYTES = 512, 32_768
MAX_QUERY_CHARS = 8192
# Covers 8,192 CJK characters in urlencoded or multipart form encoding.
MAX_BODY_BYTES = 128 * 1024

_SINGLE_FIELDS = ("scope", "query", "max_bytes")
_BUDGET_REASONS = {"no_fitting_truncation", "below_min_bytes"}
_FILTER_REASONS = {"duplicate", "blank", "family_limit", "entry_limit", "rerank_not_selected"}


@dataclass(frozen=True)
class Submission:
    scope: str
    query: str
    families: tuple[str, ...]
    max_bytes: int


def parse_submission(form: FormData) -> tuple[Submission | None, dict[str, str]]:
    """Validate the preview form; return field errors instead of a submission when it is invalid."""
    items = form.multi_items()
    counts = Counter(key for key, _ in items)
    if (
        counts.keys() - {*_SINGLE_FIELDS, "families"}
        or any(counts[key] != 1 for key in _SINGLE_FIELDS)
        or any(not isinstance(value, str) for _, value in items)
    ):
        return None, {"form": "context_preview_error_form"}
    values = {key: str(value) for key, value in items if key in _SINGLE_FIELDS}
    scope = values["scope"]
    if not scope.strip() or len(scope) > 256:
        return None, {"form": "context_preview_error_form"}
    errors = {}
    query = values["query"].replace("\r\n", "\n")
    if not query.strip():
        errors["query"] = "context_preview_error_query_blank"
    elif len(query) > MAX_QUERY_CHARS:
        errors["query"] = "context_preview_error_query_long"
    requested = [str(value) for key, value in items if key == "families"]
    if not requested:
        errors["families"] = "context_preview_error_families_empty"
    elif len(set(requested)) != len(requested) or set(requested) - set(PREVIEW_FAMILIES):
        errors["families"] = "context_preview_error_form"
    budget = values["max_bytes"]
    if not (
        budget.isascii()
        and budget.isdecimal()
        and len(budget) <= 5
        and MIN_BUDGET_BYTES <= int(budget) <= MAX_BUDGET_BYTES
    ):
        errors["max_bytes"] = "context_preview_error_budget_range"
    if errors:
        return None, errors
    families = tuple(family for family in PREVIEW_FAMILIES if family in requested)
    return Submission(scope=scope, query=query, families=families, max_bytes=int(budget)), {}


def build_prepare_payload(submission: Submission, max_entries: int) -> dict[str, Any]:
    memory_limit = 2 if len(submission.families) < max_entries else 1
    return {
        "scope_id": submission.scope,
        "query": submission.query,
        "max_bytes": submission.max_bytes,
        "include_receipt": True,
        "assembly": {
            "format": "markdown",
            "sections": [
                {"family": family, "limit": memory_limit if family == "memory" else 1} for family in submission.families
            ],
        },
    }


def classify_empty_cause(receipt: PreparedContextReceipt | None) -> tuple[str, tuple[str, ...]]:
    """Explain an empty result only as far as the Receipt supports it."""
    if receipt is None:
        return "unknown", ()
    reasons = tuple(dict.fromkeys(group.reason for group in receipt.omitted))
    if _BUDGET_REASONS.intersection(reasons):
        return "budget", reasons
    if _FILTER_REASONS.intersection(reasons):
        return "filtered", reasons
    # Search counts measure calls. A hit discarded before assembly can also yield not_retrieved.
    return "unknown", reasons


def _submitted(submission: Submission) -> dict[str, Any]:
    return {"max_bytes": submission.max_bytes, "families": submission.families}


def present_result(ctx: dict[str, Any], submission: Submission, body: dict[str, Any]) -> dict[str, Any]:
    try:
        if body.get("schema") != PREPARED_CONTEXT_SCHEMA:
            raise ValueError  # noqa: TRY301
        prepared = PreparedContext.model_validate({
            key: body.get(key) for key in ("status", "content", "content_bytes")
        })
    except (ValueError, AttributeError):
        return {"state": "service_error", "code": None, "request_id": None, **_submitted(submission)}
    receipt = None
    receipt_state = "missing"
    if body.get("receipt") is not None:
        try:
            receipt = validated_receipt(body["receipt"], prepared)
            if receipt.requested_max_bytes != submission.max_bytes:
                raise ValueError  # noqa: TRY301
            receipt_state = "valid"
        except (ValueError, RecursionError):
            receipt = None
            receipt_state = "invalid"
    selected = []
    for item in receipt.selected if receipt is not None else ():
        address = item.artifact_address
        ref = None if address is None else address.artifact.model_dump(mode="json")
        scope_id = None if address is None else address.scope_id
        selected.append({
            "family": item.kind,
            "scope_id": scope_id,
            "other_scope": scope_id is not None and scope_id != submission.scope,
            "ref": ref,
            "url": None if ref is None else artifact_destination(ctx, ref, scope=scope_id),
            "bytes": item.rendered_bytes,
            "truncated": item.truncated,
        })
    omitted = [
        {"family": group.family, "reason": group.reason, "count": group.count}
        for group in (receipt.omitted if receipt is not None else ())
    ]
    empty_cause, empty_reasons = classify_empty_cause(receipt) if prepared.status == "empty" else (None, ())
    return {
        "state": prepared.status,
        "content": prepared.content,
        "content_bytes": prepared.content_bytes,
        "receipt_state": receipt_state,
        "selected": selected,
        "omitted": omitted,
        "empty_cause": empty_cause,
        "empty_reasons": empty_reasons,
        **_submitted(submission),
    }


def _error_state(status: int) -> str:
    if status == 401:
        return "auth_required"
    if status == 403:
        return "denied"
    if status == 404:
        return "not_found"
    return "rejected" if 400 <= status < 500 else "service_error"


def _fragment(ctx: dict[str, Any], preview: dict[str, Any], status: int) -> HTMLResponse:
    from powercontext.server.dashboard.routes import ENV

    return HTMLResponse(
        ENV.get_template("components/context-preview-result.html").render(**ctx, preview=preview),
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Dashboard-HTML": "1"},
    )


async def run_context_preview(request: Request) -> HTMLResponse:
    from powercontext.server.dashboard.routes import initial_context

    ctx = initial_context(request, "context-preview")
    if not same_origin(request):
        return _fragment(ctx, {"state": "denied", "code": "cross_origin_request", "request_id": None}, 403)
    if len(await request.body()) > MAX_BODY_BYTES:
        return _fragment(ctx, {"state": "rejected", "code": "payload_too_large", "request_id": None}, 413)
    form = await request.form()
    submission, errors = parse_submission(form)
    if submission is None:
        # The browser accepts a fragment only for the Scope it submitted.
        scope = form.get("scope")
        ctx["scope"] = scope if isinstance(scope, str) else None
        return _fragment(ctx, {"state": "validation_error", "field_errors": errors}, 422)
    ctx["scope"] = submission.scope
    # Preparation has its own retrieval and inference deadlines.
    api = DashboardAPI(request, timeout=None)
    try:
        max_entries = getattr(api.builtin, "context_assembly_max_entries", 1)
        body = await api.read("/v1/context/prepare", build_prepare_payload(submission, max_entries))
    except ReadError as error:
        state = {"state": _error_state(error.status), "code": error.code, "request_id": error.request_id}
        return _fragment(ctx, {**state, **_submitted(submission)}, error.status)
    finally:
        await api.client.aclose()
    preview = present_result(ctx, submission, body)
    return _fragment(ctx, preview, 502 if preview["state"] == "service_error" else 200)
