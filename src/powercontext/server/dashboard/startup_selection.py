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

"""Manage the ``bootstrap-context`` startup tag on active Atomic Memories in the Dashboard."""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from fastapi import Request

from powercontext.builtin.runtime.bootstrap_context import BOOTSTRAP_CONTEXT_TAG, is_secret_memory_kind
from powercontext.server.dashboard.api import DashboardAPI, ReadError, segment
from powercontext.server.dashboard.navigation import positive_revision
from powercontext.server.dashboard.revisions import _can_replace

NOTES_PRESERVED_QUERY_KEYS = (
    "scope",
    "period",
    "lang",
    "q",
    "mode",
    "notes_page",
    "notes_cursor",
    "notes_history",
    "note_state",
    "artifact",
    "revision",
    "compare",
    "notes_revision_cursor",
)
VALID_ACTIONS = frozenset({"add", "remove"})


@dataclass(frozen=True)
class StartupSelectionSubmission:
    """Validated POST payload for adding or removing the startup tag."""

    scope: str
    artifact_id: str
    revision: int | None
    action: str
    expected_etag: str
    preserved_params: dict[str, str]


@dataclass(frozen=True)
class StartupSelectionOutcome:
    """Result of processing a startup selection update."""

    ok: bool = False
    status: int = 200
    result_code: str | None = None
    error_code: str | None = None
    current_revision: int | None = None
    login: bool = False


def tag_key(label: str) -> str:
    """Normalize a tag label the same way ``normalize_tags`` matches labels."""

    return unicodedata.normalize("NFC", label).casefold()


def has_startup_tag(tags: Sequence[str]) -> bool:
    """Return whether ``tags`` already contains the ``bootstrap-context`` tag."""

    return any(tag_key(tag) == BOOTSTRAP_CONTEXT_TAG for tag in tags)


def ordinary_tags(tags: Sequence[str]) -> list[str]:
    """Return all tags other than ``bootstrap-context``, preserving display spelling."""

    return [tag for tag in tags if tag_key(tag) != BOOTSTRAP_CONTEXT_TAG]


def toggle_startup_tag(tags: Sequence[str], *, add: bool) -> list[str]:
    """Add or remove only ``bootstrap-context`` while preserving every ordinary tag."""

    if add:
        return list(tags) if has_startup_tag(tags) else [*tags, BOOTSTRAP_CONTEXT_TAG]
    return ordinary_tags(tags)


def preserved_notes_params(
    query_params: Mapping[str, str],
    form: Mapping[str, Any] | None = None,
    *,
    scope: str | None = None,
    artifact_id: str | None = None,
    revision: int | None = None,
) -> dict[str, str]:
    """Collect Notes query parameters so links, pagination, and reload preserve search and filters."""

    params: dict[str, str] = {}
    for key in NOTES_PRESERVED_QUERY_KEYS:
        raw = query_params.get(key)
        if (raw is None or raw == "") and form is not None:
            form_value = form.get(key)
            raw = str(form_value) if form_value is not None else None
        if raw is not None and raw != "":
            params[key] = raw
    if scope:
        params["scope"] = scope
    if artifact_id and revision is not None:
        params["artifact"] = artifact_id
        params["revision"] = str(revision)
    if not params.get("q", "").strip():
        params.pop("q", None)
        params.pop("notes_page", None)
    return params


def notes_view_request(request: Request, params: Mapping[str, str]) -> Request:
    """Build a GET /dashboard/notes request view carrying preserved Notes query parameters."""

    encoded = urlencode(list(params.items())).encode("ascii")
    return Request({
        **request.scope,
        "method": "GET",
        "path": "/dashboard/notes",
        "raw_path": b"/dashboard/notes",
        "query_string": encoded,
    })


