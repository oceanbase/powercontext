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

"""Dashboard views and forms for the existing organization and Access operations."""

from urllib.parse import parse_qs

from fastapi import Request

from powercontext.builtin.authz import AccessAction, AccessRole, ResourceRef
from powercontext.builtin.authz.service import access_control_for_mode
from powercontext.server.context import access_audit_context, current_principal
from powercontext.server.dashboard.api import DashboardAPI, segment
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.dashboard.pagination import cursor_links, list_links, list_page
from powercontext.server.dashboard.presenters import artifact_destination
from powercontext.server.dashboard.session import same_origin

SETTINGS = ("organization-members", "organization-invitations", "organization-teams", "organization-projects")
PAGES = {*SETTINGS, "my-organization", "my-team", "my-projects"}
INITIAL_ROLES = (AccessRole.SCOPE_VIEWER, AccessRole.SCOPE_CONTRIBUTOR)
PROJECT_ROLES = (*INITIAL_ROLES, AccessRole.SCOPE_ADMIN)
DIRECTORY_PAGE_SIZE = 25


async def load_identity(api: DashboardAPI, context) -> None:
    principal = current_principal()
    access = access_control_for_mode(api.app.state.access_control, mode=api.app.state.access_mode)
    if access is not None:
        try:
            decision = await access.check(
                principal,
                AccessAction.SERVER_OBSERVE,
                ResourceRef.server(access.deployment_id),
                context=access_audit_context("dashboard_navigation"),
            )
        except Exception as error:
            raise ReadError.from_exception(error) from error
        context["deployment_navigation"] = decision.allowed
    if principal is not None and principal.type == "user" and getattr(api.app.state, "organization", None) is not None:
        memberships = await api.read_list("/v1/my/orgs")
        context["membership"] = memberships[0] if memberships else None
    if context["page"] in context["deployment_pages"] and not context["deployment_navigation"]:
        raise ReadError(403, "access_denied")


async def _allowed_scopes(api: DashboardAPI, scopes, action: AccessAction) -> set[str]:
    access = access_control_for_mode(api.app.state.access_control, mode=api.app.state.access_mode)
    if access is None or not scopes:
        return set(scopes)
    try:
        async with access.defer_decision_audit():
            allowed = set()
            audit = access_audit_context("dashboard_organization")
            for start in range(0, len(scopes), 100):
                decisions = await access.check_scope_batch(
                    current_principal(), action, scopes[start : start + 100], context=audit
                )
                allowed.update(scope for scope, decision in decisions if decision.allowed)
            return allowed
    except Exception as error:
        raise ReadError.from_exception(error) from error


def _directory_page(context, family, rows):
    window = list_page(rows, context["request"].query_params.get(f"{family}_page"), page_size=DIRECTORY_PAGE_SIZE)
    context["organization_pager"] = list_links(context, family, window)
    context[family] = window["items"]


async def load_page(api: DashboardAPI, context) -> None:
    page = context["page"]
    member = context["membership"]
    if member is None or (page != "my-organization" and member["state"] != "active"):
        raise ReadError(403, "access_denied")
    if page in SETTINGS and member["member_kind"] != "admin":
        raise ReadError(403, "access_denied")
    context["organization_settings"] = page in SETTINGS
    context["organization_tabs"] = SETTINGS
    slug = segment(member["org_slug"])
    base = f"/v1/orgs/{slug}"
    if page == "my-organization":
        if member["state"] == "active" and member["team_id"]:
            teams = await api.read_list(base + "/teams")
            context["own_team"] = next((team for team in teams if team["team_id"] == member["team_id"]), None)
        return
    if page in {"organization-members", "organization-invitations"}:
        rows = await api.read_list(base + "/members")
        active = page == "organization-members"
        _directory_page(context, "members", [row for row in rows if (row["state"] == "active") == active])
        if active:
            context["team_options"] = {row["team_id"]: row["name"] for row in await api.read_list(base + "/teams")}
        return
    if page in {"my-team", "organization-teams"}:
        await _load_teams(api, context, base, member)
        return
    await _load_projects(api, context, base)


