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

"""Session startup eligibility (bootstrap-context tag) controls for Dashboard Atomic Memory details."""

from __future__ import annotations

import unicodedata
from typing import Any
from urllib.parse import urlencode

from fastapi import Request

from powercontext.builtin.authz.service import access_control_for_mode
from powercontext.server.context import current_principal
from powercontext.server.dashboard.api import DashboardAPI, ReadError, segment
from powercontext.server.dashboard.navigation import positive_revision

BOOTSTRAP_TAG = "bootstrap-context"
_BOOTSTRAP_KEY = unicodedata.normalize("NFC", BOOTSTRAP_TAG).casefold()
_RESULT_CODES = frozenset({
    "added",
    "removed",
    "conflict",
    "forbidden",
    "not_active_current",
    "read_failed",
    "verify_failed",
    "failed",
})


def normalize_tag(tag: str) -> str:
    return unicodedata.normalize("NFC", tag).casefold()


def has_bootstrap_tag(tags: list[str]) -> bool:
    return any(normalize_tag(tag) == _BOOTSTRAP_KEY for tag in tags)


def _ordinary_tags(tags: list[str]) -> list[str]:
    return [tag for tag in tags if normalize_tag(tag) != _BOOTSTRAP_KEY]


def _updated_tags(tags: list[str], action: str) -> list[str]:
    preserved = _ordinary_tags(tags)
    if action == "add":
        return [*preserved, BOOTSTRAP_TAG]
    return preserved


async def _can_write_artifact(api: DashboardAPI, scope: str, artifact_id: str) -> bool:
    from powercontext.server.app import _access_audit_context, _path_artifact_write_access

    access = access_control_for_mode(api.app.state.access_control, mode=api.app.state.access_mode)
    if access is None:
        return True
    if api.builtin is None:
        return False
    target = {"scope_id": scope, "family": "atomic-memory", "artifact_id": artifact_id}
    checks = _path_artifact_write_access(target, access.deployment_id)
    try:
        async with api.builtin.read_snapshot(scope) as reader:
            decisions = await access.for_read(reader.connection).check_batch(
                current_principal(),
                checks,
                context=_access_audit_context("dashboard_startup_selection"),
            )
    except Exception:
        return False
    return all(decision.allowed for decision in decisions)


def _tags_path(scope: str, artifact_id: str) -> str:
    return f"/v1/scopes/{segment(scope)}/artifacts/atomic-memory/{segment(artifact_id)}/tags"


async def load_startup_selection(api: DashboardAPI, note: dict[str, Any], *, scope: str) -> dict[str, Any]:
    """Read current startup eligibility and write permission for one displayed Atomic Memory."""
    artifact_id = str(note["artifact_id"])
    if not note.get("is_current") or note.get("state") != "active":
        return {
            "status": "not_eligible",
            "selected": False,
            "ordinary_tags": [],
            "etag": "",
            "can_write": False,
        }
    try:
        response = await api.send("GET", _tags_path(scope, artifact_id))
    except ReadError:
        return {
            "status": "read_failed",
            "selected": False,
            "ordinary_tags": [],
            "etag": "",
            "can_write": False,
        }
    etag = response.headers.get("etag") or ""
    if response.status_code != 200 or not etag:
        return {
            "status": "read_failed",
            "selected": False,
            "ordinary_tags": [],
            "etag": "",
            "can_write": False,
        }
    try:
        payload = response.json()
        raw_tags = payload.get("tags")
    except (ValueError, AttributeError):
        raw_tags = None
    if not isinstance(raw_tags, list) or not all(isinstance(tag, str) for tag in raw_tags):
        return {
            "status": "read_failed",
            "selected": False,
            "ordinary_tags": [],
            "etag": "",
            "can_write": False,
        }
    can_write = await _can_write_artifact(api, scope, artifact_id)
    return {
        "status": "ready",
        "selected": has_bootstrap_tag(raw_tags),
        "ordinary_tags": _ordinary_tags(raw_tags),
        "etag": etag,
        "can_write": can_write,
    }


