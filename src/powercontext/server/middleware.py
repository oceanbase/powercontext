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

"""ASGI authentication middleware provided by the PowerContext Server."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from powercontext.builtin.authz import PrincipalRef
from powercontext.builtin.authz._pat import current_pat
from powercontext.builtin.authz.errors import AccessDeniedError
from powercontext.http import ErrorDetail, ErrorResponse
from powercontext.http._generated.operations import (
    DOWNLOAD_REMOTE_SKILL_PACKAGE,
    ENROLL_REMOTE_SKILL_TARGET,
    LOGIN_ACCOUNT,
    OPERATIONS_BY_ROUTE,
    RECONCILE_REMOTE_SKILLS,
    RECORD_REMOTE_SKILL_RECEIPT,
    REGISTER_ORGANIZATION_ACCOUNT,
    RESET_ACCOUNT_PASSWORD,
    Operation,
)
from powercontext.server.authentication import (
    AuthenticationProvider,
    AuthenticationRejectedError,
    AuthenticationRequest,
    AuthenticationResult,
    CredentialContext,
    StaticBearerAuthenticationProvider,
    bearer_credential,
)
from powercontext.server.context import (
    bind_authentication,
    current_authentication,
    is_internal_bridge,
    reset_authentication,
)
from powercontext.server.dashboard.interactive import (
    _DASHBOARD,
    _DELEGATED,
    LOCAL_SESSION_COOKIE,
    SESSION_COOKIE,
    CompatibilitySessions,
    CsrfRejectedError,
    browser_transport,
    check_csrf,
    same_origin,
    session_secret,
)
from powercontext.server.dashboard.session import login_response
from powercontext.server.http_limits import RequestBodyTooLarge, is_bodyless_public_request
from powercontext.server.routing import credential_target

if TYPE_CHECKING:
    from powercontext.server.account_auth import AccountAuth

# Skip route resolution for deployment credentials outside the session-only API.
_SESSION_PREFIXES = tuple(
    op.path.partition("{")[0] for op in OPERATIONS_BY_ROUTE.values() if op.session_cookie == "required"
)
_REMOTE_SKILL_TARGET_PATHS = frozenset({
    ENROLL_REMOTE_SKILL_TARGET.path,
    RECONCILE_REMOTE_SKILLS.path,
    DOWNLOAD_REMOTE_SKILL_PACKAGE.path,
    RECORD_REMOTE_SKILL_RECEIPT.path,
})


class AuthenticationMiddleware:
    """Authenticate every protected external HTTP request through one Provider."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        provider: AuthenticationProvider | None,
        dashboard_enabled: bool = False,
        public_url: str | None = None,
        loopback_http: bool = False,
        authenticate_remote_skill: Callable[[Request], Awaitable[Response | None]] | None = None,
    ) -> None:
        self.app = app
        self._provider = provider
        self._dashboard_enabled = dashboard_enabled
        public = urlsplit(public_url) if public_url else None
        self._origin = f"{public.scheme}://{public.netloc}" if public else None
        self._loopback_http = loopback_http
        self._compatibility = CompatibilitySessions()
        self._authenticate_remote_skill = authenticate_remote_skill

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if is_internal_bridge():
            await self._admitted(scope, receive, send)
            return
        request = Request(scope, receive)
        path = scope["path"]
        scope["powercontext.origin"] = self._origin or ""
        scope["powercontext.loopback_http"] = self._loopback_http
        public = is_bodyless_public_request(scope, dashboard_enabled=self._dashboard_enabled)
        if not public and (
            _dashboard_path(path)
            or path.startswith((
                "/v1/org-bootstrap",
                "/v1/orgs/",
                "/v1/auth/",
                "/v1/admin/accounts/",
                "/v1/my/tokens",
                "/v1/my/sessions",
                "/v1/org-registration",
            ))
        ):
            send = _private_response(send)
        if path == ENROLL_REMOTE_SKILL_TARGET.path and request.method != ENROLL_REMOTE_SKILL_TARGET.method:
            response = JSONResponse(
                {"detail": "Method Not Allowed"}, status_code=405, headers={"Allow": ENROLL_REMOTE_SKILL_TARGET.method}
            )
            await response(scope, receive, send)
            return
        guard = getattr(getattr(scope.get("app"), "state", None), "organization_access_guard", None)
        metrics_scrape = request.method == "GET" and path == "/metrics"
        if guard is not None and not public and not metrics_scrape and await guard.access_required():
            await _error_response(
                "organization_access_required",
                "Organization storage requires enforced Server Access.",
                503,
                scope,
                receive,
                send,
            )
            return
        if request.method == "POST" and path in _REMOTE_SKILL_TARGET_PATHS:
            if self._authenticate_remote_skill is not None:
                rejection = await self._authenticate_remote_skill(request)
                if rejection is not None:
                    await rejection(scope, receive, send)
                    return
            await self.app(scope, receive, send)
            return
        if public:
            await self.app(scope, receive, send)
            return
        await self._dispatch(request, send)

    async def _dispatch(self, request: Request, send: Send) -> None:
        scope, receive = request.scope, request.receive
        path = scope["path"]
        account_auth = getattr(getattr(scope.get("app"), "state", None), "account_auth", None)
        if self._dashboard_enabled and _dashboard_path(path):
            scope["powercontext.compatibility"] = self._compatibility
            if request.method == "POST" and path in {"/dashboard/session", "/dashboard/join"}:
                if not browser_transport(request) or not same_origin(request):
                    await Response(status_code=403)(scope, receive, send)
                    return
                await self.app(scope, receive, send)
                return
        if request.method == "GET" and _account_page(
            path, dashboard=self._dashboard_enabled, accounts=account_auth is not None
        ):
            if not browser_transport(request):
                await _error_response("https_required", "HTTPS is required.", 400, scope, receive, send)
                return
            if path != "/dashboard/organizations":
                await self.app(scope, receive, send)
                return
        if request.method == "POST" and path in {
            REGISTER_ORGANIZATION_ACCOUNT.path,
            LOGIN_ACCOUNT.path,
            RESET_ACCOUNT_PASSWORD.path,
        }:
            await self._public_credentials(request, send)
            return
        if self._provider is None and account_auth is None:
            await self.app(scope, receive, send)
            return
        await self._protected(request, send, account_auth)

    async def _public_credentials(self, request: Request, send: Send) -> None:
        scope, receive = request.scope, request.receive
        if not browser_transport(request):
            await _error_response("https_required", "HTTPS is required.", 400, scope, receive, send)
            return
        # Non-browser API clients may omit Origin only for explicit JSON requests.
        browser = "origin" in request.headers or "sec-fetch-site" in request.headers
        content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if (browser and not same_origin(request)) or content_type != "application/json":
            await _error_response("csrf_rejected", "Invalid request origin.", 403, scope, receive, send)
            return
        await self.app(scope, receive, send)

    async def _authenticate(
        self, request: Request, account_auth: AccountAuth | None
    ) -> tuple[AuthenticationResult, Receive]:
        scope = request.scope
        authorizations = request.headers.getlist("authorization")
        delegated = scope.pop(_DELEGATED, None)
        if delegated is not None:
            if delegated is not current_authentication() or authorizations or "cookie" in request.headers:
                raise AuthenticationRejectedError
            return delegated, request.receive
        if authorizations:
            result = await self._bearer(request, authorizations, account_auth)
            if _requires_session(request):
                raise AccessDeniedError
            return result, request.receive
        if not ({SESSION_COOKIE, LOCAL_SESSION_COOKIE} & request.cookies.keys()):
            # Embedded identity providers may authenticate a trusted host without a Bearer header.
            if _requires_session(request):
                raise AuthenticationRejectedError
            return await self._configured_identity(request), request.receive
        return await self._session(request, account_auth)

    async def _session(
        self, request: Request, account_auth: AccountAuth | None
    ) -> tuple[AuthenticationResult, Receive]:
        scope = request.scope
        path = scope["path"]
        dashboard = self._dashboard_enabled and _dashboard_path(path)
        secret = session_secret(request)
        if secret is None or not browser_transport(request):
            raise AuthenticationRejectedError
        if not dashboard:
            operation = credential_target(scope)
            if not isinstance(operation, Operation) or not operation.session_cookie:
                raise AuthenticationRejectedError
        if secret.startswith("pc_sess_local_"):
            if not dashboard or not isinstance(self._provider, StaticBearerAuthenticationProvider):
                raise AuthenticationRejectedError
            result = self._compatibility.lookup(secret, self._provider)
        elif account_auth is not None:
            result = await account_auth.session(secret)
        else:
            raise AuthenticationRejectedError
        return result, await check_csrf(request, secret)

    async def _bearer(
        self, request: Request, authorizations: list[str], account_auth: AccountAuth | None
    ) -> AuthenticationResult:
        if len(authorizations) != 1:
            raise AuthenticationRejectedError
        credential = bearer_credential(authorizations[0], allow_pat=True)
        if credential is None:
            raise AuthenticationRejectedError
        if credential.startswith("pc_pat_"):
            if account_auth is None or not browser_transport(request):
                raise AuthenticationRejectedError
            result = await account_auth.pat(credential)
            if result.credential is None or result.credential.kind != "pat":
                raise AuthenticationRejectedError
            return result
        return await self._configured_identity(request)

    async def _configured_identity(self, request: Request) -> AuthenticationResult:
        if self._provider is None:
            raise AuthenticationRejectedError
        result = await self._provider.authenticate(
            AuthenticationRequest(
                transport="http",
                headers={k: v for k, v in request.headers.items() if k != "cookie"},
                client_host=_client_host(request.scope),
            )
        )
        if result.credential is None and result.credential_id is not None:
            result = replace(
                result,
                credential=CredentialContext(
                    "static_bearer" if isinstance(self._provider, StaticBearerAuthenticationProvider) else "external",
                    result.credential_id,
                ),
            )
        return result

    async def _protected(self, request: Request, send: Send, account_auth: AccountAuth | None) -> None:
        scope, receive = request.scope, request.receive
        try:
            result, receive = await self._authenticate(request, account_auth)
            tokens = bind_authentication(result)
        except ClientDisconnect:
            return
        except RequestBodyTooLarge:
            await _error_response("request_too_large", "Dashboard form exceeds the limit.", 413, scope, receive, send)
            return
        except CsrfRejectedError:
            await _error_response("csrf_rejected", "Invalid CSRF proof.", 403, scope, receive, send)
            return
        except AccessDeniedError:
            await _forbidden(scope, receive, send)
            return
        except AuthenticationRejectedError:
            await _error_response(
                "unauthorized",
                "A valid credential is required.",
                401,
                scope,
                receive,
                send,
                dashboard_enabled=self._dashboard_enabled,
            )
            return
        except Exception:
            await _error_response(
                "authentication_unavailable",
                "The authentication service is unavailable.",
                503,
                scope,
                receive,
                send,
                dashboard_enabled=self._dashboard_enabled,
            )
            return
        try:
            # Embedders can mount the Dashboard router independently of the bundled UI.
            if _dashboard_path(scope["path"]):
                scope[_DASHBOARD] = result
            await self._admitted(scope, receive, send)
        finally:
            scope.pop(_DASHBOARD, None)
            reset_authentication(tokens)

    async def _admitted(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (pat := current_pat.get()) is not None:
            app = scope.get("app")
            if (
                app is None
                or getattr(app.state, "access_mode", None) != "enforced"
                or getattr(app.state, "access_control", None) is None
            ):
                await _forbidden(scope, receive, send)
                return
            target = credential_target(scope)
            # The stateless MCP transport re-enters this gate for each projected operation.
            if not (
                (isinstance(target, Mount) and target.name == "mcp")
                or (isinstance(target, Operation) and pat.profile in target.pat_profiles)
            ):
                await _forbidden(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _dashboard_path(path: str) -> bool:
    return path == "/dashboard" or path.startswith("/dashboard/")


def _account_page(path: str, *, dashboard: bool, accounts: bool) -> bool:
    if dashboard:
        return path in {"/dashboard/login", "/dashboard/join", "/dashboard/reset"}
    return accounts and path in {"/dashboard/reset", "/dashboard/organizations"}


def _requires_session(request: Request) -> bool:
    path = request.scope["path"]
    if not path.startswith(_SESSION_PREFIXES):
        return path in {"/dashboard/account", "/dashboard/logout", "/dashboard/sharing", "/dashboard/sharing/options"}
    target = credential_target(request.scope)
    return isinstance(target, Operation) and target.session_cookie == "required"


def _private_response(send: Send) -> Send:
    async def protected(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = MutableHeaders(scope=message)
            headers["cache-control"] = "no-store"
            # Browsers suppress Origin on native form posts under no-referrer.
            headers["referrer-policy"] = "same-origin"
        await send(message)

    return protected


async def _forbidden(scope: Scope, receive: Receive, send: Send) -> None:
    await _error_response("forbidden", "Credential does not permit this operation.", 403, scope, receive, send)


class StaticBearerMiddleware(AuthenticationMiddleware):
    """Convenience composition for a fixed static bearer Principal."""

    def __init__(self, app: ASGIApp, *, token: str, principal: PrincipalRef | None = None) -> None:
        resolved = principal or PrincipalRef(type="service", id="server-token")
        super().__init__(app, provider=StaticBearerAuthenticationProvider(token, resolved))


def _client_host(scope: Scope) -> str | None:
    client = scope.get("client")
    return None if client is None else str(client[0])


async def _error_response(
    code: str,
    message: str,
    status_code: int,
    scope: Scope,
    receive: Receive,
    send: Send,
    *,
    dashboard_enabled: bool = False,
) -> None:
    if dashboard_enabled and _dashboard_path(scope["path"]) and browser_transport(Request(scope)):
        await login_response(status_code, rejected="authorization" in Request(scope).headers, request=Request(scope))(
            scope, receive, send
        )
        return
    response = JSONResponse(
        content=ErrorResponse(error=ErrorDetail(code=code, message=message, details=None)).model_dump(mode="json"),
        status_code=status_code,
        headers={"WWW-Authenticate": "Bearer"} if status_code == 401 else None,
    )
    await response(scope, receive, send)


__all__ = ["AuthenticationMiddleware", "StaticBearerMiddleware"]