def parse_submission(request: Request, form: Mapping[str, Any]) -> StartupSelectionSubmission:
    """Parse form fields and preserved Notes query parameters."""

    scope = str(form.get("scope") or request.query_params.get("scope") or "").strip()[:256]
    artifact_id = str(form.get("artifact_id") or request.query_params.get("artifact") or "").strip()[:128]
    raw_revision = str(form.get("revision") or request.query_params.get("revision") or "").strip()
    revision: int | None
    try:
        revision = positive_revision(raw_revision) if raw_revision else None
    except ReadError:
        revision = None
    action = str(form.get("action") or "").strip()
    expected_etag = str(form.get("expected_etag") or "").strip()
    preserved = preserved_notes_params(
        request.query_params,
        form,
        scope=scope or None,
        artifact_id=artifact_id or None,
        revision=revision,
    )
    return StartupSelectionSubmission(
        scope=scope,
        artifact_id=artifact_id,
        revision=revision,
        action=action,
        expected_etag=expected_etag,
        preserved_params=preserved,
    )


def _tags_path(scope: str, artifact_id: str) -> str:
    return f"/v1/scopes/{segment(scope)}/artifacts/atomic-memory/{segment(artifact_id)}/tags"


def _state_path(scope: str, artifact_id: str) -> str:
    return f"/v1/scopes/{segment(scope)}/artifacts/atomic-memory/{segment(artifact_id)}/state"


def _response_error_code(response: Any, default: str = "service_unavailable") -> str:
    with suppress(ValueError, KeyError, TypeError, AttributeError):
        code = response.json().get("error", {}).get("code")
        if isinstance(code, str) and code:
            return code
    return default


def _is_tag_limit_rejection(response: Any) -> bool:
    with suppress(ValueError, KeyError, TypeError, AttributeError):
        error = response.json().get("error")
        if not isinstance(error, dict):
            return False
        details = error.get("details")
        errors = details.get("errors") if isinstance(details, dict) else None
        if isinstance(errors, list) and any(
            isinstance(item, dict) and item.get("type") == "too_long" for item in errors
        ):
            return True
    return False


def _parse_state_payload(response: Any) -> tuple[str, int | None] | None:
    try:
        payload = response.json()
    except (ValueError, TypeError, AttributeError):
        return None
    if not isinstance(payload, dict):
        return None
    artifact = payload.get("artifact")
    if not isinstance(artifact, dict):
        return None
    raw_revision = artifact.get("revision")
    revision = raw_revision if isinstance(raw_revision, int) and not isinstance(raw_revision, bool) else None
    return str(payload.get("state") or ""), revision


async def _read_tags(api: DashboardAPI, scope: str, artifact_id: str) -> tuple[list[str], str] | ReadError:
    try:
        response = await api.send("GET", _tags_path(scope, artifact_id))
    except ReadError as error:
        return error
    if response.status_code != 200:
        return ReadError(
            response.status_code,
            _response_error_code(response),
            response.headers.get("X-PowerContext-Request-ID"),
        )
    try:
        payload = response.json()
        raw_tags = payload["tags"]
        etag = response.headers.get("etag") or ""
        if not isinstance(raw_tags, list) or not all(isinstance(tag, str) for tag in raw_tags) or not etag:
            return ReadError(503, "service_unavailable")
    except (ValueError, KeyError, TypeError):
        return ReadError(503, "service_unavailable")
    return raw_tags, etag


