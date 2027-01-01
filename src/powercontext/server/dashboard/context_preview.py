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

"""Prepare context once for an explicit question and explain only what the service reported."""

import asyncio
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from powercontext.builtin.runtime.models import PreparedContext
from powercontext.http._generated.models import PrepareContextRequest
from powercontext.server.dashboard.context_diagnostics import receipt_value
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.dashboard.presenters import artifact_destination
from powercontext.server.dashboard.session import same_origin

# Section order and preferred limits. Together they fit the default combined entry limit.
SECTION_LIMITS = {"memory": 3, "experience": 2, "profile": 1, "topic-memory": 2}
DEFAULT_ENTRY_LIMIT = 8
MAX_QUERY_CHARACTERS = 8192
# A valid question can expand to six bytes per character when JSON escapes it.
MAX_BODY_BYTES = 64 * 1024
# Preparation can wait for model reranking, so it needs more time than an ordinary page read.
PREPARE_TIMEOUT_SECONDS = 120
_BUDGET_REASONS = {"no_fitting_truncation", "below_min_bytes"}


class _Submission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    scope_id: str
    query: str
    max_bytes: int
    families: Annotated[
        list[Literal["memory", "experience", "profile", "topic-memory"]], Field(min_length=1, max_length=4)
    ]


def _sections(families, entry_limit):
    limits = {family: limit for family, limit in SECTION_LIMITS.items() if family in families}
    # A deployment can lower the combined limit. Keep every selected family while it allows one entry each.
    while sum(limits.values()) > entry_limit and max(limits.values()) > 1:
        limits[max(limits, key=lambda family: limits[family])] -= 1
    return [{"family": family, "limit": limit} for family, limit in limits.items()]


async def _prepare(api, selected, entry_limit):
    try:
        payload = PrepareContextRequest.model_validate({
            "scope_id": selected.scope_id,
            "query": selected.query,
            "max_bytes": selected.max_bytes,
            "include_receipt": True,
            "assembly": {"sections": _sections(selected.families, entry_limit)},
        })
    except ValidationError as error:
        raise ReadError(422, "invalid_request") from error
    try:
        async with asyncio.timeout(PREPARE_TIMEOUT_SECONDS):
            response = await api.client.post(
                "/v1/context/prepare", json=payload.model_dump(mode="json", exclude_unset=True)
            )
    except (TimeoutError, httpx.HTTPError) as error:
        raise ReadError(503, "service_unavailable") from error
    request_id = response.headers.get("X-PowerContext-Request-ID")
    if response.is_error:
        raise ReadError(response.status_code, "prepare_failed", request_id)
    try:
        value = response.json()
        content = value["content"]
        # Count the text itself. The Receipt check below compares it with the reported size and digest.
        prepared = PreparedContext(
            status=value["status"],
            content=content,
            content_bytes=0 if content is None else len(content.encode()),
        )
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ReadError(503, "service_unavailable", request_id) from error
    return prepared, value.get("receipt")


def _empty_reason(receipt, families):
    """Name a cause only when the Receipt establishes it for every selected family."""
    if receipt is None:
        return "unknown"
    if any(group.reason in _BUDGET_REASONS for group in receipt.omitted):
        return "budget"
    expected = {"atomic-memory" if family == "memory" else family for family in families}
    searches = receipt.retrieval.searches
    if (
        expected == {group.family for group in searches} == {group.family for group in receipt.omitted}
        and all(group.reason == "not_retrieved" for group in receipt.omitted)
        # A failed, skipped or degraded search cannot establish that nothing matches.
        and all(group.outcome == "completed" and group.fallback_reason == "none" for group in searches)
        and all(entry.outcome == "completed" for entry in receipt.retrieval.rounds)
    ):
        return "no_matches"
    return "unknown"


def _selected_rows(ctx, receipt):
    rows = []
    for item in receipt.selected:
        address = item.artifact_address
        ref = None if address is None else address.artifact.model_dump(mode="json")
        rows.append({
            "family": item.kind,
            "scope_id": None if address is None else address.scope_id,
            "ref": ref,
            "url": None if address is None else artifact_destination(ctx, ref, scope=address.scope_id),
            "bytes": item.rendered_bytes,
            "truncated": item.truncated,
        })
    return rows


async def submit_preview(api, request, ctx):
    if not same_origin(request):
        raise ReadError(403, "cross_origin_request")
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise ReadError(413, "invalid_request")
    try:
        selected = _Submission.model_validate_json(body)
    except ValidationError as error:
        raise ReadError(422, "invalid_request") from error
    ctx["scope"] = selected.scope_id
    application = getattr(request.app.state, "application", None)
    entry_limit = getattr(application, "context_assembly_max_entries", DEFAULT_ENTRY_LIMIT)
    prepared, raw_receipt = await _prepare(api, selected, entry_limit)
    receipt, receipt_state = None, "missing"
    if raw_receipt is not None:
        try:
            receipt, receipt_state = receipt_value(raw_receipt, prepared), "available"
        except (ValueError, RecursionError):
            receipt_state = "invalid"
    ctx["context_preview"] = {
        "prepared": prepared,
        "budget": selected.max_bytes,
        "receipt_state": receipt_state,
        "selected": [] if receipt is None else _selected_rows(ctx, receipt),
        "omitted": () if receipt is None else receipt.omitted,
        "empty_reason": _empty_reason(receipt, selected.families) if prepared.status == "empty" else None,
    }