def startup_return_url(
    *,
    scope: str,
    artifact_id: str,
    revision: int,
    lang: str,
    note_state: str,
    result: str,
) -> str:
    safe_result = result if result in _RESULT_CODES else "failed"
    safe_lang = lang if lang in {"en", "zh"} else "en"
    safe_state = note_state if note_state in {"active", "forgotten", "merged", "retired"} else "active"
    return "/dashboard/notes?" + urlencode({
        "scope": scope,
        "artifact": artifact_id,
        "revision": str(revision),
        "state": safe_state,
        "lang": safe_lang,
        "startup_result": safe_result,
    })


async def _verify_after_write(
    api: DashboardAPI, scope: str, artifact_id: str, revision: int, expected_tags: list[str]
) -> bool:
    try:
        verify = await api.send("GET", _tags_path(scope, artifact_id))
    except ReadError:
        return False
    if verify.status_code != 200:
        return False
    try:
        tags = verify.json().get("tags")
    except (ValueError, AttributeError):
        return False
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        return False
    # The server may reorder labels, but every ordinary display label must survive verbatim.
    if sorted(tags) != sorted(expected_tags):
        return False
    # Tag ETags do not cover the content revision or lifecycle state.
    try:
        state = await api.read(f"/v1/scopes/{segment(scope)}/artifacts/atomic-memory/{segment(artifact_id)}/state")
    except (ReadError, ValueError):
        return False
    expected = {"family": "atomic-memory", "artifact_id": artifact_id, "revision": revision}
    return isinstance(state, dict) and state.get("state") == "active" and state.get("artifact") == expected


async def submit_startup_selection(api: DashboardAPI, request: Request) -> str:  # noqa: C901
    """Conditionally add or remove bootstrap-context while preserving all ordinary tags and content revisions."""
    form = await request.form()
    scope = str(form.get("scope") or "")
    artifact_id = str(form.get("artifact_id") or "")
    expected_etag = str(form.get("expected_etag") or "")
    action = str(form.get("action") or "")
    lang = str(form.get("lang") or "en")
    note_state = str(form.get("note_state") or "active")
    try:
        revision = positive_revision(str(form.get("revision") or ""))
    except ReadError:
        return "/dashboard/notes?" + urlencode({"scope": scope, "lang": lang if lang in {"en", "zh"} else "en"})

    def redirect_with(code: str) -> str:
        return startup_return_url(
            scope=scope,
            artifact_id=artifact_id,
            revision=revision,
            lang=lang,
            note_state=note_state,
            result=code,
        )

    if action not in {"add", "remove"} or not scope or not artifact_id or not expected_etag:
        return redirect_with("failed")
    try:
        note = await api.atomic_memory_get(scope, artifact_id, revision)
    except ReadError as error:
        return redirect_with("forbidden" if error.status in {401, 403} else "read_failed")
    if not note.get("is_current") or note.get("state") != "active":
        return redirect_with("not_active_current")
    if not await _can_write_artifact(api, scope, artifact_id):
        return redirect_with("forbidden")
    try:
        current = await api.send("GET", _tags_path(scope, artifact_id))
    except ReadError:
        return redirect_with("read_failed")
    if current.status_code in {401, 403}:
        return redirect_with("forbidden")
    if current.status_code != 200:
        return redirect_with("read_failed")
    live_etag = current.headers.get("etag") or ""
    if not live_etag:
        return redirect_with("read_failed")
    if live_etag != expected_etag:
        return redirect_with("conflict")
    try:
        raw_tags = current.json().get("tags")
    except (ValueError, AttributeError):
        return redirect_with("read_failed")
    if not isinstance(raw_tags, list) or not all(isinstance(tag, str) for tag in raw_tags):
        return redirect_with("read_failed")
    next_tags = _updated_tags(raw_tags, action)
    try:
        put_response = await api.send(
            "PUT",
            _tags_path(scope, artifact_id),
            {"tags": next_tags},
            headers={"If-Match": expected_etag},
        )
    except ReadError:
        return redirect_with("failed")
    if put_response.status_code in {412, 428}:
        return redirect_with("conflict")
    if put_response.status_code in {401, 403}:
        return redirect_with("forbidden")
    if put_response.status_code != 200:
        return redirect_with("failed")
    if not await _verify_after_write(api, scope, artifact_id, revision, next_tags):
        return redirect_with("verify_failed")
    return redirect_with("added" if action == "add" else "removed")
