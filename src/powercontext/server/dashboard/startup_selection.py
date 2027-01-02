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

"""Conditional startup selection through the existing authorized tag boundary."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse

from powercontext.builtin.runtime.bootstrap_context import BOOTSTRAP_TAG, secret_memory_kind
from powercontext.builtin.sources import validate_scope_id
from powercontext.builtin.tags import normalize_tags
from powercontext.limits import MAX_TARGET_TAGS_CEILING
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.navigation import (
    NOTES_STARTUP_PAGE_PATH,
    NOTES_STARTUP_PATH,
    notes_browsing_return,
    positive_revision,
    reading_return,
    request_reading_return,
    retarget_notes_return,
)
from powercontext.server.dashboard.preferences import presentation, remember_language
from powercontext.server.dashboard.revisions import replace_allowed
from powercontext.server.dashboard.session import same_origin

MAX_BODY_BYTES = 8192
READ_SECONDS = 5
WRITE_SECONDS = 20


@dataclass
class Selection:
    scope: str
    artifact: str
    revision: int
    state_version: int = 0
    current_revision: int = 0
    state: str = "unreadable"
    labels: dict[str, str] | None = None
    etag: str = ""
    allowed: bool | None = None
    excluded: bool = False
    limit: int = 0
    notice: str = ""
    status: int = 200
    phase: str = "not_sent"
    url: str = ""
    return_to: str = ""
    preview: str | None = None

    @property
    def selected(self):
        return self.labels is not None and BOOTSTRAP_TAG in self.labels

    @property
    def action(self):
        return "remove" if self.selected else "add"

    def desired(self, action):
        labels = dict(self.labels or {})
        if action == "add":
            labels.setdefault(BOOTSTRAP_TAG, BOOTSTRAP_TAG)
        else:
            labels.pop(BOOTSTRAP_TAG, None)
        return labels

    @property
    def blocked(self):
        if self.state != "active":
            return self.state
        if self.labels is None:
            return "unreadable"
        if self.allowed is None:
            return "permission_unknown"
        if not self.allowed:
            return "read_only"
        if self.excluded and not self.selected:
            return "excluded"
        if len(self.desired(self.action)) > self.limit:
            return "tag_limit"
        return ""


async def memory(api, value):
    note = await api.atomic_memory_get(value.scope, value.artifact, value.revision)
    value.current_revision = note["current_artifact"]["revision"]
    value.state_version = note["state_version"]
    value.state = note["state"] if note["is_current"] else "historical"
    value.excluded = note["is_current"] and secret_memory_kind(note["kind"])
    value.preview = note["text"][:2000] + ("…" if len(note["text"]) > 2000 else "")


async def tags(api, value):
    response = await api.artifact_tags(value.scope, "atomic-memory", value.artifact)
    if response.status_code != 200:
        raise ReadError(response.status_code, "tags_unavailable")
    try:
        labels = response.json()["tags"]
        if not isinstance(labels, list):
            raise TypeError  # noqa: TRY301 -- Normalize malformed transport data below.
        labels = normalize_tags(tuple(labels), maximum=MAX_TARGET_TAGS_CEILING)
        etag = response.headers["ETag"]
        if not etag:
            raise ValueError  # noqa: TRY301 -- An absent precondition is not a valid tag read.
        limit = api.app.state.tag_limits.max_per_artifact
    except (ValueError, KeyError, TypeError) as error:
        raise ReadError(503, "tags_unavailable") from error
    # Adopt a tag read only after the whole response and its precondition are valid.
    value.labels, value.etag, value.limit = labels, etag, limit


async def permission(api, value):
    try:
        value.allowed = await replace_allowed(api.request, api, value.scope, "atomic-memory", value.artifact)
    except ReadError as error:
        if error.status == 401:
            raise
        value.allowed = None


def fail(value, notice, status):
    value.notice, value.status = notice, status
    return value


async def load(api, value):
    try:
        async with asyncio.timeout(READ_SECONDS):
            await memory(api, value)
            await tags(api, value)
            await permission(api, value)
    except (ReadError, TimeoutError) as error:
        if isinstance(error, ReadError) and error.status == 401:
            raise
        if isinstance(error, ReadError) and error.status in {403, 404}:
            value.preview = None
            fail(value, "forbidden" if error.status == 403 else "memory_changed", error.status)
        else:
            fail(value, "unreadable", 503)
    return value


async def submission(request):
    if not same_origin(request):
        raise ReadError(403, "forbidden")
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        raise ReadError(422, "invalid_request")
    limit = min(MAX_BODY_BYTES, request.scope.get("state", {}).get("dashboard_startup_body_limit", MAX_BODY_BYTES))
    body = bytearray()
    try:
        async with asyncio.timeout(READ_SECONDS):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    raise ReadError(413, "invalid_request")
                body.extend(chunk)
    except TimeoutError as error:
        raise ReadError(503, "not_sent") from error
    try:
        fields = parse_qs(body.decode(), keep_blank_values=True, max_num_fields=6, strict_parsing=True)
    except (ValueError, UnicodeError) as error:
        raise ReadError(422, "invalid_request") from error
    return parse_fields(fields)


def parse_fields(fields):
    if not fields.get("etag", [""])[0]:
        raise ReadError(428, "precondition")
    if set(fields) != {"scope", "artifact", "revision", "state_version", "action", "etag"}:
        raise ReadError(422, "invalid_request")
    if any(len(values) != 1 for values in fields.values()):
        raise ReadError(422, "invalid_request")
    data = {key: values[0] for key, values in fields.items()}
    if data["action"] not in {"add", "remove"}:
        raise ReadError(422, "invalid_request")
    etag = data["etag"]
    if len(etag) > 1024 or any(ord(char) < 32 or ord(char) > 126 for char in etag):
        raise ReadError(422, "invalid_request")
    version = data["state_version"]
    if not version.isdecimal() or len(version) > 19:
        raise ReadError(422, "invalid_request")
    return identity(data), int(version), data["action"], etag


def identity(data):
    scope, artifact = data.get("scope", ""), data.get("artifact", "")
    try:
        scope = validate_scope_id(scope)
    except ValueError as error:
        raise ReadError(422, "invalid_request") from error
    if any(ord(char) < 32 or ord(char) == 127 for char in scope):
        raise ReadError(422, "invalid_request")
    if not artifact or len(artifact) > 128:
        raise ReadError(422, "invalid_request")
    if any(not 33 <= ord(char) <= 126 for char in artifact):
        raise ReadError(422, "invalid_request")
    return Selection(scope, artifact, positive_revision(data.get("revision")))


async def submit(api, value, expected_version, action, etag, *, deadline):  # noqa: C901 -- Keep the write boundary and outcome phases explicit.
    try:
        async with asyncio.timeout_at(deadline):
            await memory(api, value)
            if value.state != "active" or value.state_version != expected_version:
                return fail(value, "memory_changed", 409)
            await permission(api, value)
            if value.allowed is not True:
                return fail(
                    value,
                    "permission_unknown" if value.allowed is None else "read_only",
                    503 if value.allowed is None else 403,
                )
            if action == "add" and value.excluded:
                return fail(value, "excluded", 422)
            await tags(api, value)
            if value.etag != etag:
                return fail(value, "conflict", 412)
            wanted = value.desired(action)
            if wanted == value.labels:
                return fail(value, "already", 200)
            if len(wanted) > value.limit:
                return fail(value, "tag_limit", 422)
            value.phase = "sent"
            response = await api.replace_artifact_tags(
                value.scope, "atomic-memory", value.artifact, list(wanted.values()), expected_etag=etag
            )
            if response.status_code == 401:
                raise ReadError(401, "unauthorized")  # noqa: TRY301 -- Preserve the login boundary.
            if response.status_code == 412:
                # The write was rejected, but the preceding tag read is now stale.
                value.labels = None
                return fail(value, "conflict", 412)
            if 400 <= response.status_code < 500:
                if response.status_code == 403:
                    value.allowed = False
                return fail(
                    value,
                    {403: "forbidden", 404: "memory_changed"}.get(response.status_code, "rejected"),
                    response.status_code,
                )
            if response.status_code != 200:
                value.labels = None
                return fail(value, "unconfirmed", 503)
            value.phase = "accepted"
            await tags(api, value)
            await memory(api, value)
            if value.labels != wanted or value.state != "active" or value.state_version != expected_version:
                return fail(value, "changed_again", 409)
            return fail(value, "added" if action == "add" else "removed", 200)
    except (ReadError, TimeoutError) as error:
        if isinstance(error, ReadError) and error.status == 401:
            raise
        if value.phase == "not_sent" and isinstance(error, ReadError) and error.status in {403, 404}:
            return fail(value, "forbidden" if error.status == 403 else "memory_changed", error.status)
        notice = {"not_sent": "not_sent", "sent": "unconfirmed", "accepted": "accepted_unknown"}[value.phase]
        if value.phase != "not_sent":
            value.labels = None
        return fail(value, notice, 503)


def _detail_url(value: Selection, language: str) -> str:
    return "/dashboard/notes?" + urlencode({
        "scope": value.scope,
        "artifact": value.artifact,
        "revision": value.revision,
        "lang": language,
    })


def _page_url(value: Selection, language: str, return_to: str) -> str:
    params = {
        "scope": value.scope,
        "artifact": value.artifact,
        "revision": value.revision,
        "lang": language,
    }
    if return_to:
        params["return_to"] = return_to
    return NOTES_STARTUP_PAGE_PATH + "?" + urlencode(params)


async def _respond(request: Request, *, standalone: bool):
    from powercontext.server.dashboard.session import login_response

    api = DashboardAPI(request)
    value = None
    try:
        if request.method == "POST":
            deadline = asyncio.get_running_loop().time() + WRITE_SECONDS
            value, version, action, etag = await submission(request)
            value = await submit(api, value, version, action, etag, deadline=deadline)
        else:
            value = await load(api, identity(request.query_params))
    except ReadError as error:
        if error.status == 401:
            response = login_response(request=request, next_url=_login_target(request))
            if not standalone:
                response.headers["X-Startup-Login"] = "1"
            return response
        return _render_error(request, error, standalone=standalone)
    finally:
        await api.client.aclose()
    return _render_value(request, value, standalone=standalone)


def _login_target(request: Request) -> str:
    if request.url.path == NOTES_STARTUP_PAGE_PATH:
        target = request_reading_return(request)
        if target is not None:
            return target
    target = reading_return(request.query_params.get("return_to")) or request_reading_return(request)
    if target is not None:
        return target
    try:
        query_value = identity(request.query_params)
    except ReadError:
        return "/dashboard/notes"
    return _detail_url(query_value, presentation(request)["language"])


def _render_error(request: Request, error: ReadError, *, standalone: bool) -> HTMLResponse:
    from powercontext.server.dashboard.routes import ENV

    values = presentation(request)
    notice = "precondition" if error.status == 428 else "not_sent" if error.code == "not_sent" else "rejected"
    if standalone:
        raw_return = reading_return(request.query_params.get("return_to"))
        detail_url = raw_return or "/dashboard/notes"
        try:
            query_value = identity(request.query_params)
        except ReadError:
            reload_url = detail_url
        else:
            reload_url = _page_url(query_value, values["language"], raw_return or "")
        response = HTMLResponse(
            ENV.get_template("startup-page.html").render(
                value=None, notice=notice, standalone=True, reload_url=reload_url, detail_url=detail_url, **values
            ),
            status_code=error.status,
            headers={"Cache-Control": "no-store"},
        )
        remember_language(response, request)
        return response
    return HTMLResponse(
        ENV.get_template("components/startup-error.html").render(
            notice=notice,
            standalone=False,
            reload_url="/dashboard/notes",
            detail_url="/dashboard/notes",
            **values,
        ),
        status_code=error.status,
        headers={"Cache-Control": "no-store", "X-Startup-HTML": "1"},
    )


def _render_value(request: Request, value: Selection, *, standalone: bool) -> HTMLResponse:
    from powercontext.server.dashboard.routes import ENV

    values = presentation(request)
    raw_return = reading_return(request.query_params.get("return_to"))
    value.return_to = notes_browsing_return(raw_return, scope=value.scope) or ""
    return_param = value.return_to
    detail_url = value.return_to or _detail_url(value, values["language"])
    params = {
        "scope": value.scope,
        "artifact": value.artifact,
        "revision": value.revision,
        "lang": values["language"],
    }
    if return_param:
        params["return_to"] = return_param
    if standalone:
        value.url = NOTES_STARTUP_PAGE_PATH + "?" + urlencode(params)
    else:
        value.url = NOTES_STARTUP_PATH + "?" + urlencode(params)
    reload_url = value.url
    current_url = retarget_notes_return(
        raw_return,
        scope=value.scope,
        artifact=value.artifact,
        revision=value.current_revision or value.revision,
    ) or "/dashboard/notes?" + urlencode({
        "scope": value.scope,
        "artifact": value.artifact,
        "revision": value.current_revision or value.revision,
        "lang": values["language"],
    })
    template = "startup-page.html" if standalone else "components/startup-selection.html"
    headers = {"Cache-Control": "no-store"}
    if not standalone:
        headers["X-Startup-HTML"] = "1"
    response = HTMLResponse(
        ENV.get_template(template).render(
            value=value,
            current_url=current_url,
            startup_tag=BOOTSTRAP_TAG,
            standalone=standalone,
            reload_url=reload_url,
            detail_url=detail_url,
            **values,
        ),
        status_code=value.status,
        headers=headers,
    )
    if standalone:
        remember_language(response, request)
    return response


async def endpoint(request: Request):
    return await _respond(request, standalone=False)


async def page_endpoint(request: Request):
    return await _respond(request, standalone=True)
