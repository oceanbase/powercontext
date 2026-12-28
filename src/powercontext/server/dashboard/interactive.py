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

"""Opaque browser credentials, CSRF binding, and in-process Dashboard delegation."""

from __future__ import annotations

import hmac
import re
from dataclasses import dataclass
from hashlib import sha256
from secrets import token_hex, token_urlsafe
from time import monotonic
from urllib.parse import parse_qsl, urlencode, urlsplit

from starlette.datastructures import FormData, MutableHeaders
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from powercontext.server.authentication import (
    AuthenticationRejectedError,
    AuthenticationRequest,
    AuthenticationResult,
    CredentialContext,
    StaticBearerAuthenticationProvider,
)
from powercontext.server.context import current_authentication, dashboard_delegation
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.http_limits import limited_body, replay_body
from powercontext.transport import is_loopback_host

SESSION_COOKIE = "__Host-pc_session"
LOCAL_SESSION_COOKIE = "pc_session"
_DASHBOARD = "powercontext.dashboard_parent"
_DELEGATED = "powercontext.dashboard_delegation"
_SESSION_AGE = 7 * 86400
_IDLE_TIMEOUT = 8 * 3600
_SAFE = {"GET", "HEAD", "OPTIONS"}


class CsrfRejectedError(PermissionError):
    """An interactive write lacks proof of same-origin intent."""


def browser_transport(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    client = request.client
    return bool(
        request.scope.get("powercontext.loopback_http")
        and client is not None
        and is_loopback_host(client.host)
        and is_loopback_host(request.url.hostname or "")
        and not request.scope.get("powercontext.origin", "").startswith("https:")
    )


def _origin(value: str) -> tuple[str, str, int]:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or value != f"{parsed.scheme}://{parsed.netloc}"
        or parsed.netloc.endswith(":")
        or any(c.isspace() or c == "\\" for c in parsed.netloc)
    ):
        raise ValueError("Invalid HTTP origin.")  # noqa: TRY003
    port = parsed.port
    return parsed.scheme, parsed.hostname, port if port is not None else (443 if parsed.scheme == "https" else 80)


def same_origin(request: Request) -> bool:
    """Use the configured public origin when present. Ignore all forwarding headers."""
    origins = request.headers.getlist("origin")
    if len(origins) != 1 or len(request.headers.getlist("host")) != 1:
        return False
    expected = request.scope.get("powercontext.origin") or f"{request.url.scheme}://{request.url.netloc}"
    try:
        return _origin(origins[0]) == _origin(expected)
    except ValueError:
        return False


def _cookie_name(request: Request) -> str:
    return SESSION_COOKIE if request.url.scheme == "https" else LOCAL_SESSION_COOKIE


def session_secret(request: Request) -> str | None:
    name = _cookie_name(request)
    values = [
        pair.partition("=")[2].strip()
        for header in request.headers.getlist("cookie")
        for pair in header.split(";")
        if pair.partition("=")[0].strip() == name
    ]
    return values[0] if len(values) == 1 and re.fullmatch("pc_sess_[A-Za-z0-9_-]+", values[0]) else None


def set_session_cookie(request: Request, response: Response, secret: str) -> None:
    if not browser_transport(request):
        raise AuthenticationRejectedError
    response.set_cookie(
        _cookie_name(request),
        secret,
        max_age=_SESSION_AGE,
        path="/",
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
    )


def clear_session_cookie(request: Request, response: Response) -> None:
    response.delete_cookie(
        _cookie_name(request), path="/", httponly=True, secure=request.url.scheme == "https", samesite="lax"
    )


def csrf_for_secret(secret: str) -> str:
    return hmac.digest(secret.encode(), b"powercontext-csrf-v1", "sha256").hex()


def csrf_token(request: Request) -> str | None:
    if current_authentication() is None or "authorization" in request.headers:
        return None
    secret = session_secret(request)
    return csrf_for_secret(secret) if secret else None


async def dashboard_form(request: Request) -> FormData:
    form = request.scope.get("powercontext.dashboard_form")
    return form if form is not None else await request.form()


