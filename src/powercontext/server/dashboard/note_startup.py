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

"""Edit only the startup tag of a reviewed, current Atomic Memory."""

from dataclasses import dataclass
from typing import Any

from fastapi import Request

from powercontext.builtin.runtime.application import _BOOTSTRAP_TAG, _secret_memory_kind
from powercontext.builtin.tags import normalize_tags
from powercontext.limits import MAX_TARGET_TAGS_CEILING
from powercontext.server.dashboard.api import DashboardAPI, ReadError, segment
from powercontext.server.dashboard.navigation import positive_revision


@dataclass(frozen=True)
class StartupTags:
    etag: str
    ordinary: tuple[str, ...]
    selected: bool


def _path(scope: str, artifact: str) -> str:
    return f"/v1/scopes/{segment(scope)}/artifacts/atomic-memory/{segment(artifact)}/tags"


async def _read_tags(api: DashboardAPI, scope: str, artifact: str) -> StartupTags:
    result = await api.send("GET", _path(scope, artifact))
    if result.is_error:
        raise ReadError(result.status_code, "startup_read_failed")
    etag = result.headers.get("ETag")
    if not etag:
        raise ReadError(503, "startup_read_failed")
    labels = normalize_tags(tuple(result.json()["tags"]), maximum=MAX_TARGET_TAGS_CEILING)
    selected = labels.pop(_BOOTSTRAP_TAG, None) is not None
    return StartupTags(etag, tuple(labels.values()), selected)


async def submit_startup(api: DashboardAPI, request: Request) -> tuple[str, ...]:
    """Rebuild the write from authoritative labels, retaining the original form's precondition."""

    query = request.query_params
    scope, artifact = query.get("scope", ""), query.get("artifact", "")
    revision = positive_revision(query.get("revision"))
    if not scope.strip() or len(scope) > 256 or not 1 <= len(artifact) <= 128 or len(query) != len(query.multi_items()):
        raise ReadError(422, "invalid_request")
    if len(await request.body()) > 2048:
        raise ReadError(413, "invalid_request")
    form = await request.form()
    if (
        set(form) != {"action", "expected_etag"}
        or len(form.multi_items()) != 2
        or form["action"] not in {"add", "remove"}
    ):
        raise ReadError(422, "invalid_request")
    adding = form["action"] == "add"
    tags = await _read_tags(api, scope, artifact)
    if tags.etag != form["expected_etag"] or tags.selected == adding:
        raise ReadError(412, "startup_conflict")
    # A tag ETag deliberately survives content revisions and lifecycle changes.
    note = await api.atomic_memory_get(scope, artifact, revision)
    if not note["is_current"] or note["state"] != "active" or (adding and _secret_memory_kind(note["kind"])):
        raise ReadError(409, "startup_changed")
    expected = (*tags.ordinary, _BOOTSTRAP_TAG) if adding else tags.ordinary
    result = await api.send("PUT", _path(scope, artifact), {"tags": list(expected)}, headers={"If-Match": tags.etag})
    if result.is_error:
        raise ReadError(result.status_code, "startup_write_failed")
    return expected


async def load_startup(api: DashboardAPI, ctx: dict[str, Any]) -> None:
    """Verify an update against the reloaded detail and an independent tag read."""

    note = ctx["selected_note"]
    if not note or ctx.get("startup_error"):
        return
    expected = ctx.get("startup_expected")
    if not note["is_current"] or note["state"] != "active":
        if expected is not None:
            ctx["startup_error"] = "startup_unverified"
        return
    try:
        tags = await _read_tags(api, ctx["scope"], note["artifact_id"])
    except ReadError as error:
        if error.status == 401:
            raise
        ctx["startup_error"] = "startup_read_failed" if expected is None else "startup_unverified"
        return
    if expected is not None:
        actual = (*tags.ordinary, _BOOTSTRAP_TAG) if tags.selected else tags.ordinary
        if actual != expected:
            ctx["startup_error"] = "startup_unverified"
            return
    ctx["startup_tags"] = tags
    ctx["startup_excluded"] = _secret_memory_kind(note["kind"])
    ctx["startup_full"] = not tags.selected and len(tags.ordinary) >= api.app.state.tag_limits.max_per_artifact
