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

"""Manage session startup context selection for active Atomic Memories in the Dashboard.

Selection uses the existing ``bootstrap-context`` tag and HTTP ``ETag`` / ``If-Match``
preconditions without creating new content revisions or enabling host opt-in settings.
"""

from __future__ import annotations

import json
import unicodedata
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from fastapi import Request

from powercontext.server.dashboard.api import DashboardAPI, ReadError, segment
from powercontext.server.dashboard.navigation import positive_revision
from powercontext.server.dashboard.revisions import _can_replace

BOOTSTRAP_TAG = "bootstrap-context"
BOOTSTRAP_ACTIONS = frozenset({"add", "remove"})
MAX_BODY_BYTES = 32 * 1024
_SECRET_MEMORY_KIND_MARKERS = (
    "secret",
    "credential",
    "password",
    "token",
    "apikey",
    "accesskey",
    "privatekey",
)
_PRESERVED_QUERY_KEYS = (
    "period",
    "note_state",
    "q",
    "mode",
    "notes_cursor",
    "notes_history",
    "notes_page",
)
_SEARCH_MODES = frozenset({"auto", "fts", "vector", "hybrid"})


def _valid_positive_page(raw: str) -> bool:
    return raw.isascii() and raw.isdecimal() and len(raw) <= 18 and int(raw) >= 1


def _valid_cursor_history(raw: str) -> bool:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return False
    return isinstance(parsed, list) and all(item is None or isinstance(item, str) for item in parsed)


def _tag_key(tag: str) -> str:
    return unicodedata.normalize("NFC", tag).casefold()


def is_bootstrap_tag(tag: str) -> bool:
    return _tag_key(tag) == BOOTSTRAP_TAG


def is_secret_memory_kind(kind: str) -> bool:
    compact = "".join(character for character in kind.casefold() if character.isalnum())
    return any(marker in compact for marker in _SECRET_MEMORY_KIND_MARKERS)


@dataclass(frozen=True)
class BootstrapSelectionSubmission:
    """Validated form submission for adding or removing the startup tag."""

    scope: str
    artifact_id: str
    revision: int
    action: str
    expected_etag: str
    preserved_params: dict[str, str]


@dataclass(frozen=True)
class BootstrapSelectionOutcome:
    """Result of processing a session startup selection update."""

    status: int
    action: str | None = None
    conflict: bool = False
    error: str | None = None
    login: bool = False


def _preserved_query_params(form: Any) -> dict[str, str]:
    preserved = {
        key: str(raw) for key in _PRESERVED_QUERY_KEYS if (raw := form.get(key)) is not None and str(raw) != ""
    }
    if preserved.get("period") not in {None, "today", "7d", "30d"}:
        preserved.pop("period", None)
    if preserved.get("note_state") not in {None, "active", "forgotten", "merged", "retired"}:
        preserved.pop("note_state", None)
    cleaned_query = preserved.get("q", "").strip()
    if not cleaned_query or len(cleaned_query) > 8192:
        preserved.pop("q", None)
        preserved.pop("mode", None)
        preserved.pop("notes_page", None)
        if "notes_history" in preserved and not _valid_cursor_history(preserved["notes_history"]):
            preserved.pop("notes_history", None)
        return preserved
    preserved["q"] = cleaned_query
    if preserved.get("mode") not in {None, *_SEARCH_MODES}:
        preserved.pop("mode", None)
    if "notes_page" in preserved and not _valid_positive_page(preserved["notes_page"]):
        preserved.pop("notes_page", None)
    preserved.pop("notes_cursor", None)
    preserved.pop("notes_history", None)
    return preserved


def parse_submission(form: Any) -> BootstrapSelectionSubmission:
    """Parse and bound the submitted form fields before any Server call."""

    scope = str(form.get("scope") or "").strip()
    artifact_id = str(form.get("artifact_id") or "").strip()
    if not scope or len(scope) > 256 or not artifact_id or len(artifact_id) > 128:
        raise ReadError(422, "invalid_request")
    revision = positive_revision(str(form.get("revision") or ""))
    action = str(form.get("action") or "").strip()
    expected_etag = str(form.get("expected_etag") or "").strip()
    return BootstrapSelectionSubmission(
        scope=scope,
        artifact_id=artifact_id,
        revision=revision,
        action=action,
        expected_etag=expected_etag,
        preserved_params=_preserved_query_params(form),
    )