async def submission_form(request: Request, *, limit: int) -> FormData:
    if not same_origin(request):
        raise ReadError(403, "cross_origin_request")
    if len(await request.body()) > limit:
        raise ReadError(413, "invalid_request")
    return await dashboard_form(request)


async def check_csrf(request: Request, secret: str) -> Receive:
    if request.method in _SAFE:
        return request.receive
    if not same_origin(request):
        raise CsrfRejectedError
    tokens = request.headers.getlist("x-csrf-token")
    receive = request.receive
    if (
        not tokens
        and request.url.path.startswith("/dashboard/")
        and request.headers.get("content-type", "").partition(";")[0].strip().lower()
        == "application/x-www-form-urlencoded"
    ):
        from powercontext.server.dashboard.prompts_editor import MAX_BODY_BYTES

        limit = min(MAX_BODY_BYTES, request.scope.get("powercontext.body_limit", MAX_BODY_BYTES))
        raw = await limited_body(request, limit)
        try:
            pairs = parse_qsl(raw.decode(), keep_blank_values=True, errors="strict", max_num_fields=1000)
        except ValueError as error:
            raise CsrfRejectedError from error
        tokens = [value for name, value in pairs if name == "csrf"]
        fields = FormData([(name, value) for name, value in pairs if name != "csrf"])
        request.scope["powercontext.dashboard_form"] = fields
        # Raw-body handlers must receive only the application fields, including repeated values.
        body = bytearray(urlencode(fields.multi_items()), "ascii")
        MutableHeaders(scope=request.scope)["content-length"] = str(len(body))
        receive = replay_body(body, receive)
    if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode(), csrf_for_secret(secret).encode()):
        raise CsrfRejectedError
    return receive


@dataclass(slots=True)
class _CompatibilitySession:
    identity: AuthenticationResult
    fingerprint: str
    created: float
    last_seen: float


class CompatibilitySessions:
    """Process-local browser sessions for a single-instance deployment administrator."""

    def __init__(self) -> None:
        self._active: dict[bytes, _CompatibilitySession] = {}

    async def issue(self, provider: StaticBearerAuthenticationProvider, token: str) -> str:
        result = await provider.authenticate(AuthenticationRequest("http", {"authorization": f"Bearer {token}"}, None))
        secret = "pc_sess_local_" + token_urlsafe(32)
        credential_id = "session:" + token_hex(16)
        identity = AuthenticationResult(
            result.subject, credential_id=credential_id, credential=CredentialContext("static_bearer", credential_id)
        )
        now = monotonic()
        if len(self._active) >= 4096:
            oldest = min(self._active, key=lambda key: self._active[key].last_seen)
            del self._active[oldest]
        self._active[sha256(secret.encode()).digest()] = _CompatibilitySession(
            identity, provider.bearer_digest, now, now
        )
        return secret

    def logout(self, secret: str) -> None:
        self._active.pop(sha256(secret.encode()).digest(), None)

    def lookup(self, secret: str, provider: StaticBearerAuthenticationProvider) -> AuthenticationResult:
        session = self._active.get(sha256(secret.encode()).digest())
        now = monotonic()
        if (
            session is None
            or not hmac.compare_digest(session.fingerprint, provider.bearer_digest)
            or now >= session.created + _SESSION_AGE
            or now >= session.last_seen + _IDLE_TIMEOUT
        ):
            self.logout(secret)
            raise AuthenticationRejectedError
        session.last_seen = now
        return session.identity


def dashboard_app(request: Request) -> ASGIApp:
    """Tie delegation to the active parent scope as ContextVars can outlive the request."""
    parent = request.scope
    identity = current_authentication()
    if identity is None:
        return request.app

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        if (
            parent.get(_DASHBOARD) is not identity
            or identity is not current_authentication()
            or not scope["path"].startswith("/v1/")
            or scope["path"].startswith(("/v1/auth/", "/v1/admin/", "/v1/my/tokens", "/v1/my/sessions"))
        ):
            await Response(status_code=403)(scope, receive, send)
            return
        scope[_DELEGATED] = identity
        token = dashboard_delegation.set(True)
        try:
            await request.app(scope, receive, send)
        finally:
            dashboard_delegation.reset(token)

    return dispatch
