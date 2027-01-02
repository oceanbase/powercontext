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

"""Minimal transport access logging for the ready-to-run Server."""

from __future__ import annotations

import asyncio
import logging
import re
from time import perf_counter
from typing import Any

import httpx
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from typing_extensions import override

from powercontext._logging import log_safely
from powercontext.server.context import current_request_id, is_internal_bridge

logger = logging.getLogger("powercontext.server.access")


class HttpAccessLogMiddleware:
    """Log one completion record for each external HTTP request."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        skip_paths: tuple[str, ...] = (),
        operations: dict[tuple[str, str], str] | None = None,
    ) -> None:
        self.app = app
        self.skip_paths = skip_paths
        self.operations = operations or {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or is_internal_bridge() or scope["path"].startswith(self.skip_paths):
            await self.app(scope, receive, send)
            return

        started_at = perf_counter()
        status_code = 500

        async def send_with_access_log(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                _log_transport_completion(
                    transport="http",
                    operation=_http_operation(scope, self.operations),
                    outcome="success" if status_code < 400 else "failure",
                    started_at=started_at,
                    status_code=status_code,
                    request_id=_scope_request_id(scope),
                )

        try:
            await self.app(scope, receive, send_with_access_log)
        except asyncio.CancelledError:
            _log_transport_completion(
                transport="http",
                operation=_http_operation(scope, self.operations),
                outcome="cancelled",
                started_at=started_at,
                request_id=_scope_request_id(scope),
            )
            raise


class McpAccessLogMiddleware(Middleware):
    """Log logical MCP protocol requests instead of Streamable HTTP frames."""

    @override
    async def on_request(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        started_at = perf_counter()
        try:
            result = await call_next(context)
        except asyncio.CancelledError:
            _log_transport_completion(
                transport="mcp",
                operation=_mcp_operation(context),
                outcome="cancelled",
                started_at=started_at,
                request_id=current_request_id(),
            )
            raise
        except Exception as error:
            status_code, error_code = _mcp_http_failure(error)
            _log_transport_completion(
                transport="mcp",
                operation=_mcp_operation(context),
                outcome="failure",
                started_at=started_at,
                request_id=current_request_id(),
                status_code=status_code,
                error_code=error_code,
            )
            raise
        _log_transport_completion(
            transport="mcp",
            operation=_mcp_operation(context),
            outcome="success",
            started_at=started_at,
            request_id=current_request_id(),
        )
        return result


def _mcp_http_failure(error: BaseException) -> tuple[int | None, str | None]:
    """Find the HTTP status behind a FastMCP projection wrapper without its body text."""

    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, httpx.HTTPStatusError):
            response = cause.response
            code: str | None = None
            try:
                payload = response.json()
            except Exception:
                payload = None
            if isinstance(payload, dict):
                error_payload = payload.get("error")
                candidate = error_payload.get("code") if isinstance(error_payload, dict) else None
                if isinstance(candidate, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", candidate):
                    code = candidate
            return response.status_code, code
        cause = cause.__cause__ or cause.__context__
    return None, None


def _http_operation(scope: Scope, operations: dict[tuple[str, str], str]) -> str:
    route = scope.get("route")
    operation_id = getattr(route, "operation_id", None)
    # Authentication can reject before routing; use the same declared map as metrics and tracing.
    return (
        operation_id if isinstance(operation_id, str) else operations.get((scope["method"], scope["path"]), "unmatched")
    )


def _mcp_operation(context: MiddlewareContext[Any]) -> str:
    return f"mcp.{(context.method or 'unknown').replace('/', '.')}"


def _scope_request_id(scope: Scope) -> str | None:
    state = scope.get("state")
    if not isinstance(state, dict):
        return None
    request_id = state.get("request_id")
    return request_id if isinstance(request_id, str) else None


def _log_transport_completion(
    *,
    transport: str,
    operation: str,
    outcome: str,
    started_at: float,
    request_id: str | None,
    status_code: int | None = None,
    error_code: str | None = None,
) -> None:
    extra = {
        "event": "transport.request.completed",
        "operation": operation,
        "outcome": outcome,
        "request_id": request_id,
        "transport": transport,
        "unit": "transport",
        "duration_ms": max(perf_counter() - started_at, 0) * 1_000,
    }
    if status_code is not None:
        extra["status_code"] = status_code
    if error_code is not None:
        extra["error_code"] = error_code
    level = logging.ERROR if status_code is not None and status_code >= 500 else logging.INFO
    log_safely(logger, level, "PowerContext transport request completed", extra=extra)


__all__ = ["HttpAccessLogMiddleware", "McpAccessLogMiddleware"]
