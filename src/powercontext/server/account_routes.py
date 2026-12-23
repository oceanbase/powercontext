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

"""First-party session endpoints and deployment-authorized account recovery."""

from typing import Annotated

from fastapi import Depends, Request, Response

from powercontext.builtin.authz.errors import AccessUnavailableError
from powercontext.http._generated import models, operations
from powercontext.server.account_auth import AccountAuth
from powercontext.server.account_passwords import invalid_credentials
from powercontext.server.context import current_authentication
from powercontext.server.dashboard.interactive import (
    browser_transport,
    clear_session_cookie,
    csrf_for_secret,
    session_secret,
    set_session_cookie,
)
from powercontext.server.organization.application import OrganizationError


def account_auth(request: Request, response: Response) -> AccountAuth:
    if not browser_transport(request):
        raise OrganizationError(400, "https_required", "HTTPS is required.")
    response.headers["Cache-Control"] = "no-store"
    service = getattr(request.app.state, "account_auth", None)
    if service is None:
        raise AccessUnavailableError("organization_management_unavailable")
    return service


def _secret(request: Request) -> str:
    result = current_authentication()
    secret = session_secret(request)
    if result is None or result.credential is None or result.credential.kind != "session" or not secret:
        raise invalid_credentials()
    return secret


Auth = Annotated[AccountAuth, Depends(account_auth)]
Secret = Annotated[str, Depends(_secret)]


async def login(payload: models.AccountLoginRequest, auth: Auth, request: Request, response: Response):
    secret = await auth.login(payload.email, payload.password)
    info = await auth.info(secret)
    set_session_cookie(request, response, secret)
    return {**info, "csrf_token": csrf_for_secret(secret)}


async def session(auth: Auth, secret: Secret):
    return {**await auth.info(secret), "csrf_token": csrf_for_secret(secret)}


async def logout(auth: Auth, secret: Secret, request: Request):
    await auth.logout(secret)
    response = Response(status_code=204)
    clear_session_cookie(request, response)
    return response


async def reauthenticate(payload: models.AccountReauthentication, auth: Auth, secret: Secret):
    await auth.reauthenticate(secret, payload.password)
    return Response(status_code=204)


async def change_password(payload: models.AccountPasswordChange, auth: Auth, secret: Secret, request: Request):
    replacement = await auth.change_password(
        secret, payload.current_password, payload.new_password, bool(payload.revoke_tokens)
    )
    response = Response(status_code=204)
    set_session_cookie(request, response, replacement)
    return response


async def reset(payload: models.AccountPasswordReset, auth: Auth):
    await auth.reset(payload.code, payload.new_password)
    return Response(status_code=204)


async def issue_reset(account_id: str, payload: models.PasswordResetIssueRequest, auth: Auth):
    actor = current_authentication()
    if actor is None:
        raise invalid_credentials()
    return await auth.issue_reset(account_id, actor.subject)


async def sessions(auth: Auth, secret: Secret):
    return await auth.sessions(secret)


async def revoke_session(session_id: str, auth: Auth, secret: Secret, request: Request):
    await auth.revoke_session(secret, session_id)
    response = Response(status_code=204)
    identity = current_authentication()
    if identity and identity.credential_id == "session:" + session_id:
        clear_session_cookie(request, response)
    return response


async def revoke_others(auth: Auth, secret: Secret):
    await auth.revoke_others(secret)
    return Response(status_code=204)


async def tokens(auth: Auth, secret: Secret):
    return await auth.tokens(secret)


async def create_token(payload: models.CreatePersonalToken, auth: Auth, secret: Secret):
    return await auth.create_token(secret, **payload.model_dump(mode="json", exclude_none=True))


async def revoke_token(token_id: str, auth: Auth, secret: Secret):
    await auth.revoke_token(secret, token_id)
    return Response(status_code=204)


async def revoke_all(auth: Auth, secret: Secret):
    await auth.revoke_all(secret)
    return Response(status_code=204)


ROUTES = (
    (operations.LOGIN_ACCOUNT, login),
    (operations.GET_AUTH_SESSION, session),
    (operations.LOGOUT_ACCOUNT, logout),
    (operations.REAUTHENTICATE_ACCOUNT, reauthenticate),
    (operations.CHANGE_ACCOUNT_PASSWORD, change_password),
    (operations.RESET_ACCOUNT_PASSWORD, reset),
    (operations.ISSUE_PASSWORD_RESET, issue_reset),
    (operations.LIST_MY_SESSIONS, sessions),
    (operations.REVOKE_MY_SESSION, revoke_session),
    (operations.REVOKE_OTHER_SESSIONS, revoke_others),
    (operations.LIST_MY_TOKENS, tokens),
    (operations.CREATE_MY_TOKEN, create_token),
    (operations.REVOKE_MY_TOKEN, revoke_token),
    (operations.REVOKE_ALL_TOKENS, revoke_all),
)
