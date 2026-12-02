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

from powercontext.builtin.authz import AccessAction, ResourceRef
from powercontext.builtin.authz.service import access_control_for_mode
from powercontext.server.context import current_principal
from powercontext.server.dashboard.api import DashboardAPI, segment
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.dashboard.presenters import artifact_destination
from powercontext.server.dashboard.session import same_origin

SETTINGS = ("organization-members", "organization-invitations", "organization-teams", "organization-projects")
PAGES = {*SETTINGS, "my-organization", "my-team", "my-projects"}


async def load_identity(api: DashboardAPI, context) -> None:
    from powercontext.server.app import _access_audit_context

    principal = current_principal()
    access = access_control_for_mode(api.app.state.access_control, mode=api.app.state.access_mode)
    if access is not None:
        try:
            decision = await access.check(
                principal,
                AccessAction.SERVER_OBSERVE,
                ResourceRef.server(access.deployment_id),
                context=_access_audit_context("dashboard_navigation"),
            )
        except Exception as error:
            raise ReadError.from_exception(error) from error
        context["deployment_navigation"] = decision.allowed
    if principal is not None and principal.type == "user" and getattr(api.app.state, "organization", None) is not None:
        memberships = await api.read_list("/v1/my/orgs")
        context["membership"] = memberships[0] if memberships else None
    if context["page"] in {"runtime", "observability"} and not context["deployment_navigation"]:
        raise ReadError(403, "access_denied")


async def _allowed_scopes(api: DashboardAPI, scopes, action: AccessAction) -> set[str]:
    from powercontext.server.app import _access_audit_context

    access = access_control_for_mode(api.app.state.access_control, mode=api.app.state.access_mode)
    if access is None or not scopes:
        return set(scopes)
    try:
        async with access.defer_decision_audit():
            pairs = []
            for start in range(0, len(scopes), 100):
                ids = scopes[start : start + 100]
                checks = tuple((action, ResourceRef.scope(value)) for value in ids)
                decisions = await access.check_batch(
                    current_principal(), checks, context=_access_audit_context("dashboard_organization")
                )
                pairs.extend(zip(ids, decisions, strict=True))
    except Exception as error:
        raise ReadError.from_exception(error) from error
    return {value for value, decision in pairs if decision.allowed}


async def load_page(api: DashboardAPI, context) -> None:
    page = context["page"]
    member = context["membership"]
    if member is None or (page != "my-organization" and member["state"] != "active"):
        raise ReadError(403, "access_denied")
    if page in SETTINGS and member["member_kind"] != "admin":
        raise ReadError(403, "access_denied")
    context["organization_settings"] = page in SETTINGS
    slug = segment(member["org_slug"])
    base = f"/v1/orgs/{slug}"
    if page == "my-organization":
        if member["state"] == "active" and member["team_id"]:
            teams = await api.read_list(base + "/teams")
            context["own_team"] = next((team for team in teams if team["team_id"] == member["team_id"]), None)
        return
    if page in {"organization-members", "organization-invitations"}:
        rows = await api.read_list(base + "/members")
        context["members"] = [row for row in rows if (row["state"] == "active") == (page == "organization-members")]
        if page == "organization-members":
            context["teams"] = await api.read_list(base + "/teams")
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
    context["teams"] = rows
    context["readable_scopes"] = await _allowed_scopes(api, [row["scope_id"] for row in rows], AccessAction.SCOPE_READ)
    selected = context["request"].query_params.get("team")
    if not personal and selected is None:
        return
    team = rows[0] if personal and rows else next((row for row in rows if row["team_id"] == selected), None)
    if team is None:
        if selected:
            raise ReadError(404, "not_found")
        return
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


async def _load_projects(api, context, base):
    managing = context["page"] == "organization-projects"
    if managing and context["request"].query_params.get("view") == "create":
        context["members"] = [
            row
            for row in await api.read_list(base + "/members")
            if row["state"] == "active" and row["account_id"] != context["membership"]["account_id"]
        ]
        return
    rows = await api.read_list(base + "/projects")
    scopes = [row["scope_id"] for row in rows]
    # Organization admins receive metadata for every project, even in the personal workspace.
    readable = (
        await _allowed_scopes(api, scopes, AccessAction.SCOPE_READ)
        if context["membership"]["member_kind"] == "admin"
        else set(scopes)
    )
    if not managing:
        rows = [row for row in rows if row["scope_id"] in readable]
    context.update(projects=rows, readable_scopes=readable)
    selected = context["request"].query_params.get("project")
    if not selected:
        return
    project = next((row for row in rows if row["project_id"] == selected), None)
    if project is None:
        raise ReadError(404, "not_found" if managing else "project_unavailable")
    context["project"] = project
    scope = project["scope_id"]
    if scope in readable:
        contributes = await _allowed_scopes(api, [scope], AccessAction.SCOPE_CONTRIBUTE)
        context["project_access"] = "scope.contributor" if contributes else "scope.viewer"
        if not managing and api.builtin is not None:
            changes = await api.project(scope, "recent_changes", limit=3)
            context["project_changes"] = [
                {**item, "url": artifact_destination(context, item, scope=scope)}
                for item in changes
                if not item["unreadable"]
            ]
    if managing and await _allowed_scopes(api, [scope], AccessAction.SCOPE_ADMIN):
        context["members"] = [row for row in await api.read_list(base + "/members") if row["state"] == "active"]
        management = {"type": "scope", "scope_id": scope}
        cursor = context["request"].query_params.get("binding_cursor")
        result = await api.read(
            "/v1/access/bindings/list",
            {
                "management_resource": management,
                "state": "active",
                "cursor": cursor,
            },
        )
        context.update(
            project_bindings=[
                binding
                for binding in result["items"]
                if binding["resource"]["type"] == "scope" and binding["resource"]["scope_id"] == scope
            ],
            bindings_cursor=result["next_cursor"],
            member_names={row["account_id"]: row["account_name"] for row in context["members"]},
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
        return "/dashboard/home" if action == "accept" else "/dashboard/entry"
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
    from powercontext.server.app import _access_audit_context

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
                    context=_access_audit_context("dashboard_cancel_invitation"),
                    pending_only=True,
                )
                return context["link"]("organization-invitations")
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
    from powercontext.server.app import _access_audit_context

    member = context["membership"]
    own_role = form.get("own_role", "")
    access = {}
    if own_role:
        access[member["account_id"]] = own_role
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
            context=_access_audit_context("dashboard_create_project"),
            project_access=access,
        )
    except Exception as error:
        raise ReadError.from_exception(error) from error
    return context["link"](
        "my-projects" if own_role else "organization-projects",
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
        if role not in {"scope.viewer", "scope.contributor"}:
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
        if selected is None or selected["role"] not in {"scope.viewer", "scope.contributor"}:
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
