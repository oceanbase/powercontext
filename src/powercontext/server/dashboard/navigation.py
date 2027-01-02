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

"""Validate local reading destinations independently of record selection."""

import json
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import Request

from powercontext.server.dashboard.errors import ReadError

COMMON = {"scope", "period", "lang", "theme"}
HISTORY = {"view", "profile_cursor", "profile_history"}
COLLECTION = {"cursor", "handoff_history"}
METHODS = {"kind", "q", "experience_page", "skill_page"}
NOTES = {"q", "mode", "note_state", "notes_page", "notes_cursor", "notes_history", "compare", "notes_revision_cursor"}
NOTES_STARTUP_PATH = "/dashboard/notes/startup"
NOTES_STARTUP_PAGE_PATH = "/dashboard/notes/startup-page"
# A 2,000-character query can expand to 24 KiB when percent encoded.
METHODS_RETURN_MAX = 32 * 1024
READING_RETURN_MAX = 16 * 1024
# One percent-encoded Notes destination plus bounded identity/presentation fields.
STARTUP_PAGE_RETURN_MAX = 3 * READING_RETURN_MAX + 4096


def positive_revision(raw: str | None) -> int:
    if raw is None or not raw.isascii() or not raw.isdecimal() or len(raw) > 18 or int(raw) < 1:
        raise ReadError(422, "invalid_request")
    return int(raw)


