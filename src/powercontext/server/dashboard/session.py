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

"""Browser credential transport, restricted to dashboard pages."""

from urllib.parse import parse_qs, urlsplit

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.datastructures import Headers
from starlette.types import Scope

from powercontext.server.dashboard.navigation import (
    STARTUP_PAGE_RETURN_MAX,
    reading_return,
    request_reading_return,
)

COOKIE_NAME = "powercontext_dashboard_token"
DASHBOARD_SESSION_DEFAULT_BODY_BYTES = 32 * 1024
# Form encoding can triple a bounded destination and the 4096-character token.
DASHBOARD_SESSION_MAX_BODY_BYTES = 3 * STARTUP_PAGE_RETURN_MAX + 3 * 4096 + 32


def _session_body_too_large(body_size: int, next_url: str | None) -> bool:
    if body_size <= DASHBOARD_SESSION_DEFAULT_BODY_BYTES:
        return False
    if next_url is None:
        return True
    maximum = max(
        DASHBOARD_SESSION_DEFAULT_BODY_BYTES,
        3 * len(next_url.encode()) + 3 * 4096 + 32,
    )
    return body_size > maximum


def same_origin(request: Request) -> bool:
    """Return whether the browser Origin matches this request's host and scheme."""

    origin = request.headers.get("origin")
    if not origin:
        return False
    parsed = urlsplit(origin)
    return parsed.netloc == request.headers.get("host") and parsed.scheme == request.url.scheme


def login_response(
    status: int = 401, *, rejected: bool = False, request: Request | None = None, next_url: str | None = None
) -> HTMLResponse:
    from powercontext.server.dashboard.preferences import presentation, remember_language
    from powercontext.server.dashboard.routes import ENV

    response = HTMLResponse(
        ENV.get_template("login.html").render(
            **presentation(request),
            status=status,
            rejected=rejected,
            next_url=reading_return(next_url) or (request_reading_return(request) if request is not None else None),
        ),
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Dashboard-HTML": "1"},
    )
    if request is not None:
        remember_language(response, request)
    return response


def authentication_headers(scope: Scope) -> dict[str, str]:
    headers = dict(Headers(scope=scope))
    if scope["path"].startswith("/dashboard/") and "authorization" not in headers:
        token = Request(scope).cookies.get(COOKIE_NAME)
        if token:
            headers["authorization"] = f"Bearer {token}"
    return headers


async def save_session(request: Request) -> HTMLResponse | RedirectResponse:
    if not same_origin(request):
        return HTMLResponse(status_code=403)
    length = request.headers.get("content-length", "0")
    if not length.isdecimal() or len(length) > 6 or int(length) > DASHBOARD_SESSION_MAX_BODY_BYTES:
        return HTMLResponse(status_code=413)
    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > DASHBOARD_SESSION_MAX_BODY_BYTES - len(body):
            return HTMLResponse(status_code=413)
        body.extend(chunk)
    try:
        fields = parse_qs(body.decode(), keep_blank_values=True, max_num_fields=2)
        if fields.keys() - {"token", "next"} or any(len(values) != 1 for values in fields.values()):
            return (
                HTMLResponse(status_code=413)
                if len(body) > DASHBOARD_SESSION_DEFAULT_BODY_BYTES
                else login_response(request=request)
            )
        token = fields.get("token", [""])[0].strip()
        next_url = reading_return(fields.get("next", [""])[0])
    except (ValueError, UnicodeDecodeError):
        return (
            HTMLResponse(status_code=413)
            if len(body) > DASHBOARD_SESSION_DEFAULT_BODY_BYTES
            else login_response(request=request)
        )
    if _session_body_too_large(len(body), next_url):
        return HTMLResponse(status_code=413)
    if len(token) > 4096 or any(ord(char) < 33 or ord(char) > 126 for char in token):
        return login_response(rejected=True, request=request, next_url=next_url)
    response = RedirectResponse(next_url or "/dashboard/home", status_code=303, headers={"Cache-Control": "no-store"})
    if token:
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=28800,
            path="/dashboard",
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="strict",
        )
    else:
        response.delete_cookie(COOKIE_NAME, path="/dashboard")
    return response
