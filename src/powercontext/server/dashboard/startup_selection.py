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

"""Select an Atomic Memory as a session startup candidate through its ``bootstrap-context`` tag.

The Dashboard only changes the tag. It writes through the public tag API with the ETag the reader
reviewed, and reports a result only after reading the tags and the memory's current revision again.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field, replace
from hashlib import sha256
from typing import Any
from urllib.parse import urlencode

from fastapi import Request

from powercontext.builtin.runtime.application import _BOOTSTRAP_TAG, _secret_memory_kind
from powercontext.builtin.tags import normalize_tags
from powercontext.limits import MAX_TARGET_TAGS_CEILING
from powercontext.server.dashboard.api import DashboardAPI, ReadError, segment
from powercontext.server.dashboard.navigation import positive_revision
from powercontext.server.dashboard.revisions import replace_allowed
from powercontext.server.dashboard.session import same_origin

MAX_BODY_BYTES = 8 * 1024
PAGE_READ_SECONDS = 5
_FIELDS = {"scope", "artifact", "revision", "action", "etag"}
_ETAG = re.compile(r'"tags:[0-9a-f]{64}"')
_NOTICE_STATUS = {
    "added": 200,
    "removed": 200,
    "conflict": 412,
    "memory_changed": 409,
    "changed_again": 409,
    "forbidden": 403,
    "tag_limit": 422,
    "rejected": 422,
    "not_saved": 503,
    "unconfirmed": 503,
}


@dataclass(frozen=True)
class StartupSelection:
    """What the page may say and offer about one opened memory revision."""

    scope: str
    artifact_id: str
    revision: int
    current_revision: int
    status: str
    """``ready``, ``historical``, ``inactive`` or ``unreadable``. Only ``ready`` carries tags."""
    excluded_kind: bool = False
    labels: dict[str, str] = field(default_factory=dict)
    etag: str = ""
    tag_limit: int = 0
    can_write: bool | None = None
    """``None`` when the permission check itself failed."""
    error_status: int | None = None
    notice: str | None = None

    @property
    def key(self) -> str:
        """Bind a rendered control to one Scope and revision, so a late response cannot fill another one."""

        identity = "\0".join((self.scope, self.artifact_id, str(self.revision)))
        return sha256(identity.encode()).hexdigest()[:24]

    @property
    def selected(self) -> bool:
        return _BOOTSTRAP_TAG in self.labels

    @property
    def ordinary_tags(self) -> tuple[str, ...]:
        return tuple(label for key, label in self.labels.items() if key != _BOOTSTRAP_TAG)

    @property
    def action(self) -> str:
        return "remove" if self.selected else "add"

    @property
    def blocked(self) -> str | None:
        """Why the action cannot be offered even though the memory and its tags are readable."""

        if self.can_write is None:
            return "permission_unknown"
        if not self.can_write:
            return "read_only"
        if self.excluded_kind and not self.selected:
            return "excluded_kind"
        # A write must satisfy the current limit even when it only removes one label.
        if len(self.updated_labels(self.action)) > self.tag_limit:
            return "tag_limit"
        return None

    @property
    def http_status(self) -> int:
        if self.notice is not None:
            return _NOTICE_STATUS[self.notice]
        return self.error_status or 200

    def updated_labels(self, action: str) -> dict[str, str]:
        labels = {key: label for key, label in self.labels.items() if key != _BOOTSTRAP_TAG}
        if action == "add":
            labels[_BOOTSTRAP_TAG] = self.labels.get(_BOOTSTRAP_TAG, _BOOTSTRAP_TAG)
        return labels

    def control_url(self, language: str) -> str:
        return "/dashboard/notes/startup?" + urlencode({
            "scope": self.scope,
            "artifact": self.artifact_id,
            "revision": self.revision,
            "lang": language,
        })

    def current_url(self, language: str) -> str:
        return "/dashboard/notes?" + urlencode({
            "scope": self.scope,
            "artifact": self.artifact_id,
            "revision": self.current_revision,
            "lang": language,
        })


def _selection(scope: str, note: dict[str, Any]) -> StartupSelection:
    return StartupSelection(
        scope=scope,
        artifact_id=note["artifact"]["artifact_id"],
        revision=note["artifact"]["revision"],
        current_revision=note["current_artifact"]["revision"],
        status="inactive" if note["state"] != "active" else "ready" if note["is_current"] else "historical",
        excluded_kind=_secret_memory_kind(note["kind"]),
    )


def _tags_path(scope: str, artifact_id: str) -> str:
    return f"/v1/scopes/{segment(scope)}/artifacts/atomic-memory/{segment(artifact_id)}/tags"


async def _with_tags(api: DashboardAPI, selection: StartupSelection) -> StartupSelection:
    response = await api.send("GET", _tags_path(selection.scope, selection.artifact_id))
    if response.status_code != 200:
        raise ReadError(response.status_code, "tags_unavailable", response.headers.get("X-PowerContext-Request-ID"))
    return replace(
        selection,
        labels=normalize_tags(tuple(response.json()["tags"]), maximum=MAX_TARGET_TAGS_CEILING),
        etag=response.headers["ETag"],
        tag_limit=api.app.state.tag_limits.max_per_artifact,
    )


async def _with_permission(api: DashboardAPI, selection: StartupSelection) -> StartupSelection:
    try:
        allowed = await replace_allowed(api.request, api, selection.scope, "atomic-memory", selection.artifact_id)
    except ReadError as error:
        if error.status == 401:
            raise
        allowed = None
    return replace(selection, can_write=allowed)


async def _present(api: DashboardAPI, selection: StartupSelection) -> StartupSelection:
    """Read the tags and permission for an active current revision. Never read a failure as unselected."""

    if selection.status != "ready":
        return selection
    try:
        async with asyncio.timeout(PAGE_READ_SECONDS):
            return await _with_permission(api, await _with_tags(api, selection))
    except (ReadError, TimeoutError) as error:
        failure = ReadError.from_exception(error)
        if failure.status == 401:
            raise failure from error
        return replace(selection, status="unreadable", error_status=failure.status)


async def load_startup_selection(api: DashboardAPI, ctx: dict[str, Any]) -> None:
    """Describe startup selection for the memory the page has already read and authorized."""

    if ctx["selected_note"] is not None:
        ctx["startup_selection"] = await _present(api, _selection(ctx["scope"], ctx["selected_note"]))


async def reload_startup_selection(api: DashboardAPI, request: Request) -> StartupSelection:
    query = request.query_params
    scope, artifact = _identity(query.get("scope"), query.get("artifact"))
    return await _present(api, await _read(api, scope, artifact, positive_revision(query.get("revision"))))


async def submit_startup_selection(api: DashboardAPI, request: Request) -> StartupSelection:
    """Apply one confirmed change, then describe what the Server actually holds."""

    scope, artifact, revision, action, etag = await _submission(request)
    before = await _read(api, scope, artifact, revision)
    if before.status != "ready":
        return replace(before, notice="memory_changed")
    before = await _with_tags(api, before)
    if before.etag != etag:
        return replace(before, notice="conflict")
    wanted = before.updated_labels(action)
    try:
        response = await api.send(
            "PUT", _tags_path(scope, artifact), {"tags": list(wanted.values())}, headers={"If-Match": etag}
        )
    except ReadError:
        status = 503
    else:
        status = response.status_code
    if status == 401:
        raise ReadError(401, "unauthorized")
    if status == 412:
        return replace(before, notice="conflict")
    if 400 <= status < 500:
        notice = {403: "forbidden", 404: "memory_changed"}.get(status, "rejected")
        if status == 422 and len(wanted) > before.tag_limit:
            notice = "tag_limit"
        return replace(await _with_permission(api, before), notice=notice)
    return await _verify(api, before, action, wanted, accepted=status == 200)


async def _verify(
    api: DashboardAPI, before: StartupSelection, action: str, wanted: dict[str, str], *, accepted: bool
) -> StartupSelection:
    """Decide the outcome from a new read. A write whose response was lost is never sent again."""

    try:
        after = await _read(api, before.scope, before.artifact_id, before.revision)
        if after.status != "ready":
            return replace(after, notice="memory_changed")
        after = await _with_permission(api, await _with_tags(api, after))
    except ReadError as error:
        if error.status == 401:
            raise
        return replace(before, notice="unconfirmed")
    if after.labels == wanted:
        return replace(after, notice="added" if action == "add" else "removed")
    if not accepted and after.etag == before.etag:
        return replace(after, notice="not_saved")
    return replace(after, notice="changed_again")


async def _read(api: DashboardAPI, scope: str, artifact: str, revision: int) -> StartupSelection:
    return _selection(scope, await api.atomic_memory_get(scope, artifact, revision))


def _identity(scope: str | None, artifact: str | None) -> tuple[str, str]:
    if (
        not scope
        or not scope.strip()
        or len(scope) > 256
        or not artifact
        or len(artifact) > 128
        or any(not 33 <= ord(char) <= 126 for char in artifact)
    ):
        raise ReadError(422, "invalid_request")
    return scope, artifact


async def _submission(request: Request) -> tuple[str, str, int, str, str]:
    if not same_origin(request):
        raise ReadError(403, "cross_origin_request")
    if len(await request.body()) > MAX_BODY_BYTES:
        raise ReadError(413, "invalid_request")
    form = await request.form()
    if set(form) != _FIELDS or any(len(form.getlist(key)) != 1 for key in form):
        raise ReadError(422, "invalid_request")
    scope, artifact = _identity(str(form["scope"]), str(form["artifact"]))
    action, etag = str(form["action"]), str(form["etag"])
    if action not in {"add", "remove"} or not _ETAG.fullmatch(etag):
        raise ReadError(422, "invalid_request")
    return scope, artifact, positive_revision(str(form["revision"])), action, etag
