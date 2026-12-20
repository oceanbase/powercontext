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

"""Discover readable dashboard Scopes without exposing inaccessible ancestors."""

from contextlib import nullcontext
from urllib.parse import urlencode

from powercontext.builtin.authz import AccessAction, ResourceRef
from powercontext.builtin.authz.service import access_control_for_mode
from powercontext.builtin.scope.models import PLUGIN_SCOPE_REFERENCE_KIND, ScopeDiscovery
from powercontext.server.context import current_principal
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.errors import ReadError


async def _public_listing(api, query, cursor, parent, summaries):
    params = {"limit": "25"}
    if query:
        params.update(query=query, query_field="title")
    if cursor:
        params["cursor"] = cursor
    if parent:
        params["parent_scope_id"] = parent
    result = await api.read("/v1/scopes?" + urlencode(params))
    items = [
        {
            "scope_id": item["scope_id"],
            "title": item["title"],
            "display_title": item["title"],
            "parent_scope_id": item.get("parent_scope_id"),
            **({"summary": item["summary"]} if summaries else {}),
        }
        for item in result["items"]
    ]
    return {
        "items": items,
        "next_cursor": result["next_cursor"],
        "current": None,
        "parent": None,
        "branch": None,
        "branch_path": (),
    }


def _branch_path(navigation, branch):
    path = []
    seen = set()
    while branch is not None and branch["scope_id"] not in seen:
        path.append(branch)
        seen.add(branch["scope_id"])
        branch = navigation.get(branch["parent_scope_id"])
    return tuple(reversed(path))


async def _readable_scope_ids(snapshot, actor, ids, audit):
    checks = tuple((AccessAction.SCOPE_READ, ResourceRef.scope(scope_id)) for scope_id in ids)
    decisions = await snapshot.check_batch(actor, checks, context=audit)
    allowed = {scope_id for scope_id, decision in zip(ids, decisions, strict=True) if decision.allowed}
    if actor is None or not snapshot.uses_static_preset(actor):
        return allowed
    # Preview first-read initialization without writing in the discovery snapshot.
    for scope_id, decision in zip(ids, decisions, strict=True):
        if decision.reason_code in {"no-matching-binding", "no-matching-policy"} and (
            await snapshot.static_scope_bootstrap_would_grant(
                actor, AccessAction.SCOPE_READ, ResourceRef.scope(scope_id)
            )
        ):
            allowed.add(scope_id)
    return allowed


async def browse_scopes(
    api: DashboardAPI,
    *,
    query: str = "",
    cursor: str | None = None,
    current: str | None = None,
    parent: str | None = None,
    roots: bool = False,
    summaries: bool = False,
):
    query = query.strip()
    if parent:
        await api.authorize_scope(parent, "dashboard_scope_browser")
    if api.builtin is None:
        return await _public_listing(api, query, cursor, parent, summaries)

    from powercontext.server.app import _access_audit_context

    actor = current_principal()
    access = access_control_for_mode(api.app.state.access_control, mode=api.app.state.access_mode)
    audit = _access_audit_context("dashboard_scope_browser")

    async def readable(connection, ids):
        if access is None or not ids:
            return set(ids)
        return await _readable_scope_ids(access.for_read(connection), actor, ids, audit)

    async def visible(connection, scopes):
        allowed = await readable(connection, tuple(scope.scope_id for scope in scopes))
        visible_scopes = tuple(scope for scope in scopes if scope.scope_id in allowed)
        if not roots:
            return visible_scopes
        parents = tuple({scope.parent_scope_id for scope in visible_scopes if scope.parent_scope_id is not None})
        readable_parents = await readable(connection, parents)
        return tuple(scope for scope in visible_scopes if scope.parent_scope_id not in readable_parents)

    caller = "anonymous" if actor is None else f"{actor.type}:{actor.id}"
    try:
        async with access.defer_decision_audit() if access is not None else nullcontext():
            page = await api.builtin.scopes.discover(
                ScopeDiscovery(
                    query=query or None,
                    query_field="title" if query else None,
                    parent_scope_id=parent,
                    exclude_external_reference_kind=PLUGIN_SCOPE_REFERENCE_KIND,
                    cursor=cursor,
                    limit=25,
                ),
                caller=f"dashboard:{'roots' if roots else 'all'}:{caller}",
                visible=visible,
            )
            scope_ids = [item.scope_id for item in page.items]
            scope_ids.extend(value for value in (current, parent) if value)
            navigation = await api.builtin.scopes.navigation(tuple(scope_ids), readable=readable)
    except Exception as error:
        raise ReadError.from_exception(error) from error
    selected = navigation.get(current)
    branch = navigation.get(parent)
    return {
        "items": [
            {**navigation[item.scope_id], **({"summary": item.summary} if summaries else {})}
            for item in page.items
            if item.scope_id in navigation
        ],
        "next_cursor": page.next_cursor,
        "current": selected,
        "parent": None if selected is None else navigation.get(selected["parent_scope_id"]),
        "branch": branch,
        "branch_path": _branch_path(navigation, branch),
    }