def _tags_path(scope: str, artifact_id: str) -> str:
    return f"/v1/scopes/{segment(scope)}/artifacts/atomic-memory/{segment(artifact_id)}/tags"


async def read_memory_tags(api: DashboardAPI, scope: str, artifact_id: str) -> tuple[list[str], str]:
    """Read current tags and ETag for an Atomic Memory. Raises ReadError on failure."""

    response = await api.send("GET", _tags_path(scope, artifact_id))
    if response.status_code == 401:
        raise ReadError(401, "unauthorized", response.headers.get("X-PowerContext-Request-ID"))
    if response.status_code != 200:
        code = "service_unavailable"
        with suppress(ValueError, KeyError, TypeError):
            code = response.json()["error"]["code"]
        raise ReadError(response.status_code, code, response.headers.get("X-PowerContext-Request-ID"))
    request_id = response.headers.get("X-PowerContext-Request-ID")
    etag = (response.headers.get("etag") or "").strip()
    try:
        payload = response.json()
        raw_tags = payload["tags"]
    except (ValueError, KeyError, TypeError) as error:
        raise ReadError(503, "service_unavailable", request_id) from error
    if not isinstance(raw_tags, list) or not all(isinstance(tag, str) for tag in raw_tags) or not etag:
        raise ReadError(503, "service_unavailable", request_id)
    tags = [tag for tag in raw_tags if isinstance(tag, str)]
    return tags, etag


async def load_bootstrap_selection(api: DashboardAPI, request: Request, ctx: dict[str, Any]) -> None:
    """Populate startup context eligibility and tag state for the currently selected note."""

    note = ctx.get("selected_note")
    if not isinstance(note, dict) or not ctx.get("scope"):
        ctx["bootstrap_selection"] = None
        return
    scope = str(ctx["scope"])
    artifact_id = str(note["artifact"]["artifact_id"])
    revision = int(note["artifact"]["revision"])
    is_active = note.get("state") == "active"
    is_current = bool(note.get("is_current"))
    secret_kind = is_secret_memory_kind(str(note.get("kind") or ""))

    if not is_active:
        ctx["bootstrap_selection"] = {
            "eligible": False,
            "reason": "inactive",
            "state": note.get("state"),
            "is_current": is_current,
            "loaded": False,
            "selected": None,
            "tags": [],
            "tag_items": [],
            "ordinary_tags": [],
            "etag": "",
            "can_edit": False,
            "read_error": None,
            "secret_kind": secret_kind,
            "artifact_id": artifact_id,
            "revision": revision,
        }
        return

    if not is_current:
        ctx["bootstrap_selection"] = {
            "eligible": False,
            "reason": "historical",
            "state": note.get("state"),
            "is_current": False,
            "loaded": False,
            "selected": None,
            "tags": [],
            "tag_items": [],
            "ordinary_tags": [],
            "etag": "",
            "can_edit": False,
            "read_error": None,
            "secret_kind": secret_kind,
            "artifact_id": artifact_id,
            "revision": revision,
        }
        return

    try:
        tags, etag = await read_memory_tags(api, scope, artifact_id)
    except ReadError as error:
        if error.status == 401:
            raise
        ctx["bootstrap_selection"] = {
            "eligible": True,
            "reason": "read_failed",
            "state": "active",
            "is_current": True,
            "loaded": False,
            "selected": None,
            "tags": [],
            "tag_items": [],
            "ordinary_tags": [],
            "etag": "",
            "can_edit": False,
            "read_error": error,
            "secret_kind": secret_kind,
            "artifact_id": artifact_id,
            "revision": revision,
        }
        return

    selected = any(is_bootstrap_tag(tag) for tag in tags)
    ordinary_tags = [tag for tag in tags if not is_bootstrap_tag(tag)]
    tag_items = [{"label": tag, "is_startup": is_bootstrap_tag(tag)} for tag in tags]
    can_edit = await _can_replace(request, api, scope, "atomic-memory", artifact_id)
    ctx["bootstrap_selection"] = {
        "eligible": True,
        "reason": None,
        "state": "active",
        "is_current": True,
        "loaded": True,
        "selected": selected,
        "tags": tags,
        "tag_items": tag_items,
        "ordinary_tags": ordinary_tags,
        "etag": etag if can_edit else "",
        "can_edit": can_edit,
        "read_error": None,
        "secret_kind": secret_kind,
        "artifact_id": artifact_id,
        "revision": revision,
    }

    if ctx.get("bootstrap_feedback") is None:
        status_param = request.query_params.get("bootstrap_status")
        if status_param == "added" and selected:
            ctx["bootstrap_feedback"] = {"status": "added", "conflict": False, "error": None}
        elif status_param == "removed" and not selected:
            ctx["bootstrap_feedback"] = {"status": "removed", "conflict": False, "error": None}