async def _load_teams(api, context, base, member):
    rows = await api.read_list(base + "/teams")
    personal = context["page"] == "my-team"
    if personal:
        rows = [row for row in rows if row["team_id"] == member["team_id"]]
    selected = context["request"].query_params.get("team")
    if not personal and not selected:
        _directory_page(context, "teams", rows)
        return
    team = rows[0] if personal and rows else next((row for row in rows if row["team_id"] == selected), None)
    if team is None:
        if selected:
            raise ReadError(404, "not_found")
        return
    context["readable_scopes"] = await _allowed_scopes(api, [team["scope_id"]], AccessAction.SCOPE_READ)
    if personal:
        try:
            names = await api.app.state.organization.team_names(
                member["org_slug"], current_principal(), team["team_id"]
            )
        except Exception as error:
            raise ReadError.from_exception(error) from error
    else:
        roster = await api.read_list(base + "/members")
        names = [
            row["account_name"] for row in roster if row["team_id"] == team["team_id"] and row["state"] == "active"
        ]
    context.update(team=team, team_names=names)


async def _project_rows(api, context, base, managing, selected):
    rows = await api.read_list(base + "/projects")
    if selected:
        rows = [row for row in rows if row["project_id"] == selected]
    elif managing:
        _directory_page(context, "projects", rows)
        rows = context["projects"]
    scopes = [row["scope_id"] for row in rows]
    # Admins can list metadata for every project. Filter personal results before pagination.
    readable = (
        await _allowed_scopes(api, scopes, AccessAction.SCOPE_READ)
        if context["membership"]["member_kind"] == "admin"
        else set(scopes)
    )
    context["readable_scopes"] = readable
    if not managing:
        rows = [row for row in rows if row["scope_id"] in readable]
        if not selected:
            _directory_page(context, "projects", rows)
    return rows


async def _load_projects(api, context, base):
    managing = context["page"] == "organization-projects"
    if managing and context["request"].query_params.get("view") == "create":
        context["project_roles"] = INITIAL_ROLES
        context["members"] = [
            row
            for row in await api.read_list(base + "/members")
            if row["state"] == "active" and row["account_id"] != context["membership"]["account_id"]
        ]
        return
    selected = context["request"].query_params.get("project")
    rows = await _project_rows(api, context, base, managing, selected)
    if not selected:
        return
    if not rows:
        raise ReadError(404, "not_found" if managing else "project_unavailable")
    project = context["project"] = rows[0]
    scope = project["scope_id"]
    if scope in context["readable_scopes"]:
        contributes = await _allowed_scopes(api, [scope], AccessAction.SCOPE_CONTRIBUTE)
        context["project_access"] = "scope.contributor" if contributes else "scope.viewer"
        if not managing and api.builtin is not None:
            changes = await api.project(scope, "recent_changes", limit=3)
            context["project_changes"] = [
                {**item, "url": artifact_destination(context, item, scope=scope)}
                for item in changes
                if not item["unreadable"]
            ]
    # The bindings API also authorizes organization admins without a direct Scope role.
    if managing:
        await _load_project_access(api, context, base, scope)


async def _load_project_access(api, context, base, scope):
    context["members"] = [row for row in await api.read_list(base + "/members") if row["state"] == "active"]
    management = {"type": "scope", "scope_id": scope}
    cursor = context["request"].query_params.get("binding_cursor")
    result = await api.read(
        "/v1/access/bindings/list",
        {
            "management_resource": management,
            "state": "active",
            "cursor": cursor,
            "limit": DIRECTORY_PAGE_SIZE,
        },
    )
    context.update(
        project_roles=PROJECT_ROLES,
        project_bindings=[
            binding
            for binding in result["items"]
            if binding["resource"]["type"] == "scope" and binding["resource"]["scope_id"] == scope
        ],
        binding_pager=cursor_links(context["request"], context, "binding", result["next_cursor"]),
        members_by_id={row["account_id"]: row for row in context["members"]},
    )


async def organization_form(request: Request) -> dict[str, str]:
    if not same_origin(request):
        raise ReadError(403, "cross_origin_request")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 32768:
            raise ReadError(413, "invalid_request")
        body.extend(chunk)
    try:
        fields = parse_qs(body.decode(), keep_blank_values=True, strict_parsing=True, max_num_fields=12)
    except ValueError as error:
        raise ReadError(422, "invalid_request") from error
    if any(len(values) != 1 for values in fields.values()):
        raise ReadError(422, "invalid_request")
    return {key: values[0] for key, values in fields.items()}


