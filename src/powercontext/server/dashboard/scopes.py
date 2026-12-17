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
from functools import partial
from hashlib import sha256
from urllib.parse import urlencode

from powercontext.builtin.authz import AccessAction, ResourceRef
from powercontext.builtin.authz.service import access_control_for_mode
from powercontext.builtin.persistence.scope_ownership import read_scope_owners
from powercontext.builtin.scope.models import PLUGIN_SCOPE_REFERENCE_KIND, ProjectDiscovery, ScopeDiscovery, ScopeGroup
from powercontext.builtin.scope.repository import expandable_scopes, root_candidates
from powercontext.server.context import current_principal
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.errors import ReadError


async def _public_listing(api, query, cursor, parent, limit):
    params = {"limit": str(limit)}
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
            "parent_scope_id": parent,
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


def _read_candidates(access, actor, audit, group, connection):
    # The static preset can bootstrap independent Scopes only. Point checks still enforce membership.
    if access is None or actor is None or (access.uses_static_preset(actor) and group not in {"project", "primary"}):
        return None
    return access.direct_scope_read_selection(connection, actor, context=audit)


async def _allowed_scope_ids(snapshot, actor, ids, audit, action):
    checks = tuple((action, ResourceRef.scope(scope_id)) for scope_id in ids)
    decisions = await snapshot.check_batch(actor, checks, context=audit)
    allowed = {scope_id for scope_id, decision in zip(ids, decisions, strict=True) if decision.allowed}
    if actor is None or not snapshot.uses_static_preset(actor):
        return allowed
    # Preview first-read initialization without writing in the discovery snapshot.
    for scope_id, decision in zip(ids, decisions, strict=True):
        if decision.reason_code in {"no-matching-binding", "no-matching-policy"} and (
            await snapshot.static_scope_bootstrap_would_grant(actor, action, ResourceRef.scope(scope_id))
        ):
            allowed.add(scope_id)
    return allowed


def scope_storage_key(request) -> str:
    actor = current_principal()
    deployment = getattr(request.app.state.access_control, "deployment_id", "")
    principal = f"{actor.type}:{actor.id}" if actor else "anonymous"
    return sha256(f"{deployment}\0{principal}".encode()).hexdigest()


async def _describe_scopes(connection, navigation, ids, access, actor, audit):
    if not navigation:
        return
    owners = await read_scope_owners(connection, tuple(navigation))
    for scope_id, item in navigation.items():
        item["kind"] = owners[scope_id]["owner_kind"] if scope_id in owners else "independent"
    shown = tuple(dict.fromkeys(key for key in ids if key in navigation))
    contributors = (
        await _allowed_scope_ids(access.for_read(connection), actor, shown, audit, AccessAction.SCOPE_CONTRIBUTE)
        if access is not None
        else set(shown)
    )
    for scope_id in shown:
        item = navigation[scope_id]
        item["read_only"] = scope_id not in contributors
        item["path"] = [part["title"] for part in _branch_path(navigation, item)]


async def _discover(
    api, actor, readable, navigation_for, candidate_ids, *, query, roots, parent, group, cursor, limit, recent
):
    words = query.replace("/", " ").split()
    search = words[-1] if words else query

    async def candidates(connection):
        ids = candidate_ids(connection)
        if not roots:
            return ids
        return await root_candidates(
            connection, ids, readable, exclude_external_reference_kind=PLUGIN_SCOPE_REFERENCE_KIND
        )

    async def visible(connection, scopes):
        allowed = await readable(connection, tuple(scope.scope_id for scope in scopes))
        visible_scopes = tuple(scope for scope in scopes if scope.scope_id in allowed)
        if len(words) > 1 and visible_scopes:
            names = await navigation_for(tuple(s.scope_id for s in visible_scopes), connection)
            visible_scopes = tuple(
                s
                for s in visible_scopes
                if s.scope_id in names
                and all(word.casefold() in names[s.scope_id]["display_title"].casefold() for word in words[:-1])
            )
        if not roots:
            return visible_scopes
        parents = tuple({scope.parent_scope_id for scope in visible_scopes if scope.parent_scope_id is not None})
        readable_parents = await readable(connection, parents)
        # Only independent scopes can be expanded. A managed parent cannot be a tree entry point.
        managed = await read_scope_owners(connection, tuple(readable_parents)) if readable_parents else {}
        return tuple(
            scope
            for scope in visible_scopes
            if scope.parent_scope_id not in readable_parents or scope.parent_scope_id in managed
        )

    caller = "anonymous" if actor is None else f"{actor.type}:{actor.id}"
    discovery = ScopeDiscovery(
        query=search or None,
        query_field="title" if search else None,
        parent_scope_id=parent,
        owner_group=group,
        exclude_external_reference_kind=PLUGIN_SCOPE_REFERENCE_KIND,
        cursor=cursor,
        limit=limit,
    )
    if group == "project":
        discovery = ProjectDiscovery(**discovery.model_dump(), recent=recent)
    return await api.builtin.scopes.discover(
        discovery,
        caller=f"dashboard:{'roots' if roots else 'all'}:{caller}:{query}",
        candidate_ids=candidates,
        visible=visible,
    )


