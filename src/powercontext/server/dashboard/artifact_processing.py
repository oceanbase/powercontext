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

"""Render passive processing evidence without loading saved-content pages."""

import asyncio
import logging
from time import monotonic
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import Request
from fastapi.responses import HTMLResponse

from powercontext._logging import error_category, log_safely
from powercontext.server.dashboard.api import DashboardAPI, ReadError, segment
from powercontext.server.dashboard.preferences import presentation

logger = logging.getLogger(__name__)


async def artifact_processing_status(request: Request, scope: str, family: str) -> HTMLResponse:
    from powercontext.server.dashboard.routes import ENV

    api = DashboardAPI(request)
    started = monotonic()
    deadline = asyncio.timeout(3)
    read_started = read_finished = None
    try:
        async with deadline:
            read_started = monotonic()
            try:
                value = await api.read(
                    f"/v1/scopes/{segment(scope)}/processing-status?" + urlencode({"family": family})
                )
            finally:
                read_finished = monotonic()
        ctx = presentation(request)

        def destination(page, **params):
            return "/dashboard/" + page + "?" + urlencode({"scope": scope, "lang": ctx["language"], **params})

        return HTMLResponse(
            ENV.get_template("components/artifact-processing-result.html").render(
                **ctx,
                status=value,
                destination=destination,
                drawer_id="processing-" + uuid4().hex,
            ),
            headers={"Cache-Control": "no-store"},
        )
    except (ReadError, TimeoutError) as error:
        status = error.status if isinstance(error, ReadError) else 503
        code = error.code if isinstance(error, ReadError) else "request_timeout"
        log_safely(
            logger,
            logging.WARNING,
            "Dashboard processing inspection failed",
            extra={
                "event": "dashboard.processing.failed",
                "operation": "dashboard.processing",
                "unit": "stage",
                "outcome": "failure",
                "reason": "deadline_expired"
                if deadline.expired()
                else ("api_error" if isinstance(error, ReadError) else "unexpected_timeout"),
                "duration_ms": max(monotonic() - started, 0) * 1000,
                "read_started_monotonic": read_started,
                "read_finished_monotonic": read_finished,
                "status_code": status,
                "error_code": code,
                "error_category": error_category(code, status_code=status),
            },
        )
        return HTMLResponse(
            status_code=status,
            headers={"Cache-Control": "no-store"},
        )
    finally:
        await api.client.aclose()
