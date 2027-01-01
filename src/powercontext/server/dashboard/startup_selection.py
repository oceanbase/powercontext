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

"""通过现有标签接口选择会话启动时可用的记忆。"""

from __future__ import annotations

import unicodedata
from typing import Any

from fastapi import Request

from powercontext.server.dashboard.api import DashboardAPI, ReadError, segment
from powercontext.server.dashboard.navigation import positive_revision

TAG = "bootstrap-context"


def _startup(tag: str) -> bool:
    return unicodedata.normalize("NFC", tag).casefold() == TAG


def _path(scope: str, artifact: str) -> str:
    if any(value in {"", ".", ".."} or "/" in value for value in (scope, artifact)):
        raise ReadError(422, "invalid_request")
    return f"/v1/scopes/{segment(scope)}/artifacts/atomic-memory/{segment(artifact)}"


async def _tags(api: DashboardAPI, path: str) -> tuple[list[str], str]:
    result = await api.send("GET", path + "/tags")
    if result.status_code != 200:
        raise ReadError(result.status_code, "startup_error")
    etag = result.headers.get("etag")
    try:
        tags = result.json()["tags"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ReadError(503, "startup_error") from exc
    if not etag or not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise ReadError(503, "startup_error")
    return tags, etag


async def load_selection(api: DashboardAPI, ctx: dict[str, Any]) -> None:
    note = ctx["selected_note"]
    if not note["is_current"] or note["state"] != "active":
        return
    try:
        tags, etag = await _tags(api, _path(ctx["scope"], note["artifact_id"]))
    except (ReadError, ValueError, KeyError, TypeError):
        ctx["startup"] = None
        return
    ctx["startup"] = {
        "selected": any(_startup(tag) for tag in tags),
        "ordinary": [tag for tag in tags if not _startup(tag)],
        "etag": etag,
        "writable": bool((ctx.get("history") or {}).get("can_edit_tags")),
    }


async def _active(api: DashboardAPI, path: str, revision: int) -> bool:
    state = await api.read(path + "/state")
    try:
        return state["state"] == "active" and state["artifact"]["revision"] == revision
    except (KeyError, TypeError) as exc:
        raise ReadError(503, "startup_error") from exc


async def update_selection(api: DashboardAPI, request: Request) -> None:
    form = await request.form()
    action = form.get("action")
    if action not in ("add", "remove"):
        raise ReadError(422, "invalid_request")
    path = _path(str(form.get("scope") or ""), str(form.get("artifact") or ""))
    revision = positive_revision(str(form.get("revision") or ""))
    supplied = request.headers.get("if-match")
    if not supplied:
        raise ReadError(428, "startup_conflict")
    # 只接受用户确认时的标签版本。普通标签始终由服务端重读。
    tags, etag = await _tags(api, path)
    if etag != supplied or any(_startup(tag) for tag in tags) != (action == "remove"):
        raise ReadError(412, "startup_conflict")
    # 标签跟随逻辑记忆。仅校验标签版本无法识别确认期间发生的内容变更。
    if not await _active(api, path, revision):
        raise ReadError(409, "startup_changed")
    desired = [tag for tag in tags if not _startup(tag)] if action == "remove" else [*tags, TAG]
    try:
        result = await api.send("PUT", path + "/tags", {"tags": desired}, {"If-Match": etag})
    except ReadError as exc:
        raise ReadError(503, "startup_unknown") from exc
    if result.status_code == 412:
        raise ReadError(412, "startup_conflict")
    if result.status_code != 200:
        raise ReadError(result.status_code, "startup_rejected")
    try:
        saved, _ = await _tags(api, path)
        verified = sorted(desired) == sorted(saved) and await _active(api, path, revision)
    except (ReadError, ValueError, KeyError, TypeError) as exc:
        raise ReadError(503, "startup_unknown") from exc
    if not verified:
        raise ReadError(409, "startup_unknown")