def _has_controls(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _parameters(
    raw: str, maximum: int, *, backslash_values: frozenset[str] = frozenset()
) -> tuple[str, dict[str, str]]:
    if len(raw.encode()) > maximum or _has_controls(raw):
        raise ValueError
    url = urlsplit(raw)
    if url.scheme or url.netloc or url.fragment or not url.path.startswith("/dashboard/") or "\\" in url.path:
        raise ValueError
    # A full Notes return can carry every allowed search, filter and paging field plus return_to.
    pairs = parse_qsl(url.query, keep_blank_values=True, max_num_fields=16, errors="strict")
    params = dict(pairs)
    if len(params) != len(pairs) or any(
        _has_controls(value) or ("\\" in value and key not in backslash_values) for key, value in params.items()
    ):
        raise ValueError
    scope = params.get("scope", "")
    if not scope.strip() or len(scope) > 256:
        raise ValueError
    if (
        params.get("lang", "zh") not in {"zh", "en"}
        or params.get("period", "7d") not in {"today", "7d", "30d"}
        or params.get("theme", "light") not in {"light", "dark"}
    ):
        raise ValueError
    return url.path, params


def _validate_history(params: dict[str, str]) -> None:
    for key in ("cursor", "profile_cursor"):
        if key in params and not 1 <= len(params[key]) <= 4096:
            raise ValueError
    for key in ("handoff_history", "profile_history"):
        if key not in params:
            continue
        history = json.loads(params[key])
        if not isinstance(history, list) or any(
            item is not None and (not isinstance(item, str) or not 1 <= len(item) <= 4096 or _has_controls(item))
            for item in history
        ):
            raise ValueError


def _validate_methods(params: dict[str, str]) -> None:
    if params.get("kind", "experience") not in {"experience", "skill"}:
        raise ValueError
    for key in ("experience_page", "skill_page"):
        if key in params and (not params[key].isascii() or not params[key].isdecimal() or int(params[key]) < 1):
            raise ValueError


def collection_return(raw: str | None, scope: str, *, page: str | None = None) -> str | None:
    if not raw:
        return None
    try:
        if page == "methods":
            path, params = _parameters(raw, METHODS_RETURN_MAX, backslash_values=frozenset({"q"}))
        else:
            path, params = _parameters(raw, 8192)
        if params["scope"] != scope or (page and path != f"/dashboard/{page}"):
            return None
        if page == "methods":
            if params.keys() - (COMMON | METHODS):
                return None
            _validate_methods(params)
        else:
            allowed = COMMON | COLLECTION if path == "/dashboard/handoff" else COMMON | HISTORY
            if path not in {"/dashboard/handoff", "/dashboard/profile"} or params.keys() - allowed:
                return None
            if path == "/dashboard/profile" and params.get("view") != "history":
                return None
            _validate_history(params)
    except (ValueError, UnicodeError):
        return None
    return path + "?" + urlencode(params)


def with_language(destination: str, language: str) -> str:
    """Apply the current interface language to a validated return destination."""

    url = urlsplit(destination)
    params = dict(parse_qsl(url.query, keep_blank_values=True))
    params["lang"] = language
    return url.path + "?" + urlencode(params)


def _validate_record(params: dict[str, str]) -> None:
    artifact = params.get("artifact", "")
    if not 1 <= len(artifact) <= 128 or any(not 33 <= ord(char) <= 126 for char in artifact):
        raise ValueError
    positive_revision(params.get("revision"))


def _validate_notes(params: dict[str, str]) -> None:
    if len(params.get("q", "")) > 8192 or params.get("mode", "auto") not in {
        "auto",
        "fts",
        "vector",
        "hybrid",
    }:
        raise ValueError
    if params.get("note_state", "active") not in {"active", "forgotten", "merged", "retired"}:
        raise ValueError
    for key in ("notes_page", "compare"):
        if key in params:
            positive_revision(params[key])
    for key in ("notes_cursor", "notes_revision_cursor"):
        if key in params and not 1 <= len(params[key]) <= 4096:
            raise ValueError
    if "notes_history" in params:
        history = json.loads(params["notes_history"])
        if (
            not isinstance(history, list)
            or len(history) > 200
            or any(item is not None and (not isinstance(item, str) or len(item) > 4096) for item in history)
        ):
            raise ValueError
    if "artifact" in params or "revision" in params:
        _validate_record(params)


def _notes_return_parts(raw: str | None, *, scope: str) -> tuple[str, dict[str, str]] | None:
    if not raw:
        return None
    try:
        path, params = _parameters(raw, READING_RETURN_MAX, backslash_values=frozenset({"q"}))
        if path != "/dashboard/notes":
            return None
        allowed = COMMON | NOTES | {"artifact", "revision", "return_to"}
        if params.get("scope") != scope or params.keys() - allowed:
            return None
        _validate_notes(params)
        if "revision" in params:
            positive_revision(params["revision"])
        if "return_to" in params:
            destination = collection_return(params.pop("return_to"), params["scope"], page="handoff")
            if destination:
                params["return_to"] = destination
            else:
                params.pop("return_to", None)
    except (ValueError, UnicodeError, ReadError):
        return None
    if len((path + "?" + urlencode(params)).encode()) > READING_RETURN_MAX:
        return None
    return path, params


def notes_browsing_return(raw: str | None, *, scope: str) -> str | None:
    """Keep a validated same-scope Notes destination, including list and search state."""

    parts = _notes_return_parts(raw, scope=scope)
    if parts is None:
        return None
    path, params = parts
    return path + "?" + urlencode(params)


def retarget_notes_return(raw: str | None, *, scope: str, artifact: str, revision: int) -> str | None:
    """Retarget a validated Notes browsing destination while preserving search and filters."""

    parts = _notes_return_parts(raw, scope=scope)
    if parts is None:
        return None
    path, params = parts
    params["artifact"] = artifact
    params["revision"] = str(revision)
    params.pop("compare", None)
    params.pop("notes_revision_cursor", None)
    try:
        _validate_record(params)
    except ValueError:
        return None
    return path + "?" + urlencode(params)


def _reading_fields(path: str, params: dict[str, str]) -> set[str]:
    if path == "/dashboard/profile":
        allowed = HISTORY
        if "view" in params and (params["view"] != "history" or "revision" in params):
            raise ValueError
        _validate_history(params)
    elif path == "/dashboard/notes":
        allowed = NOTES | {"artifact"}
        _validate_notes(params)
    else:
        allowed = {"artifact"}
        _validate_record(params)
    return allowed


def _validate_startup_page(params: dict[str, str]) -> None:
    allowed = COMMON | {"artifact", "revision", "return_to"}
    if params.keys() - allowed:
        raise ValueError
    _validate_record(params)
    if "return_to" in params:
        destination = notes_browsing_return(params["return_to"], scope=params["scope"])
        if destination is None:
            params.pop("return_to", None)
        else:
            params["return_to"] = destination


def _normalize_reading_return_to(path: str, params: dict[str, str]) -> None:
    if "return_to" not in params:
        return
    destination = collection_return(
        params.pop("return_to"), params["scope"], page="profile" if path.endswith("profile") else "handoff"
    )
    if destination:
        params["return_to"] = destination


def reading_return(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        maximum = STARTUP_PAGE_RETURN_MAX if urlsplit(raw).path == NOTES_STARTUP_PAGE_PATH else READING_RETURN_MAX
        path, params = _parameters(raw, maximum, backslash_values=frozenset({"q"}))
        if path == "/dashboard/home":
            if params.keys() - COMMON:
                return None
            return path + "?" + urlencode(params)
        if path == NOTES_STARTUP_PAGE_PATH:
            _validate_startup_page(params)
            return path + "?" + urlencode(params)
        if path not in {"/dashboard/profile", "/dashboard/handoff-detail", "/dashboard/notes"}:
            return None
        allowed = COMMON | {"revision", "return_to"}
        allowed |= _reading_fields(path, params)
        if "revision" in params:
            positive_revision(params["revision"])
        if params.keys() - allowed:
            return None
        _normalize_reading_return_to(path, params)
    except (ValueError, UnicodeError, ReadError):
        return None
    destination = path + "?" + urlencode(params)
    return destination if len(destination.encode()) <= READING_RETURN_MAX else None


def request_reading_return(request: Request) -> str | None:
    pairs = request.query_params.multi_items()
    if len(pairs) != len(dict(pairs)):
        return None
    path = request.url.path
    if path.startswith("/dashboard/evidence/"):
        # Evidence is loaded in a modal, but authentication recovery must return
        # to the exact record whose source was requested.  The evidence URL
        # carries the record identity and origin; keep only fields accepted by
        # the corresponding reading route before applying its normal validation.
        query = dict(pairs)
        origin = query.get("origin")
        if origin == "profile":
            try:
                positive_revision(query.get("revision"))
            except ReadError:
                return None
            path = "/dashboard/profile"
            keys = ("scope", "period", "lang", "theme", "revision", "return_to")
        elif origin in {"handoff-detail", "notes"}:
            path = f"/dashboard/{origin}"
            keys = ("scope", "period", "lang", "theme", "artifact", "revision", "return_to")
        else:
            return None
        return reading_return(path + "?" + urlencode({key: query[key] for key in keys if key in query}))
    if path == "/dashboard/handoff-download":
        path = "/dashboard/handoff-detail"
    if path == "/dashboard/notes":
        keys = COMMON | NOTES | {"artifact", "revision", "return_to"}
        return reading_return(
            path + "?" + urlencode({key: request.query_params[key] for key in keys if key in request.query_params})
        )
    if path == NOTES_STARTUP_PAGE_PATH:
        keys = COMMON | {"artifact", "revision", "return_to"}
        return reading_return(
            path + "?" + urlencode({key: request.query_params[key] for key in keys if key in request.query_params})
        )
    return reading_return(path + "?" + str(request.query_params))


def directory_context(request: Request, scope: str, page: str, language: str) -> str | None:
    allowed = COLLECTION if page == "handoff" else HISTORY
    params = {key: value for key, value in request.query_params.items() if key in allowed | {"period"}}
    params.update(scope=scope, lang=language)
    return collection_return(f"/dashboard/{page}?{urlencode(params)}", scope, page=page)
