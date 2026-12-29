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

"""Dashboard member authentication and standalone deployment sign-in."""

import secrets
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from powercontext.http._generated.models import PermissionProfile, ResourceMode
from powercontext.http._generated.operations import TOKEN_SCOPE_LIMIT
from powercontext.server.authentication import AuthenticationRejectedError, StaticBearerAuthenticationProvider
from powercontext.server.context import current_authentication
from powercontext.server.dashboard.interactive import (
    CsrfRejectedError,
    clear_session_cookie,
    csrf_token,
    session_secret,
    set_session_cookie,
)
from powercontext.server.dashboard.interactive import (
    same_origin as same_origin,
)
from powercontext.server.dashboard.navigation import reading_return, request_reading_return
from powercontext.server.dashboard.preferences import presentation, remember_language
from powercontext.server.http_limits import DASHBOARD_SESSION_MAX_BODY_BYTES
from powercontext.server.organization.application import OrganizationError


def _challenge_cookie(request: Request) -> str:
    return "__Host-pc_signin" if request.url.scheme == "https" else "pc_signin"


def login_response(
    status: int = 401, *, rejected: bool = False, request: Request | None = None, next_url: str | None = None
) -> HTMLResponse:
    from powercontext.server.dashboard.routes import ENV

    state = request.app.state if request is not None else None
    nonce = request.cookies.get(_challenge_cookie(request)) if request is not None else None
    if not nonce or len(nonce) != 43 or not nonce.isascii():
        nonce = secrets.token_urlsafe(32)
    response = HTMLResponse(
        ENV.get_template("login.html").render(
            **presentation(request),
            status=status,
            rejected=rejected,
            member_login=getattr(state, "account_auth", None) is not None,
            deployment_login=isinstance(
                getattr(state, "authentication_provider", None), StaticBearerAuthenticationProvider
            ),
            nonce=nonce,
            next_url=reading_return(next_url) or (request_reading_return(request) if request is not None else None),
        ),
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Dashboard-HTML": "1"},
    )
    if request is not None:
        response.set_cookie(
            _challenge_cookie(request),
            nonce,
            path="/",
            max_age=600,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="strict",
        )
        remember_language(response, request)
    return response


async def login(request: Request) -> HTMLResponse:
    return login_response(status=200, request=request)


async def _sign_in(request: Request, fields: dict[str, list[str]]) -> str:
    if fields.keys() <= {"token", "next"}:
        provider = request.app.state.authentication_provider
        token = fields.get("token", [""])[0]
        if not isinstance(provider, StaticBearerAuthenticationProvider) or not token or len(token) > 4096:
            raise AuthenticationRejectedError
        return await request.scope["powercontext.compatibility"].issue(provider, token)
    nonce = request.cookies.get(_challenge_cookie(request))
    provided = fields.get("csrf", [""])[0]
    if not nonce or not secrets.compare_digest(nonce.encode(), provided.encode()):
        raise CsrfRejectedError
    auth = request.app.state.account_auth
    if auth is None or fields.keys() - {"email", "password", "csrf", "next"}:
        raise AuthenticationRejectedError
    return await auth.login(fields.get("email", [""])[0], fields.get("password", [""])[0])


async def save_session(request: Request) -> HTMLResponse | RedirectResponse:
    if not same_origin(request):
        return HTMLResponse(status_code=403)
    body = await request.body()
    if len(body) > DASHBOARD_SESSION_MAX_BODY_BYTES:
        return HTMLResponse(status_code=413)
    try:
        fields = parse_qs(body.decode(), keep_blank_values=True, max_num_fields=4, errors="strict")
        if any(len(values) != 1 for values in fields.values()):
            return login_response(request=request)
        next_url = reading_return(fields.get("next", [""])[0])
    except ValueError:
        return login_response(request=request)
    try:
        secret = await _sign_in(request, fields)
    except CsrfRejectedError:
        return HTMLResponse(status_code=403)
    except AuthenticationRejectedError:
        return login_response(rejected=True, request=request, next_url=next_url)
    except OrganizationError as error:
        response = login_response(error.status, rejected=True, request=request, next_url=next_url)
        if error.status == 429:
            response.headers["Retry-After"] = str(getattr(error, "retry_after", 60))
        return response
    except Exception:
        # Storage driver exceptions may contain SQL parameters.
        return login_response(503, request=request, next_url=next_url)
    response = RedirectResponse(next_url or "/dashboard/home", status_code=303, headers={"Cache-Control": "no-store"})
    set_session_cookie(request, response, secret)
    response.delete_cookie(_challenge_cookie(request), path="/", secure=request.url.scheme == "https", httponly=True)
    return response


async def logout(request: Request) -> Response:
    secret = session_secret(request)
    if secret is None:
        return Response(status_code=401)
    if secret.startswith("pc_sess_local_"):
        request.scope["powercontext.compatibility"].logout(secret)
    else:
        try:
            await request.app.state.account_auth.logout(secret)
        except OrganizationError as error:
            return Response(status_code=error.status)
        except Exception:
            return Response(status_code=503)
    response = RedirectResponse("/dashboard/login", status_code=303)
    clear_session_cookie(request, response)
    return response


async def account_page(request: Request) -> Response:
    from powercontext.server.dashboard.routes import ENV

    page = request.url.path.rsplit("/", 1)[-1]
    auth = current_authentication()
    if page in {"account", "sharing"} and (
        auth is None or auth.credential is None or auth.credential.kind != "session"
    ):
        return Response(status_code=403)
    if page == "organizations" and (
        auth is None or auth.subject.type != "user" or "authorization" not in request.headers
    ):
        return Response(status_code=403)
    if request.app.state.account_auth is None:
        return Response(status_code=404)
    display = presentation(request)
    if page == "sharing":
        display["sharing"] = {
            key.removeprefix("sharing_"): text for key, text in display["t"].items() if key.startswith("sharing_")
        }
        display["worker_configured"] = request.app.state.organization._background_principal is not None
    response = HTMLResponse(
        ENV.get_template("sharing.html" if page == "sharing" else "account.html").render(
            **display,
            page=page,
            csrf=csrf_token(request),
            config=request.app.state.account_auth.config,
            profiles=PermissionProfile,
            resource_modes=ResourceMode,
            scope_limit=TOKEN_SCOPE_LIMIT,
            dashboard_enabled=request.app.state.dashboard_enabled,
        ),
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
    remember_language(response, request)
    return response


async def invitation_details(request: Request) -> Response:
    if request.app.state.organization is None:
        return Response(status_code=404)
    try:
        data = await request.json()
    except ValueError:
        return Response(status_code=400)
    if not isinstance(data, dict) or not isinstance(code := data.get("code"), str) or not 0 < len(code) <= 256:
        return Response(status_code=400)
    try:
        return JSONResponse(await request.app.state.organization.invitation_info(code))
    except OrganizationError as error:
        return Response(status_code=error.status)
    except Exception:
        return Response(status_code=503)
