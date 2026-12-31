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

"""Select an active Atomic Memory as a startup context candidate through its Artifact tags."""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlencode

import httpx
from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.datastructures import FormData

from powercontext.builtin.runtime.bootstrap_context import BOOTSTRAP_TAG, bootstrap_excludes_kind
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.navigation import positive_revision
from powercontext.server.dashboard.revisions import check_replace_permission
from powercontext.server.dashboard.session import login_response, same_origin

MAX_BODY_BYTES = 16 * 1024
ERROR_CODES = frozenset({"conflict", "forbidden", "not_current", "inactive", "excluded", "tag_limit", "unavailable"})
VIEW_KEYS = frozenset({"period", "lang", "theme", "note_state", "q", "mode", "notes_page", "history", "compare"})


def _view_params(request: Request) -> dict[str, str]:
    # List and revision cursors can expire while the confirmation is open.
    return {key: value for key, value in request.query_params.items() if key in VIEW_KEYS}


def _tag_key(tag: str) -> str:
    # The Server compares labels by this normalized key, so a case variant is the same tag.
    return unicodedata.normalize("NFC", tag).casefold()


def desired_tags(tags: Sequence[str], action: Literal["add", "remove"]) -> tuple[str, ...] | None:
    """Return the replacement tag list, or None when the memory is already in the requested state."""

    selected = any(_tag_key(tag) == BOOTSTRAP_TAG for tag in tags)
    if action == "add":
        return None if selected else (*tags, BOOTSTRAP_TAG)
    return tuple(tag for tag in tags if _tag_key(tag) != BOOTSTRAP_TAG) if selected else None


async def load_startup_context(api: DashboardAPI, request: Request, ctx: dict[str, Any]) -> None:
    """Show the opened memory's startup selection from an authoritative tag read."""

    item = ctx["selected_note"]
    error = request.query_params.get("startup_error")
    result = request.query_params.get("startup_result")
    verifying = result in {"added", "removed"}
    view: dict[str, Any] = {
        "status": "inactive",
        "can_write": False,
        "editable": False,
        "etag": None,
        "ordinary_tags": [],
        "read_error": None,
        "result": None,
        "error": error if error in ERROR_CODES else None,
        "reload_url": ctx["link"]("notes", artifact=item["artifact_id"], revision=item["revision"]),
        "current_url": None,
        "return_query": urlencode(_view_params(request)),
    }
    ctx["startup_context"] = view
    if verifying and (item["state"] != "active" or not item["is_current"]):
        view["error"] = "changed"
    if item["state"] != "active":
        return
    if not item["is_current"]:
        current = item["current_artifact"]
        view.update(
            status="historical",
            current_url=ctx["link"]("notes", artifact=current["artifact_id"], revision=current["revision"]),
        )
        return
    try:
        tag_set, etag = await api.artifact_tags(ctx["scope"], "atomic-memory", item["artifact_id"])
    except ReadError as read_error:
        if read_error.status == 401:
            raise
        view.update(status="read_error", read_error=read_error)
        return
    tags = tag_set["tags"]
    selected = any(_tag_key(tag) == BOOTSTRAP_TAG for tag in tags)
    excluded = bootstrap_excludes_kind(item["kind"])
    if verifying:
        if request.query_params.get("startup_etag") == etag and selected == (result == "added"):
            view["result"] = result
        else:
            view["error"] = "changed"
    try:
        can_write = await check_replace_permission(request, api, ctx["scope"], "atomic-memory", item["artifact_id"])
    except ReadError as error:
        if error.status == 401:
            raise
        can_write = None
    view.update(
        status="selected" if selected else "unselected",
        excluded=excluded,
        can_write=can_write,
        editable=can_write and (selected or not excluded) and view["error"] not in {"conflict", "changed"},
        etag=etag,
        ordinary_tags=[tag for tag in tags if _tag_key(tag) != BOOTSTRAP_TAG],
    )


