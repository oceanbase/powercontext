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

"""Edit one startup eligibility label through the authenticated Artifact tag API."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from powercontext.builtin.authz import AccessAction, ResourceRef
from powercontext.builtin.authz.service import access_control_for_mode
from powercontext.builtin.runtime.application import _secret_memory_kind
from powercontext.builtin.tags import MAX_TARGET_TAGS_CEILING, normalize_tags
from powercontext.http import ArtifactTagSet
from powercontext.server.context import current_principal
from powercontext.server.dashboard.api import DashboardAPI, ReadError, segment
from powercontext.server.dashboard.navigation import positive_revision
from powercontext.server.dashboard.session import same_origin

_TAG = "bootstrap-context"


def _path(scope: str, artifact: str) -> str:
    return f"/v1/scopes/{segment(scope)}/artifacts/atomic-memory/{segment(artifact)}/tags"


async def _tags(api: DashboardAPI, scope: str, artifact: str) -> tuple[dict[str, str], str]:
    response = await api.send("GET", _path(scope, artifact))
    if response.status_code != 200:
        raise ReadError(response.status_code, "tag_read_failed")
    etag = response.headers.get("etag")
    try:
        value = ArtifactTagSet.model_validate_json(response.content)
        target = value.target.model_dump(mode="json")
        labels = normalize_tags(tuple(tag.root for tag in value.tags), maximum=MAX_TARGET_TAGS_CEILING)
    except (ValidationError, ValueError) as exc:
        raise ReadError(503, "invalid_tags") from exc
    expected = {"type": "artifact", "family": "atomic-memory", "artifact_id": artifact}
    if value.scope_id != scope or target != expected or not etag:
        raise ReadError(503, "invalid_tags")
    return labels, etag


async def _writable(request: Request, scope: str, artifact: str) -> bool:
    # Presentation only. The public PUT repeats authorization, including atomic write policy.
    from powercontext.server.app import _access_audit_context

    access = access_control_for_mode(request.app.state.access_control, mode=request.app.state.access_mode)
    if access is None:
        return True
    decision = await access.check(
        current_principal(),
        AccessAction.ARTIFACT_WRITE,
        ResourceRef.artifact(scope, family="atomic-memory", artifact_id=artifact),
        context=_access_audit_context("dashboard_memory_startup"),
    )
    return decision.allowed


async def load_selection(api: DashboardAPI, ctx: dict[str, Any]) -> None:
    note = ctx.get("selected_note")
    if not note or not note["is_current"] or note["state"] != "active":
        return
    scope, artifact = ctx["scope"], note["artifact_id"]
    try:
        labels, etag = await _tags(api, scope, artifact)
        writable = await _writable(api.request, scope, artifact)
    except ReadError as error:
        if error.status == 401:
            raise
        ctx["startup_error"] = "denied" if error.status == 403 else "unavailable"
        return
    ctx["startup_selection"] = {
        "selected": _TAG in labels,
        "etag": etag,
        "writable": writable,
        "excluded": _secret_memory_kind(note["kind"]),
    }


async def _change(api: DashboardAPI, scope: str, artifact: str, revision: int, *, etag: str, add: bool) -> str:
    labels, current_etag = await _tags(api, scope, artifact)
    # Check the immutable revision and live state immediately before the conditional tag write.
    note = await api.atomic_memory_get(scope, artifact, revision)
    if not note["is_current"] or note["state"] != "active" or (add and _secret_memory_kind(note["kind"])):
        return "changed"
    if current_etag != etag or (_TAG in labels) == add:
        return "conflict"
    if add:
        labels[_TAG] = _TAG
    else:
        del labels[_TAG]
    response = await api.send(
        "PUT", _path(scope, artifact), {"tags": list(labels.values())}, headers={"If-Match": current_etag}
    )
    if response.status_code in {409, 412}:
        return "conflict"
    if response.status_code in {401, 403}:
        return "denied"
    if response.status_code != 200:
        return "failed"
    # Verify a fresh read, including display spelling of every unrelated tag.
    stored, _ = await _tags(api, scope, artifact)
    return "" if stored == labels else "conflict"


async def update_selection(request: Request) -> Response:
    if not same_origin(request):
        return HTMLResponse(status_code=403)
    form = await request.form()
    scope, artifact = str(form.get("scope") or ""), str(form.get("artifact") or "")
    action, etag = form.get("action"), str(form.get("etag") or "")
    if (
        any(value in {"", ".", ".."} for value in (scope, artifact))
        or len(scope) > 256
        or len(artifact) > 128
        or action not in ("add", "remove")
        or not etag
    ):
        return HTMLResponse(status_code=422)
    try:
        revision = positive_revision(str(form.get("revision") or ""))
    except ReadError:
        return HTMLResponse(status_code=422)
    api = DashboardAPI(request)
    try:
        notice = await _change(api, scope, artifact, revision, etag=etag, add=action == "add")
    except ReadError as error:
        notice = "denied" if error.status in {401, 403} else "failed"
    finally:
        await api.client.aclose()
    query = {"scope": scope, "artifact": artifact, "revision": str(revision)}
    if request.query_params.get("lang") in {"en", "zh"}:
        query["lang"] = request.query_params["lang"]
    if notice:
        query["startup_notice"] = notice
    anchor = "#note-startup-compact" if request.query_params.get("view") == "compact" else "#note-startup"
    return RedirectResponse("/dashboard/notes?" + urlencode(query) + anchor, status_code=303)
