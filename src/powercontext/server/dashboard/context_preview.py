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

"""Run one explicit, scope-bound context preparation for the Dashboard."""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from powercontext.http import PreparedContext
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.session import same_origin

# Fixed order is also the budget priority. Include two memory hits for comparing lengths.
_LIMITS = {"memory": 2, "experience": 1, "profile": 1, "topic-memory": 1}


def _configured_max_entries(request: Request) -> int | None:
    application = getattr(request.app.state, "application", None)
    runtime = getattr(application, "_runtime", application)
    value = getattr(runtime, "context_assembly_max_entries", None)
    return value if isinstance(value, int) and value >= 1 else None


async def preview(request: Request) -> Response:
    if not same_origin(request):
        return Response(status_code=403)
    form = await request.form()
    scope = str(form.get("scope") or "")
    question = str(form.get("question") or "")
    budget = str(form.get("budget") or "")
    families = [str(item) for item in form.getlist("family")]
    if (
        not scope.strip()
        or len(scope) > 256
        or not question.strip()
        or len(question) > 8192
        or not families
        or len(families) != len(set(families))
        or any(family not in _LIMITS for family in families)
        or not budget.isascii()
        or not budget.isdecimal()
        or len(budget) > 5
        or not 512 <= int(budget) <= 32768
    ):
        return Response(status_code=422)
    api = DashboardAPI(request)
    max_entries = _configured_max_entries(request)
    selected_keys = [key for key in _LIMITS if key in families]
    if max_entries is not None and len(selected_keys) > max_entries:
        await api.client.aclose()
        return JSONResponse(
            {"error": "context-assembly-entry-limit", "max_entries": max_entries},
            status_code=422,
            headers={"Cache-Control": "private, no-store"},
        )
    if max_entries is not None:
        limits = {key: 1 for key in selected_keys}
        if "memory" in limits and sum(limits.values()) < max_entries:
            limits["memory"] = min(_LIMITS["memory"], max_entries - sum(limits.values()) + 1)
        sections = [{"family": key, "limit": limits[key]} for key in selected_keys]
    else:
        sections = [{"family": key, "limit": _LIMITS[key]} for key in selected_keys]
    payload = {
        "scope_id": scope,
        "query": question,
        "max_bytes": int(budget),
        "include_receipt": True,
        "assembly": {"sections": sections},
    }
    try:
        result = PreparedContext.model_validate(await api.read("/v1/context/prepare", payload))
    except ReadError as error:
        if error.status == 422:
            return JSONResponse(
                {"error": error.code, "max_entries": max_entries},
                status_code=422,
                headers={"Cache-Control": "private, no-store"},
            )
        return Response(status_code=403 if error.status in {401, 403, 404} else 503)
    except ValueError:
        return Response(status_code=502)
    finally:
        await api.client.aclose()

    # Return only the two evidence groups the preview uses. Keep diagnostics on their existing page.
    content = result.content or ""
    receipt = result.receipt
    return JSONResponse(
        {
            "content": content,
            "bytes": len(content.encode("utf-8")),
            "budget": int(budget),
            "receipt": None
            if receipt is None
            else receipt.model_dump(mode="json", exclude_unset=True, include={"selected", "omitted"}),
        },
        headers={"Cache-Control": "private, no-store"},
    )