async def _tree_items(connection, navigation, item_ids, readable, parent, locate, candidates):
    if parent and navigation.get(parent, {}).get("kind") != "independent":
        raise ReadError(404, "not_found")
    if locate:
        item_ids = [
            item["scope_id"]
            for item in _branch_path(navigation, navigation.get(locate))
            if item["kind"] == "independent"
        ]
    item_ids = [key for key in item_ids if key in navigation]
    expandable = await expandable_scopes(
        connection,
        item_ids,
        readable,
        exclude_external_reference_kind=PLUGIN_SCOPE_REFERENCE_KIND,
        candidates=candidates,
    )
    for key in item_ids:
        navigation[key]["has_children"] = key in expandable
    return item_ids


async def browse_scopes(
    api: DashboardAPI,
    *,
    query: str = "",
    cursor: str | None = None,
    current: str | None = None,
    parent: str | None = None,
    roots: bool = False,
    group: ScopeGroup | None = None,
    shortcuts: tuple[str, ...] | None = None,
    locate: str | None = None,
    recent: tuple[str, ...] = (),
    limit: int = 25,
):
    query = query.strip()
    if parent:
        await api.authorize_scope(parent, "dashboard_scope_browser")
    if api.builtin is None:
        if shortcuts is not None or locate or group in {"primary", "project"}:
            return {"items": [], "next_cursor": None}
        return await _public_listing(api, query, cursor, parent, limit)

    from powercontext.server.app import _access_audit_context

    actor = current_principal()
    access = access_control_for_mode(api.app.state.access_control, mode=api.app.state.access_mode)
    audit = _access_audit_context("dashboard_scope_browser")

    candidate_ids = partial(_read_candidates, access, actor, audit, group)

    async def readable(connection, ids):
        if access is None or not ids:
            return set(ids)
        return await _allowed_scope_ids(access.for_read(connection), actor, ids, audit, AccessAction.SCOPE_READ)

    # Resolve only contiguous readable paths. Never use a cached title or a
    # browser-provided parent to label a shortcut or to match an ancestor.
    async def navigation_for(ids, connection=None):
        return await api.builtin.scopes.navigation(
            ids, readable=readable, connection=connection, exclude_external_reference_kind=PLUGIN_SCOPE_REFERENCE_KIND
        )

    try:
        async with access.defer_decision_audit() if access is not None else nullcontext():
            if shortcuts is None and not locate:
                page = await _discover(
                    api,
                    actor,
                    readable,
                    navigation_for,
                    candidate_ids,
                    query=query,
                    roots=roots,
                    parent=parent,
                    group=group,
                    cursor=cursor,
                    limit=limit,
                    recent=recent,
                )
                item_ids = [item.scope_id for item in page.items]
                next_cursor = page.next_cursor
            else:
                item_ids = [locate] if locate else list(dict.fromkeys(shortcuts or ()))
                next_cursor = None
            ids = [*item_ids, *(value for value in (current, parent) if value)]
            async with api.builtin.primary_database.transaction(consistent_snapshot=True) as connection:
                navigation = await navigation_for(tuple(ids), connection)
                await _describe_scopes(
                    connection, navigation, tuple(navigation) if locate else ids, access, actor, audit
                )
                if group == "independent" or locate:
                    item_ids = await _tree_items(
                        connection, navigation, item_ids, readable, parent, locate, candidate_ids(connection)
                    )
    except Exception as error:
        raise ReadError.from_exception(error) from error
    selected = navigation.get(current)
    branch = navigation.get(parent)
    return {
        "items": [navigation[key] for key in item_ids if key in navigation],
        "next_cursor": next_cursor,
        "current": selected,
        "parent": None if selected is None else navigation.get(selected["parent_scope_id"]),
        "branch": branch,
        "branch_path": _branch_path(navigation, branch),
    }
