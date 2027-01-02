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

"""Prepare one explicit Dashboard preview through the existing public API."""

from functools import partial
from typing import Any
from urllib.parse import parse_qs

from fastapi import Request

from powercontext.builtin.runtime.models import PREPARED_CONTEXT_SCHEMA, PreparedContext
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.context_diagnostics import validate_prepared_receipt
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.dashboard.preferences import presentation
from powercontext.server.dashboard.presenters import artifact_destination
from powercontext.server.dashboard.session import same_origin

FAMILY_LIMITS = {"memory": 8, "experience": 2, "profile": 8, "topic-memory": 8}
FAMILIES = tuple(FAMILY_LIMITS)
MAX_BODY_BYTES = 128 * 1024
_FIELDS = {"scope", "query", "families", "max_bytes"} | {f"limit_{family}" for family in FAMILIES}
_REQUIRED = {"schema", "status", "content", "content_bytes"}


def configured_entry_limit(request: Request) -> int | None:
    """Return the built-in Runtime assembly entry limit for preview form defaults, when available."""
    runtime = getattr(request.app.state, "application", None)
    if runtime is None or runtime is not getattr(request.app.state, "dashboard_runtime", None):
        return None
    limit = getattr(runtime, "context_assembly_max_entries", None)
    return limit if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 1 else None


def _integer(value: str, minimum: int, maximum: int) -> int:
    if not value.isascii() or not value.isdecimal() or len(value) > 6 or not minimum <= int(value) <= maximum:
        raise ReadError(422, "invalid_request")
    return int(value)


def _family_limits(families: list[str], fields: dict[str, list[str]]) -> dict[str, int]:
    limits: dict[str, int] = {}
    for family in FAMILIES:
        field = f"limit_{family}"
        if family in families:
            if field not in fields:
                raise ReadError(422, "invalid_request")
            limits[family] = _integer(fields[field][0], 1, FAMILY_LIMITS[family])
        elif field in fields:
            raise ReadError(422, "invalid_request")
    return limits


async def _submission(request: Request) -> dict[str, Any]:
    if not same_origin(request):
        raise ReadError(403, "denied")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
        raise ReadError(422, "invalid_request")
    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > MAX_BODY_BYTES - len(body):
            raise ReadError(413, "invalid_request")
        body.extend(chunk)
    try:
        fields = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=16, errors="strict")
    except (ValueError, UnicodeDecodeError) as error:
        raise ReadError(422, "invalid_request") from error
    if (
        fields.keys() - _FIELDS
        or not {"scope", "query", "families", "max_bytes"}.issubset(fields)
        or any(len(values) != 1 for key, values in fields.items() if key != "families")
    ):
        raise ReadError(422, "invalid_request")
    scope, query = fields["scope"][0], fields["query"][0]
    families = fields["families"]
    if (
        not scope.strip()
        or len(scope) > 256
        or not query.strip()
        or len(query) > 8192
        or not families
        or len(set(families)) != len(families)
        or set(families) - set(FAMILIES)
    ):
        raise ReadError(422, "invalid_request")
    limits = _family_limits(families, fields)
    return {
        "scope_id": scope,
        "query": query,
        "max_bytes": _integer(fields["max_bytes"][0], 512, 32768),
        "include_receipt": True,
        "assembly": {
            "sections": [{"family": family, "limit": limits[family]} for family in FAMILIES if family in families]
        },
    }


def _upstream_error(response) -> ReadError:
    code = {401: "unauthorized", 403: "denied", 404: "not_found", 422: "invalid_request"}.get(
        response.status_code, "service_unavailable"
    )
    if response.status_code == 422:
        try:
            error = response.json()["error"]
            if error["code"] == "invalid_request" and error["details"]["reason"] == "context-assembly-entry-limit":
                code = "entry_limit"
        except (ValueError, KeyError, TypeError):
            pass
    elif response.status_code == 503:
        try:
            if response.json()["error"]["code"] == "server_overloaded":
                code = "server_overloaded"
        except (ValueError, KeyError, TypeError):
            pass
    return ReadError(response.status_code if response.status_code >= 400 else 502, code)


def _selected_urls(receipt, link_ctx: dict[str, Any] | None) -> list[str | None]:
    if receipt is None or link_ctx is None:
        return []
    urls: list[str | None] = []
    for item in receipt.selected:
        address = item.artifact_address
        if address is None:
            urls.append(None)
            continue
        ref = address.artifact.model_dump(mode="json")
        urls.append(artifact_destination(link_ctx, ref, scope=address.scope_id))
    return urls


def _result(raw, budget: int, *, link_ctx: dict[str, Any] | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict) or not _REQUIRED.issubset(raw) or raw["schema"] != PREPARED_CONTEXT_SCHEMA:
        raise ReadError(502, "invalid_response")
    try:
        prepared = PreparedContext.model_validate({key: raw[key] for key in _REQUIRED})
    except (ValueError, TypeError, UnicodeError) as error:
        raise ReadError(502, "invalid_response") from error
    if prepared.content_bytes > budget:
        raise ReadError(502, "invalid_response")
    receipt = None
    receipt_status = "missing"
    if raw.get("receipt") is not None:
        receipt_status = "invalid"
        try:
            validated = validate_prepared_receipt(raw["receipt"], prepared)
        except (ValueError, TypeError, RecursionError, UnicodeError):
            pass
        else:
            if validated.requested_max_bytes == budget:
                receipt = validated
                receipt_status = "available"
    return {
        **prepared.model_dump(mode="json", by_alias=True, exclude={"receipt"}),
        "receipt_status": receipt_status,
        "receipt": None if receipt is None else receipt.model_dump(mode="json"),
        "selected_urls": _selected_urls(receipt, link_ctx),
    }


def _link_context(request: Request, scope: str) -> dict[str, Any]:
    from powercontext.server.dashboard.routes import links

    params = request.query_params
    allowed = {"period": {"today", "7d", "30d"}, "lang": {"en", "zh"}}
    if len(params.multi_items()) != len(params) or any(
        (key not in allowed and key != "theme") or (key in allowed and value not in allowed[key])
        for key, value in params.items()
    ):
        raise ReadError(422, "invalid_request")
    theme = params.get("theme")
    if theme not in {"light", "dark"}:
        theme = None
    ctx: dict[str, Any] = {
        "page": "context-preview",
        "scope": scope,
        "period": params.get("period", "7d"),
        "language": presentation(request)["language"],
        "data": {},
    }
    ctx["link"] = partial(links(request, ctx), theme=theme)
    return ctx


async def prepare_preview(api: DashboardAPI, request: Request) -> dict[str, Any]:
    """Make at most one preparation call; failures never trigger retries or policy changes."""
    payload = await _submission(request)
    link_ctx = _link_context(request, payload["scope_id"])
    response = await api.send("POST", "/v1/context/prepare", payload)
    if response.status_code != 200:
        raise _upstream_error(response)
    try:
        raw = response.json()
    except (ValueError, UnicodeError) as error:
        raise ReadError(502, "invalid_response") from error
    return _result(raw, payload["max_bytes"], link_ctx=link_ctx)
