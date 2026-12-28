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


"""HTTP adapter for organization management and account onboarding."""

from __future__ import annotations

from functools import wraps
from typing import Annotated

from fastapi import Depends, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from powercontext.builtin.authz.errors import AccessUnavailableError
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.http._generated import models, operations
from powercontext.server.account_routes import ROUTES as ACCOUNT_ROUTES
from powercontext.server.account_routes import Auth
from powercontext.server.context import access_audit_context, require_principal
from powercontext.server.dashboard.interactive import browser_transport, set_session_cookie
from powercontext.server.organization.application import OrganizationApplication, OrganizationError


def _application(request: Request) -> OrganizationApplication:
    organization = request.app.state.organization
    if organization is None:
        raise AccessUnavailableError("organization_management_unavailable")
    return organization


def _organization(request: Request) -> OrganizationApplication:
    require_principal()
    return _application(request)


Organization = Annotated[OrganizationApplication, Depends(_organization)]


def _no_content() -> Response:
    return Response(status_code=204)


def _require_https(request: Request) -> None:
    if not browser_transport(request):
        raise OrganizationError(400, "https_required", "HTTPS is required for remote organization credential requests.")


async def bootstrap_organization(
    payload: models.OrganizationBootstrapRequest, organization: Organization, request: Request, response: Response
):
    _require_https(request)
    response.headers["Cache-Control"] = "no-store"
    return await organization.bootstrap(
        require_principal(),
        email=payload.email,
        name=payload.name,
        slug=payload.slug,
        context=access_audit_context(operations.BOOTSTRAP_ORGANIZATION.operation_id),
    )


async def register_account(
    payload: models.OrganizationRegistrationRequest,
    auth: Auth,
    request: Request,
    response: Response,
):
    info, secret = await auth.register(
        payload.invitation_code,
        payload.password,
        payload.name,
        access_audit_context(operations.REGISTER_ORGANIZATION_ACCOUNT.operation_id),
    )
    set_session_cookie(request, response, secret)
    return info


async def get_organization(slug: str, organization: Organization):
    return await organization.info(slug, require_principal())


async def edit_organization(slug: str, payload: models.EditOrganizationRequest, organization: Organization):
    await organization.edit(slug, require_principal(), name=payload.name, new_slug=payload.slug)
    return _no_content()


async def list_members(slug: str, organization: Organization, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await organization.roster(slug, require_principal())


async def list_member_kinds(slug: str, organization: Organization):
    return await organization.kinds(slug, require_principal())


async def invite_member(
    slug: str,
    payload: models.InviteOrganizationMemberRequest,
    organization: Organization,
    request: Request,
    response: Response,
):
    _require_https(request)
    code = await organization.invite(slug, require_principal(), payload.email, payload.org_member_kind.value)
    response.headers["Cache-Control"] = "no-store"
    return {"invitation_code": code}


async def edit_member(
    slug: str,
    member_id: str,
    payload: models.EditOrganizationMemberRequest,
    organization: Organization,
):
    await organization.edit_member(slug, require_principal(), member_id, payload.member_kind.value)
    return _no_content()


async def remove_member(slug: str, member_id: str, organization: Organization):
    await organization.remove_member(
        slug,
        require_principal(),
        member_id,
        context=access_audit_context(operations.REMOVE_ORGANIZATION_MEMBER.operation_id),
    )
    return _no_content()


async def list_my_organizations(organization: Organization):
    return await organization.mine(require_principal())


async def list_my_requests(organization: Organization):
    return await organization.mine(require_principal(), pending=True)


async def get_my_session(organization: Organization):
    return await organization.session(require_principal())


async def accept_request(slug: str, organization: Organization):
    await organization.respond(
        slug,
        require_principal(),
        accept=True,
        context=access_audit_context(operations.ACCEPT_ORGANIZATION_REQUEST.operation_id),
    )
    return _no_content()


async def reject_request(slug: str, organization: Organization):
    await organization.respond(
        slug,
        require_principal(),
        accept=False,
        context=access_audit_context(operations.REJECT_ORGANIZATION_REQUEST.operation_id),
    )
    return _no_content()


async def create_team(slug: str, payload: models.CreateOrganizationEntityRequest, organization: Organization):
    return await organization.create_entity(
        slug,
        require_principal(),
        "team",
        payload.name,
        context=access_audit_context(operations.CREATE_ORGANIZATION_TEAM.operation_id),
    )


async def list_teams(slug: str, organization: Organization):
    return await organization.entities(
        slug, require_principal(), "team", context=access_audit_context(operations.LIST_ORGANIZATION_TEAMS.operation_id)
    )


async def assign_team(
    slug: str, member_id: str, payload: models.AssignOrganizationTeamRequest, organization: Organization
):
    await organization.assign_team(
        slug,
        require_principal(),
        member_id,
        payload.team_id,
        context=access_audit_context(operations.ASSIGN_ORGANIZATION_TEAM.operation_id),
    )
    return _no_content()


async def create_project(slug: str, payload: models.CreateOrganizationEntityRequest, organization: Organization):
    return await organization.create_entity(
        slug,
        require_principal(),
        "project",
        payload.name,
        context=access_audit_context(operations.CREATE_ORGANIZATION_PROJECT.operation_id),
    )


async def list_projects(slug: str, organization: Organization):
    return await organization.entities(
        slug,
        require_principal(),
        "project",
        context=access_audit_context(operations.LIST_ORGANIZATION_PROJECTS.operation_id),
    )


def _storage_boundary(handler):
    # SQL exceptions may contain bound credential material. Translate before
    # the operation observer can attach the exception to a log or span.
    @wraps(handler)
    async def protected(*args, **kwargs):
        try:
            return await handler(*args, **kwargs)
        except (SQLAlchemyError, PersistenceError):
            raise OrganizationError(503, "organization_unavailable", "The account service is unavailable.") from None

    return protected


_ENDPOINTS = (
    *ACCOUNT_ROUTES,
    (operations.BOOTSTRAP_ORGANIZATION, bootstrap_organization),
    (operations.REGISTER_ORGANIZATION_ACCOUNT, register_account),
    (operations.GET_ORGANIZATION, get_organization),
    (operations.EDIT_ORGANIZATION, edit_organization),
    (operations.LIST_ORGANIZATION_MEMBERS, list_members),
    (operations.LIST_ORGANIZATION_MEMBER_KINDS, list_member_kinds),
    (operations.INVITE_ORGANIZATION_MEMBER, invite_member),
    (operations.EDIT_ORGANIZATION_MEMBER, edit_member),
    (operations.REMOVE_ORGANIZATION_MEMBER, remove_member),
    (operations.LIST_MY_ORGANIZATIONS, list_my_organizations),
    (operations.GET_MY_ORGANIZATION_SESSION, get_my_session),
    (operations.LIST_MY_ORGANIZATION_REQUESTS, list_my_requests),
    (operations.ACCEPT_ORGANIZATION_REQUEST, accept_request),
    (operations.REJECT_ORGANIZATION_REQUEST, reject_request),
    (operations.CREATE_ORGANIZATION_TEAM, create_team),
    (operations.LIST_ORGANIZATION_TEAMS, list_teams),
    (operations.ASSIGN_ORGANIZATION_TEAM, assign_team),
    (operations.CREATE_ORGANIZATION_PROJECT, create_project),
    (operations.LIST_ORGANIZATION_PROJECTS, list_projects),
)

ROUTES = tuple((operation, _storage_boundary(handler)) for operation, handler in _ENDPOINTS)
VALIDATION_OPERATIONS = frozenset(operation.operation_id for operation, _ in ROUTES)