async def submit_startup_context(request: Request) -> Response:
    """Add or remove the startup tag with a conditional tag replace, then show the fresh state."""

    if not same_origin(request):
        return HTMLResponse(status_code=403)
    if len(await request.body()) > MAX_BODY_BYTES:
        return HTMLResponse(status_code=413)
    submission = _parse_submission(await request.form())
    if submission is None:
        return HTMLResponse(status_code=422)
    api = DashboardAPI(request)
    try:
        feedback = await _apply(api, request, submission)
    finally:
        await api.client.aclose()
    if feedback is None:
        return login_response(request=request)
    return submission.redirect(request, feedback)


@dataclass(frozen=True)
class _Submission:
    scope: str
    artifact_id: str
    revision: int
    action: Literal["add", "remove"]
    expected_etag: str

    def verification(self, etag: str) -> dict[str, str]:
        return {"startup_result": "added" if self.action == "add" else "removed", "startup_etag": etag}

    def write_feedback(self, response: httpx.Response, tags: tuple[str, ...]) -> dict[str, str] | None:
        if response.status_code == 200:
            etag = response.headers.get("ETag")
            if etag and set(response.json()["tags"]) == set(tags):
                return self.verification(etag)
        if response.status_code == 401:
            return None
        errors = {412: "conflict", 403: "forbidden", 422: "tag_limit"}
        return {"startup_error": errors.get(response.status_code, "unavailable")}

    def redirect(self, request: Request, feedback: dict[str, str]) -> RedirectResponse:
        identity = {"scope": self.scope, "artifact": self.artifact_id, "revision": str(self.revision)}
        query = urlencode(_view_params(request) | identity | feedback)
        return RedirectResponse(f"/dashboard/notes?{query}", status_code=303)


def _parse_submission(form: FormData) -> _Submission | None:
    fields = {
        name: str(form.get(name) or "") for name in ("scope", "artifact_id", "revision", "action", "expected_etag")
    }
    try:
        revision = positive_revision(fields["revision"])
    except ReadError:
        return None
    scope, artifact_id, expected_etag = fields["scope"], fields["artifact_id"], fields["expected_etag"]
    if (
        not scope.strip()
        or len(scope) > 256
        or not 1 <= len(artifact_id) <= 128
        or fields["action"] not in {"add", "remove"}
        or not 1 <= len(expected_etag) <= 256
    ):
        return None
    return _Submission(
        scope=scope,
        artifact_id=artifact_id,
        revision=revision,
        action="add" if fields["action"] == "add" else "remove",
        expected_etag=expected_etag,
    )


async def _apply(api: DashboardAPI, request: Request, submission: _Submission) -> dict[str, str] | None:
    """Return the redirect feedback, or None when the session expired. Nothing is written on any rejection."""

    scope, artifact_id = submission.scope, submission.artifact_id
    try:
        item = await api.atomic_memory_get(scope, artifact_id, submission.revision)
        if item["state"] != "active":
            return {"startup_error": "inactive"}
        if not item["is_current"]:
            return {"startup_error": "not_current"}
        if not await check_replace_permission(request, api, scope, "atomic-memory", artifact_id):
            return {"startup_error": "forbidden"}
        if submission.action == "add" and bootstrap_excludes_kind(item["kind"]):
            return {"startup_error": "excluded"}
        tag_set, etag = await api.artifact_tags(scope, "atomic-memory", artifact_id)
    except ReadError as error:
        if error.status == 401:
            return None
        return {"startup_error": "forbidden" if error.status == 403 else "unavailable"}
    if etag != submission.expected_etag:
        return {"startup_error": "conflict"}
    tags = desired_tags(tag_set["tags"], submission.action)
    if tags is None:
        return submission.verification(etag)
    try:
        response = await api.replace_memory_tags(scope, artifact_id, tags, expected_etag=submission.expected_etag)
    except ReadError:
        # A timed-out write may have committed; the page reads the authoritative state instead of retrying.
        return {"startup_error": "unavailable"}
    return submission.write_feedback(response, tags)