async def load_startup_selection(
    api: DashboardAPI,
    request: Request,
    ctx: dict[str, Any],
) -> None:
    """Populate startup eligibility, current tags, ETag, and permission state for the selected note."""

    note = ctx.get("selected_note")
    scope = ctx.get("scope")
    if not isinstance(note, dict) or not scope:
        ctx["startup_selection"] = None
        return

    outcome: StartupSelectionOutcome | None = ctx.get("startup_outcome")

    artifact_id = note["artifact_id"]
    revision = note["revision"]
    is_current = bool(note.get("is_current"))
    state = str(note.get("state") or "")
    is_active_current = is_current and state == "active"
    secret_kind = is_secret_memory_kind(str(note.get("kind") or ""))
    current_artifact = note.get("current_artifact") or {}
    current_revision = current_artifact.get("revision") if isinstance(current_artifact, dict) else revision
    if outcome is not None and outcome.current_revision is not None:
        current_revision = outcome.current_revision

    history = ctx.get("history")
    if isinstance(history, dict) and history.get("loaded"):
        can_write = bool(history.get("can_write"))
    else:
        can_write = await _can_replace(request, api, scope, "atomic-memory", artifact_id)

    tags_result = await _read_tags(api, scope, artifact_id)
    if isinstance(tags_result, ReadError):
        if tags_result.status == 401:
            raise tags_result
        loaded = False
        tags: list[str] = []
        etag: str | None = None
        selected: bool | None = None
    else:
        tags, etag = tags_result
        loaded = True
        selected = has_startup_tag(tags)

    preserved = preserved_notes_params(
        request.query_params,
        scope=scope,
        artifact_id=artifact_id,
        revision=revision,
    )
    action_url = "/dashboard/notes/startup-selection?" + urlencode(list(preserved.items()))

    requested_result = request.query_params.get("startup_result")
    confirmed_result: str | None = None
    if is_active_current and loaded:
        if requested_result == "added" and selected is True:
            confirmed_result = "added"
        elif requested_result == "removed" and selected is False:
            confirmed_result = "removed"

    error_code = outcome.error_code if outcome is not None and not outcome.ok else None
    requires_reload = error_code in {"tag_conflict", "stale_revision", "inactive_memory"}

    can_edit = is_active_current and loaded and can_write and not requires_reload
    can_add = can_edit and selected is False and not secret_kind
    can_remove = can_edit and selected is True

    ctx["startup_selection"] = {
        "tag": BOOTSTRAP_CONTEXT_TAG,
        "loaded": loaded,
        "selected": selected,
        "tags": tags,
        "etag": etag,
        "is_current": is_current,
        "state": state,
        "is_active_current": is_active_current,
        "secret_kind": secret_kind,
        "can_write": can_write,
        "can_add": can_add,
        "can_remove": can_remove,
        "action_url": action_url,
        "preserved_params": preserved,
        "confirmed_result": confirmed_result,
        "error_code": error_code,
        "requires_reload": requires_reload,
        "current_revision": current_revision,
    }


async def _check_active_current_state(
    request: Request,
    api: DashboardAPI,
    submission: StartupSelectionSubmission,
) -> StartupSelectionOutcome | None:
    state_resp = await api.send("GET", _state_path(submission.scope, submission.artifact_id))
    if state_resp.status_code == 401:
        return StartupSelectionOutcome(status=401, login=True)
    if state_resp.status_code in {403, 404}:
        code = "forbidden" if state_resp.status_code == 403 else "not_found"
        return StartupSelectionOutcome(status=state_resp.status_code, error_code=code)
    if state_resp.status_code != 200:
        return StartupSelectionOutcome(status=503, error_code="write_failed")
    if not await _can_replace(request, api, submission.scope, "atomic-memory", submission.artifact_id):
        return StartupSelectionOutcome(status=403, error_code="forbidden")
    parsed = _parse_state_payload(state_resp)
    if parsed is None:
        return StartupSelectionOutcome(status=503, error_code="write_failed")
    current_state, rev = parsed
    if current_state != "active":
        return StartupSelectionOutcome(status=409, error_code="inactive_memory", current_revision=rev)
    if rev != submission.revision:
        return StartupSelectionOutcome(status=409, error_code="stale_revision", current_revision=rev)
    return None


async def _check_add_kind_allowed(
    api: DashboardAPI,
    submission: StartupSelectionSubmission,
    revision: int,
) -> StartupSelectionOutcome | None:
    try:
        current_record = await api.artifact_revision(
            submission.scope, "atomic-memory", submission.artifact_id, revision
        )
    except ReadError as error:
        if error.status == 401:
            return StartupSelectionOutcome(status=401, login=True)
        if error.status == 403:
            return StartupSelectionOutcome(status=403, error_code="forbidden")
        return StartupSelectionOutcome(status=error.status, error_code="write_failed")
    kind = str(current_record.get("content", {}).get("kind") or "")
    if is_secret_memory_kind(kind):
        return StartupSelectionOutcome(status=422, error_code="secret_kind_excluded")
    return None