def _updated_tags(current_tags: list[str], action: str) -> list[str]:
    if action == "add":
        if any(is_bootstrap_tag(tag) for tag in current_tags):
            return list(current_tags)
        return [*current_tags, BOOTSTRAP_TAG]
    return [tag for tag in current_tags if not is_bootstrap_tag(tag)]


def _map_write_error(response: Any) -> BootstrapSelectionOutcome:
    if response.status_code == 401:
        return BootstrapSelectionOutcome(status=401, login=True)
    if response.status_code == 403:
        return BootstrapSelectionOutcome(status=403, error="forbidden")
    if response.status_code == 412:
        return BootstrapSelectionOutcome(status=412, conflict=True)
    if response.status_code == 428:
        return BootstrapSelectionOutcome(status=428, error="missing_precondition")
    if response.status_code == 422:
        text = ""
        with suppress(ValueError, KeyError, TypeError, AttributeError):
            body = response.json()
            error_obj = body.get("error") if isinstance(body, dict) else None
            parts = [
                error_obj.get("message", "") if isinstance(error_obj, dict) else "",
                error_obj.get("details", "") if isinstance(error_obj, dict) else "",
                body.get("detail", "") if isinstance(body, dict) else "",
            ]
            text = " ".join(str(part) for part in parts if part)
        if "limit" in text.lower() or "too_long" in text.lower():
            return BootstrapSelectionOutcome(status=422, error="tag_limit")
        return BootstrapSelectionOutcome(status=422, error="invalid_request")
    return BootstrapSelectionOutcome(status=503, error="service_unavailable")


async def _check_active_current_target(
    api: DashboardAPI,
    submission: BootstrapSelectionSubmission,
) -> BootstrapSelectionOutcome | None:
    try:
        state = await api.read(
            f"/v1/scopes/{segment(submission.scope)}/artifacts/atomic-memory/{segment(submission.artifact_id)}/state"
        )
    except ReadError as error:
        if error.status == 401:
            return BootstrapSelectionOutcome(status=401, login=True)
        if error.status == 403:
            return BootstrapSelectionOutcome(status=403, error="forbidden")
        if error.status == 404:
            return BootstrapSelectionOutcome(status=404, error="not_found")
        return BootstrapSelectionOutcome(status=503, error="service_unavailable")

    if state.get("state") != "active":
        return BootstrapSelectionOutcome(status=409, error="not_active")
    current_artifact = state.get("artifact") or {}
    if current_artifact.get("revision") != submission.revision:
        return BootstrapSelectionOutcome(status=409, error="historical_revision")
    return None


async def _read_tags_for_write(
    api: DashboardAPI,
    submission: BootstrapSelectionSubmission,
) -> tuple[list[str], str] | BootstrapSelectionOutcome:
    try:
        return await read_memory_tags(api, submission.scope, submission.artifact_id)
    except ReadError as error:
        if error.status == 401:
            return BootstrapSelectionOutcome(status=401, login=True)
        if error.status == 403:
            return BootstrapSelectionOutcome(status=403, error="forbidden")
        return BootstrapSelectionOutcome(status=503, error="read_failed")


