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

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from powercontext.http import ErrorDetail, ErrorResponse
from powercontext.http._generated.operations import ENROLL_REMOTE_SKILL_TARGET
from powercontext.server.context import is_internal_bridge
from powercontext.server.dashboard.session import DASHBOARD_SESSION_MAX_BODY_BYTES
from powercontext.server.middleware import is_bodyless_public_request

_PLUGIN_API = re.compile(r"^/(?:v1|dashboard)/plugins/[^/]+/api/")
_REMOTE_ENROLLMENT_MAX_BODY_BYTES = 8 * 1024


class HttpAdmissionMiddleware:
    """Bound concurrent external business responses; packaged Dashboard assets use no slot."""

    def __init__(self, app: ASGIApp, *, max_concurrent_requests: int, dashboard_enabled: bool = False) -> None:
        self.app = app
        self._max_requests = max_concurrent_requests
        self._active = 0
        self._dashboard_enabled = dashboard_enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Trusted in-process projections (MCP bridge and Dashboard subrequests) share the outer slot.
        # Dashboard subrequests still pass through body limits, authentication, and authorization.
        if scope["type"] != "http" or is_internal_bridge() or scope.get("powercontext.dashboard_subrequest"):
            await self.app(scope, receive, send)
            return
        # A browser fetches packaged scripts/styles concurrently, including during sign-in.
        # Exclude only this static mount, not public health routes, plugin APIs or Dashboard reads.
        if (
            self._dashboard_enabled
            and scope["method"] in {"GET", "HEAD"}
            and scope["path"].startswith("/dashboard/static/")
        ):
            await self.app(scope, receive, send)
            return
        if self._active >= self._max_requests:
            response = JSONResponse(
                ErrorResponse(
                    error=ErrorDetail(code="server_overloaded", message="The Server is at HTTP capacity.", details=None)
                ).model_dump(mode="json"),
                status_code=503,
                headers={"Retry-After": "1"},
            )
            await response(scope, receive, send)
            return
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


class HttpRequestBodyLimitMiddleware:
    """Bound external request bodies before downstream parsing."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_request_body_bytes: int,
        plugin_api_max_body_bytes: int | None = None,
        dashboard_enabled: bool = False,
    ) -> None:
        self.app = app
        self._max_body = max_request_body_bytes
        # Plugin routes declare their own limits under a separate deployment ceiling.
        self._plugin_max_body = plugin_api_max_body_bytes or max_request_body_bytes
        self._dashboard_enabled = dashboard_enabled

    def _limit(self, scope: Scope) -> int:
        path = scope["path"]
        if path == ENROLL_REMOTE_SKILL_TARGET.path:
            return min(self._max_body, _REMOTE_ENROLLMENT_MAX_BODY_BYTES)
        if self._dashboard_enabled and scope["method"] == "POST" and path == "/dashboard/session":
            return min(self._max_body, DASHBOARD_SESSION_MAX_BODY_BYTES)
        return self._plugin_max_body if _PLUGIN_API.match(path) else self._max_body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or is_internal_bridge():
            await self.app(scope, receive, send)
            return
        limit = self._limit(scope)
        if self._declared_too_large(scope, limit):
            await _reject_body(scope, receive, send)
            return
        if is_bodyless_public_request(scope, dashboard_enabled=self._dashboard_enabled):
            await self.app(scope, receive, send)
            return
        body = await self._receive_body(scope, receive, send, limit)
        if body is None:
            return
        await self.app(scope, _replay_body(body, receive), send)

    async def _receive_body(self, scope: Scope, receive: Receive, send: Send, limit: int) -> bytearray | None:
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                # The BaseHTTPMiddleware layers around this one fail if no response
                # is sent, so admission catches this outside them and ends the request.
                raise _RequestBodyDisconnected
            chunk = message.get("body", b"")
            if len(chunk) > limit - len(body):
                await _reject_body(scope, receive, send)
                return None
            body.extend(chunk)
            if not message.get("more_body", False):
                return body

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


def _replay_body(body: bytearray, receive: Receive) -> Receive:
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
    )
    await response(scope, receive, send)