async def change_organization(api: DashboardAPI, context, form: dict[str, str]) -> str | None:
    member = context["membership"]
    page = context["page"]
    if not member or not allowed_action(page, member):
        raise ReadError(403, "access_denied")
    slug = segment(member["org_slug"])
    base = f"/v1/orgs/{slug}"
    action = form.get("action")
    if page == "my-organization" and member["state"] == "invited" and action in {"accept", "reject"}:
        await api.request_json("POST", f"/v1/my/org-membership-requests/{slug}/{action}")
        return "/dashboard/home"
    if page == "organization-invitations":
        return await _change_invitation(api, context, form, base)
    if page == "organization-members" and action == "team":
        await api.request_json(
            "PUT", base + "/members/" + segment(form.get("member", "")) + "/team", {"team_id": form.get("team") or None}
        )
    elif page == "organization-members" and action == "remove-member":
        target = form.get("member")
        if not target:
            raise ReadError(422, "invalid_request")
        await api.request_json("DELETE", base + "/members/" + segment(target))
        return context["link"](page, members_page=None)
    elif page == "organization-teams" and action == "create":
        await api.request_json("POST", base + "/teams", {"name": form.get("name")})
    elif page == "organization-projects" and action == "create":
        return await _create_project(api, context, form)
    elif page == "organization-projects" and action in {"grant", "revoke"}:
        await _change_project_access(api, context, form, action)
    else:
        raise ReadError(422, "invalid_request")
    selection = {"team": form.get("selected_team"), "project": form.get("selected_project")}
    return context["link"](page, **{key: val for key, val in selection.items() if val})


async def _change_invitation(api: DashboardAPI, context, form: dict[str, str], base: str) -> str | None:
    action = form.get("action")
    if action == "invite":
        result = await api.request_json(
            "POST", base + "/members/invite", {"email": form.get("email"), "org_member_kind": form.get("role")}
        )
        code, email = result["invitation_code"], form["email"]
    else:
        target = form.get("member")
        if not target or action not in {"share-invitation", "cancel-invitation"}:
            raise ReadError(422, "invalid_request")
        organization = api.app.state.organization
        slug = context["membership"]["org_slug"]
        try:
            if action == "cancel-invitation":
                await organization.remove_member(
                    slug,
                    current_principal(),
                    target,
                    context=access_audit_context("dashboard_cancel_invitation"),
                    pending_only=True,
                )
                return context["link"]("organization-invitations", members_page=None)
            code, email = await organization.invitation_link_code(slug, current_principal(), target)
        except Exception as error:
            raise ReadError.from_exception(error) from error
    await load_page(api, context)
    context.update(invitation_issued=True, invitation_code=code, invitation_email=email)
    return None


def allowed_action(page, member) -> bool:
    return page == "my-organization" or (
        page in SETTINGS and member["state"] == "active" and member["member_kind"] == "admin"
    )


async def _create_project(api, context, form):
    member = context["membership"]
    access = {}
    if account := form.get("account"):
        if account == member["account_id"]:
            raise ReadError(422, "invalid_request")
        access[account] = form.get("role", "")
    try:
        project = await api.app.state.organization.create_entity(
            member["org_slug"],
            current_principal(),
            "project",
            form.get("name", ""),
            context=access_audit_context("dashboard_create_project"),
            project_access=access,
        )
    except Exception as error:
        raise ReadError.from_exception(error) from error
    return context["link"](
        "my-projects",
        project=project["project_id"],
        view=None,
        lang=context["language"],
    )


async def _change_project_access(api, context, form, action):
    project = context["project"]
    bindings = context["project_bindings"]
    if project is None or bindings is None or form.get("selected_project") != project["project_id"]:
        raise ReadError(403, "access_denied")
    request_id = form.get("request_id")
    if action == "grant":
        role = form.get("role")
        if role not in PROJECT_ROLES:
            raise ReadError(422, "invalid_request")
        await api.request_json(
            "POST",
            "/v1/access/bindings/create",
            {
                "resource": {"type": "scope", "scope_id": project["scope_id"]},
                "subject": {"type": "user", "id": form.get("account")},
                "role": role,
                "idempotency_key": request_id,
            },
        )
    else:
        selected = next((item for item in bindings if item["binding_id"] == form.get("binding")), None)
        if selected is None or selected["role"] not in PROJECT_ROLES:
            raise ReadError(403, "access_denied")
        try:
            version = int(form.get("version", ""))
        except ValueError as error:
            raise ReadError(422, "invalid_request") from error
        await api.request_json(
            "POST",
            "/v1/access/bindings/revoke",
            {
                "binding_id": selected["binding_id"],
                "expected_version": version,
                "idempotency_key": request_id,
            },
        )
