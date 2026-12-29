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


"""Permission-aware, bounded Scope pickers for account sharing."""

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import and_, or_, select

from powercontext.builtin.authz.models import AccessAction, AccessRole
from powercontext.builtin.authz.repository import select_direct_scope_grants
from powercontext.builtin.persistence.scope_ownership import SCOPE_OWNERS
from powercontext.builtin.persistence.tables import SCOPES_TABLE
from powercontext.server.context import access_audit_context, current_authentication

_PAGE = 25


async def sharing_options(
    request: Request,
    slug: str,
    mode: Literal["source", "recipient", "target"],
    query: Annotated[str, Query(max_length=256)] = "",
    cursor: Annotated[str, Query(max_length=256)] = "",
    selected: Annotated[list[str] | None, Query(max_length=25)] = None,
) -> Response:
    auth = current_authentication()
    organization = request.app.state.organization
    if organization is None or auth is None or auth.credential is None or auth.credential.kind != "session":
        return Response(status_code=403)
    actor = auth.subject
    context = access_audit_context("dashboard_sharing_options")
    async with organization.database.transaction(consistent_snapshot=True) as conn:
        _, member = await organization._require_membership(conn, slug, actor)
        s, o = SCOPES_TABLE.c, SCOPE_OWNERS.c
        statement = select(s.scope_id, s.title, o.owner_kind, o.owner_id).select_from(
            SCOPES_TABLE.outerjoin(SCOPE_OWNERS, s.scope_id == o.scope_id)
        )
        if mode == "source":
            statement = statement.where(or_(o.owner_kind.is_(None), s.scope_id == member["personal_scope_id"]))
        else:
            statement = statement.where(
                o.org_id == member["org_id"],
                or_(o.owner_kind == "project", and_(o.owner_kind == "team", o.owner_id == member["team_id"])),
            )
        if mode != "recipient":
            admins = select_direct_scope_grants(actor, (AccessRole.SCOPE_ADMIN,), at=datetime.now(UTC))
            statement = statement.where(s.scope_id.in_(admins))
        if mode != "target":
            reads = organization.access.direct_scope_read_selection(conn, actor, context=context)
            if reads is not None:
                statement = statement.where(s.scope_id.in_(reads))
        if selected:
            statement = statement.where((s.scope_id if mode == "source" else o.owner_id).in_(selected))
        if query:
            statement = statement.where(s.title.contains(query, autoescape=True))
        if cursor:
            statement = statement.where(s.scope_id > cursor)
        rows = (await conn.execute(statement.order_by(s.scope_id).limit(_PAGE + 1))).mappings().all()
        items = await _authorized_options(organization.access.for_read(conn), actor, context, rows, mode)
        return JSONResponse(
            {
                "items": items,
                "next_cursor": rows[_PAGE - 1]["scope_id"] if len(rows) > _PAGE else None,
            },
            headers={"Cache-Control": "no-store"},
        )


async def _authorized_options(access, actor, context, rows, mode):
    visible = tuple(row["scope_id"] for row in rows[:_PAGE])
    actions = {
        "recipient": (AccessAction.SCOPE_READ,),
        "target": (AccessAction.SCOPE_ADMIN,),
        "source": (AccessAction.SCOPE_ADMIN, AccessAction.SCOPE_READ),
    }
    for action in actions[mode]:
        if visible:
            decisions = await access.check_scope_batch(actor, action, visible, context=context)
            visible = tuple(scope for scope, decision in decisions if decision.allowed)
    items = [dict(row) for row in rows[:_PAGE] if row["scope_id"] in visible]
    if mode == "target" and visible:
        checks = await access.check_scope_batch(actor, AccessAction.SCOPE_READ, visible, context=context)
        readable = {scope for scope, decision in checks if decision.allowed}
        for item in items:
            item["readable"] = item["scope_id"] in readable
    return items