async def _verify_tags_after_write(
    api: DashboardAPI,
    submission: BootstrapSelectionSubmission,
) -> BootstrapSelectionOutcome:
    """Re-read tags after confirmation to verify the persisted state before reporting success."""

    try:
        verified_tags, _ = await read_memory_tags(api, submission.scope, submission.artifact_id)
    except ReadError as error:
        if error.status == 401:
            return BootstrapSelectionOutcome(status=401, login=True)
        return BootstrapSelectionOutcome(status=503, error="readback_failed")
    has_startup_tag = any(is_bootstrap_tag(tag) for tag in verified_tags)
    if has_startup_tag != (submission.action == "add"):
        return BootstrapSelectionOutcome(status=412, conflict=True)
    return BootstrapSelectionOutcome(
        status=200,
        action="added" if submission.action == "add" else "removed",
    )


async def submit_bootstrap_selection(
    request: Request,
    api: DashboardAPI,
    submission: BootstrapSelectionSubmission,
) -> BootstrapSelectionOutcome:
    """Validate eligibility, permissions, and ETag precondition, then update and verify tags."""

    if submission.action not in BOOTSTRAP_ACTIONS:
        return BootstrapSelectionOutcome(status=422, error="invalid_request")
    if not submission.expected_etag:
        return BootstrapSelectionOutcome(status=428, error="missing_precondition")

    if rejection := await _check_active_current_target(api, submission):
        return rejection
    if not await _can_replace(request, api, submission.scope, "atomic-memory", submission.artifact_id):
        return BootstrapSelectionOutcome(status=403, error="forbidden")

    current = await _read_tags_for_write(api, submission)
    if isinstance(current, BootstrapSelectionOutcome):
        return current
    current_tags, current_etag = current
    if current_etag != submission.expected_etag:
        return BootstrapSelectionOutcome(status=412, conflict=True)

    desired_tags = _updated_tags(current_tags, submission.action)
    response = await api.send(
        "PUT",
        _tags_path(submission.scope, submission.artifact_id),
        {"tags": desired_tags},
        headers={"If-Match": submission.expected_etag},
    )
    if response.status_code != 200:
        return _map_write_error(response)
    return await _verify_tags_after_write(api, submission)


def bootstrap_note_params(
    request: Request,
    ctx: dict[str, Any],
    submission: BootstrapSelectionSubmission,
    *,
    bootstrap_status: str | None = None,
) -> dict[str, Any]:
    """Build the canonical /dashboard/notes query parameters for this submission."""

    params: dict[str, Any] = {
        "scope": submission.scope,
        "period": submission.preserved_params.get("period") or ctx["period"],
        "artifact": submission.artifact_id,
        "revision": submission.revision,
    }
    for key in _PRESERVED_QUERY_KEYS:
        if key != "period" and key in submission.preserved_params:
            params[key] = submission.preserved_params[key]
    if bootstrap_status is not None:
        params["bootstrap_status"] = bootstrap_status
    if ctx["language"] != "zh" or request.query_params.get("lang"):
        params["lang"] = ctx["language"]
    return params


def bootstrap_note_url(
    request: Request,
    ctx: dict[str, Any],
    submission: BootstrapSelectionSubmission,
    *,
    bootstrap_status: str | None = None,
) -> str:
    """Build the canonical /dashboard/notes URL for redirecting or pushing history."""

    return "/dashboard/notes?" + urlencode(
        bootstrap_note_params(request, ctx, submission, bootstrap_status=bootstrap_status)
    )


def bootstrap_notes_request(
    request: Request,
    ctx: dict[str, Any],
    submission: BootstrapSelectionSubmission,
) -> Request:
    """Build a GET /dashboard/notes request carrying the submission's preserved query."""

    params = bootstrap_note_params(request, ctx, submission)
    scope = {
        **request.scope,
        "method": "GET",
        "path": "/dashboard/notes",
        "raw_path": b"/dashboard/notes",
        "query_string": urlencode(params).encode("utf-8"),
    }
    return Request(scope)
