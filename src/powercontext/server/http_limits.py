# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Process-local HTTP admission before downstream parsing and execution."""

from __future__ import annotations

import re

from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from powercontext.http import ErrorDetail, ErrorResponse
from powercontext.http._generated.operations import ENROLL_REMOTE_SKILL_TARGET
from powercontext.server.context import is_internal_bridge

_BODYLESS_PUBLIC_PATHS = frozenset({"/", "/docs", "/health/live", "/health/ready"})
_PLUGIN_ASSET = re.compile(r"^/dashboard/plugins/[a-z][a-z0-9-]*/ui/")
_PLUGIN_API = re.compile(r"^/(?:v1|dashboard)/plugins/[^/]+/api/")
_REMOTE_ENROLLMENT_MAX_BODY_BYTES = 8 * 1024
DASHBOARD_SESSION_MAX_BODY_BYTES = 32 * 1024


def is_bodyless_public_request(scope: Scope, *, dashboard_enabled: bool) -> bool:
    if scope["method"] not in {"GET", "HEAD"}:
        return False
    path = scope["path"]
    return (
        path in _BODYLESS_PUBLIC_PATHS
        or path == "/dashboard/static/account.js"
        or (
            dashboard_enabled
            and (
                path.startswith("/dashboard/static/")
                # Plugin page files are plugin code and assets, never user data.
                or path == "/dashboard/plugins/_client.js"
                or _PLUGIN_ASSET.match(path) is not None
            )
        )
    )


class HttpAdmissionMiddleware:
    """Bound concurrent external response lifetimes."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_concurrent_requests: int,
        max_request_body_bytes: int,
        plugin_api_max_body_bytes: int | None,
        dashboard_enabled: bool,
    ) -> None:
        self.app = app
        self._max_requests = max_concurrent_requests
        self._active = 0
        self._max_body = max_request_body_bytes
        self._plugin_max_body = plugin_api_max_body_bytes or max_request_body_bytes
        self._dashboard_enabled = dashboard_enabled

    def _limit(self, scope: Scope) -> int:
        path = scope["path"]
        if path == ENROLL_REMOTE_SKILL_TARGET.path:
            return min(self._max_body, _REMOTE_ENROLLMENT_MAX_BODY_BYTES)
        if self._dashboard_enabled and scope["method"] == "POST" and path == "/dashboard/session":
            return min(self._max_body, DASHBOARD_SESSION_MAX_BODY_BYTES)
        return self._plugin_max_body if _PLUGIN_API.match(path) else self._max_body

    @staticmethod
    def _declared_too_large(scope: Scope, limit: int) -> bool:
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    if int(value) > limit:
                        return True
                except ValueError:
                    continue
        return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # MCP's trusted in-process HTTP projection belongs to its admitted request.
        if scope["type"] != "http" or is_internal_bridge():
            await self.app(scope, receive, send)
            return
        if self._active >= self._max_requests:
            response = JSONResponse(
                ErrorResponse(
                    error=ErrorDetail(code="server_overloaded", message="The Server is at HTTP capacity.", details=None)
                ).model_dump(mode="json"),
                status_code=503,
                headers={"Retry-After": "1", "Cache-Control": "no-store"},
            )
            await response(scope, receive, send)
            return
        # Reject declared oversize before authentication can touch session or PAT activity.
        # Streaming uploads still wait for authentication before buffering any bytes.
        limit = self._limit(scope)
        if self._declared_too_large(scope, limit):
            await _reject_body(scope, receive, send)
            return
        scope["powercontext.body_limit"] = limit
        # Admission has no await between checking capacity and reserving a slot.
        self._active += 1
        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                self._active -= 1

        trailers = False

        async def send_response(message: Message) -> None:
            nonlocal trailers
            if message["type"] == "http.response.start":
                trailers = message.get("trailers", False)
            await send(message)
            if (message["type"] == "http.response.body" and not message.get("more_body", False) and not trailers) or (
                message["type"] == "http.response.trailers" and not message.get("more_trailers", False)
            ):
                release()

        try:
            await self.app(scope, receive, send_response)
        except _RequestBodyDisconnected:
            return
        finally:
            release()


class _RequestBodyDisconnected(Exception):
    """The client left before its request body arrived."""


class RequestBodyTooLarge(ValueError):
    """The streaming request exceeded its applicable byte limit."""


async def limited_body(request: Request, limit: int) -> bytearray:
    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > limit - len(body):
            raise RequestBodyTooLarge
        body.extend(chunk)
    return body


class HttpRequestBodyLimitMiddleware:
    """Bound external request bodies before downstream parsing."""

    def __init__(self, app: ASGIApp, *, dashboard_enabled: bool) -> None:
        self.app = app
        self._dashboard_enabled = dashboard_enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or is_internal_bridge():
            await self.app(scope, receive, send)
            return
        if is_bodyless_public_request(scope, dashboard_enabled=self._dashboard_enabled):
            await self.app(scope, receive, send)
            return
        if "powercontext.dashboard_form" in scope:
            # The session guard already bounded and decoded the form.
            await self.app(scope, receive, send)
            return
        try:
            body = await limited_body(Request(scope, receive), scope["powercontext.body_limit"])
        except ClientDisconnect as error:
            raise _RequestBodyDisconnected from error
        except RequestBodyTooLarge:
            await _reject_body(scope, receive, send)
            return
        await self.app(scope, replay_body(body, receive), send)


def replay_body(body: bytearray, receive: Receive) -> Receive:
    complete = False

    async def replay() -> Message:
        nonlocal complete
        if complete:
            return await receive()
        complete = True
        chunk = bytes(body)
        body.clear()
        return {"type": "http.request", "body": chunk, "more_body": False}

    return replay


async def _reject_body(scope: Scope, receive: Receive, send: Send) -> None:
    response = JSONResponse(
        ErrorResponse(
            error=ErrorDetail(
                code="request_too_large", message="The HTTP request body exceeds the limit.", details=None
            )
        ).model_dump(mode="json"),
        status_code=413,
        headers={"Cache-Control": "no-store"},
    )
    await response(scope, receive, send)