async def _put_startup_tags(
    api: DashboardAPI,
    submission: StartupSelectionSubmission,
    next_tags: list[str],
) -> StartupSelectionOutcome | None:
    put_resp = await api.send(
        "PUT",
        _tags_path(submission.scope, submission.artifact_id),
        {"tags": next_tags},
        headers={"If-Match": submission.expected_etag},
    )
    if put_resp.status_code == 200:
        return None
    if put_resp.status_code == 401:
        return StartupSelectionOutcome(status=401, login=True)
    if put_resp.status_code == 403:
        return StartupSelectionOutcome(status=403, error_code="forbidden")
    if put_resp.status_code == 412:
        return StartupSelectionOutcome(status=412, error_code="tag_conflict")
    if put_resp.status_code == 422:
        code = "tag_limit_exceeded" if _is_tag_limit_rejection(put_resp) else "invalid_request"
        return StartupSelectionOutcome(status=422, error_code=code)
    return StartupSelectionOutcome(status=503, error_code="write_failed")


async def _verify_readback(
    api: DashboardAPI,
    submission: StartupSelectionSubmission,
    *,
    adding: bool,
    expected_ordinary: list[str],
) -> StartupSelectionOutcome:
    verify_tags = await _read_tags(api, submission.scope, submission.artifact_id)
    if isinstance(verify_tags, ReadError):
        if verify_tags.status == 401:
            return StartupSelectionOutcome(status=401, login=True)
        return StartupSelectionOutcome(status=503, error_code="readback_failed")
    verified_tags, _ = verify_tags

    verify_state_resp = await api.send("GET", _state_path(submission.scope, submission.artifact_id))
    if verify_state_resp.status_code == 401:
        return StartupSelectionOutcome(status=401, login=True)
    if verify_state_resp.status_code != 200:
        return StartupSelectionOutcome(status=503, error_code="readback_failed")
    parsed_state = _parse_state_payload(verify_state_resp)
    if parsed_state is None:
        return StartupSelectionOutcome(status=503, error_code="readback_failed")
    verified_state, verified_revision = parsed_state
    if (
        verified_state != "active"
        or verified_revision != submission.revision
        or has_startup_tag(verified_tags) != adding
        or ordinary_tags(verified_tags) != expected_ordinary
    ):
        return StartupSelectionOutcome(status=503, error_code="readback_failed", current_revision=verified_revision)
    return StartupSelectionOutcome(ok=True, status=200, result_code="added" if adding else "removed")


async def submit_startup_selection(
    request: Request,
    api: DashboardAPI,
    submission: StartupSelectionSubmission,
) -> StartupSelectionOutcome:
    """Validate eligibility, permissions, and ETag; update only ``bootstrap-context``; verify readback."""

    if (
        not submission.scope
        or not submission.artifact_id
        or submission.revision is None
        or submission.action not in VALID_ACTIONS
        or not submission.expected_etag
    ):
        return StartupSelectionOutcome(status=422, error_code="invalid_request")

    if failure := await _check_active_current_state(request, api, submission):
        return failure

    adding = submission.action == "add"
    if adding and (failure := await _check_add_kind_allowed(api, submission, submission.revision)):
        return failure

    current_tags_result = await _read_tags(api, submission.scope, submission.artifact_id)
    if isinstance(current_tags_result, ReadError):
        if current_tags_result.status == 401:
            return StartupSelectionOutcome(status=401, login=True)
        if current_tags_result.status == 403:
            return StartupSelectionOutcome(status=403, error_code="forbidden")
        return StartupSelectionOutcome(status=503, error_code="read_failed")

    current_tags, current_etag = current_tags_result
    if current_etag != submission.expected_etag:
        return StartupSelectionOutcome(status=412, error_code="tag_conflict")

    expected_ordinary = ordinary_tags(current_tags)
    next_tags = toggle_startup_tag(current_tags, add=adding)
    if failure := await _put_startup_tags(api, submission, next_tags):
        return failure

    return await _verify_readback(api, submission, adding=adding, expected_ordinary=expected_ordinary)
