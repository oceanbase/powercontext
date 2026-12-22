# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Generated from src/powercontext_integration_lifecycle/scope_binding.py; do not edit.
# Edit the source and run `make integration-lifecycle` instead.

"""Resolve a host's sessions and workspaces to Scopes, and bind them, through the PowerContext Scope service."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path
from time import monotonic, sleep
from typing import Any, Protocol
from urllib.error import HTTPError
from urllib.request import Request

from .git_worktree import (
    SHARED_WORKSPACE_INTEGRATION,
    workspace_identity,
    workspace_locations,
)
from .host_profile import HostProfile
from .scope_binding_errors import (
    ScopeBindingError,
    ScopeBindingRejectedError,
    ScopeBindingResponseError,
    ScopeBindingStatusError,
    ScopeBindingUnavailableError,
)
from .transport import bind_response_deadline, complete_body, open_bounded

_MAX_RESPONSE_BYTES = 1_048_576


@dataclass(frozen=True)
class ScopeBindingSettings:
    """The host settings that the Scope requests use, as plain values.

    ``scope_id`` is the Scope that the settings name explicitly, if any.
    """

    server_url: str
    authorization: str | None = field(repr=False)
    scope_id: str | None
    request_timeout_seconds: float


class _IncompleteErrorResponse(ScopeBindingUnavailableError):
    """The body failed in transit. Keep the HTTP status for retry decisions only."""

    def __init__(self, response_status: int) -> None:
        super().__init__()
        self.response_status = response_status


class _Response(Protocol):
    def read(self, amount: int = -1, /) -> bytes: ...


def resolve_scope_id(
    host: HostProfile,
    cwd: str,
    *,
    session_id: str | None,
    settings: ScopeBindingSettings,
    deadline: float,
    persist_session: bool = False,
    retry_transient: bool = False,
) -> str:
    """Resolve explicit, session, workspace, then server-default binding.

    With ``persist_session``, pin an implicit selection when the caller can manage the binding.
    With ``retry_transient``, retry the lookup once on a transport failure or HTTP 502, 503 or 504.
    """

    payload = {
        "explicit_scope_id": settings.scope_id,
        "binding_keys": binding_keys(host, cwd, session_id=session_id, deadline=deadline),
    }

    def lookup() -> Mapping[str, object]:
        return _request_json("/v1/scope-bindings/resolve", payload, host=host, settings=settings, deadline=deadline)

    try:
        response = lookup()
    except (ScopeBindingUnavailableError, ScopeBindingStatusError) as error:
        # Only repeat the read, with the original keys and deadline. Never replay the Session binding below.
        status = error.response_status if isinstance(error, _IncompleteErrorResponse) else error.status
        if not retry_transient or status not in {None, 502, 503, 504}:
            raise
        backoff = 0.3
        min_retry_budget = 0.5
        if deadline - monotonic() <= backoff + min_retry_budget:
            raise
        sleep(backoff)
        # Scheduling delays can consume the time reserved for the lookup.
        if deadline - monotonic() <= min_retry_budget:
            raise
        response = lookup()

    scope_id = response.get("scope_id")
    if not isinstance(scope_id, str) or not scope_id.strip() or scope_id != scope_id.strip():
        raise ScopeBindingResponseError
    if persist_session and session_id is not None and settings.scope_id is None:
        try:
            _request_json(
                "/v1/scope-bindings",
                {"key": session_binding_key(host, session_id), "scope_id": scope_id},
                host=host,
                settings=settings,
                deadline=deadline,
                method="PUT",
            )
        except ScopeBindingStatusError as error:
            # A readable Scope remains usable even when the host cannot pin the session.
            if error.status != 403 or error.code != "forbidden":
                raise
    return scope_id


def bind_scope(
    host: HostProfile,
    cwd: str,
    scope_id: str,
    /,
    *,
    settings: ScopeBindingSettings,
    deadline: float,
) -> str:
    """Persist the workspace identity to one server-owned Scope."""

    response = _request_json(
        "/v1/scope-bindings",
        {"key": workspace_binding_key(host, cwd, deadline=deadline), "scope_id": scope_id},
        host=host,
        settings=settings,
        deadline=deadline,
        method="PUT",
    )
    resolved = response.get("scope_id")
    if not isinstance(resolved, str) or resolved != scope_id:
        raise ScopeBindingError
    return resolved


def clear_scope_binding(
    host: HostProfile,
    cwd: str,
    /,
    *,
    settings: ScopeBindingSettings,
    deadline: float,
) -> bool:
    """Remove the shared workspace binding and, when enabled, this host's legacy workspace binding."""

    shared_root, host_path = workspace_locations(cwd, git_root=True, timeout=_git_timeout(deadline))[0]
    keys: list[dict[str, str]] = []
    shared_key = shared_workspace_key(shared_root)
    if shared_key is not None:
        keys.append(shared_key)
    if host.legacy_workspace_binding and host_path is not None:
        keys.append(_workspace_key(host, host_path))
    cleared_any = False
    for key in keys:
        response = _request_json(
            "/v1/scope-bindings/clear",
            {"key": key},
            host=host,
            settings=settings,
            deadline=deadline,
        )
        cleared = response.get("cleared")
        if not isinstance(cleared, bool):
            raise ScopeBindingError
        cleared_any = cleared_any or cleared
    return cleared_any


_DIAGNOSE_KEY_PROBE_BUDGET_SECONDS = 1.5


def diagnose_scope_binding(
    host: HostProfile,
    cwd: str,
    *,
    session_id: str | None,
    settings: ScopeBindingSettings,
    deadline: float,
) -> dict[str, Any]:
    """Resolve the active Scope first, then optionally probe which candidate key matched under a separate budget."""

    if settings.scope_id is not None:
        scope_id = resolve_scope_id(host, cwd, session_id=session_id, settings=settings, deadline=deadline)
        return {
            "scope_id": scope_id,
            "source": "explicit",
            "matched_key": "explicit",
        }
    candidates = binding_keys(host, cwd, session_id=session_id, deadline=deadline)
    response = _request_json(
        "/v1/scope-bindings/resolve",
        {"explicit_scope_id": None, "binding_keys": candidates},
        host=host,
        settings=settings,
        deadline=deadline,
    )
    scope_id = response.get("scope_id")
    if not isinstance(scope_id, str) or not scope_id.strip() or scope_id != scope_id.strip():
        raise ScopeBindingError

    probe_deadline = monotonic() + min(settings.request_timeout_seconds, _DIAGNOSE_KEY_PROBE_BUDGET_SECONDS)
    for key in candidates:
        try:
            probe = _request_json(
                "/v1/scope-bindings/resolve",
                {"explicit_scope_id": None, "binding_keys": [key], "allow_default": False},
                host=host,
                settings=settings,
                deadline=probe_deadline,
            )
        except ScopeBindingStatusError as error:
            if error.status == 404 and error.code == "scope_not_found":
                continue
            return {"scope_id": scope_id, "source": "unknown"}
        except ScopeBindingError:
            return {"scope_id": scope_id, "source": "unknown"}
        probed_scope = probe.get("scope_id")
        if isinstance(probed_scope, str) and probed_scope.strip() and probed_scope == probed_scope.strip():
            return {
                "scope_id": scope_id,
                "source": "binding",
                "matched_key": f"{key['integration']}:{key['kind']}:{key['external_id']}",
            }
    return {
        "scope_id": scope_id,
        "source": "default",
        "matched_key": "default",
    }


def binding_keys(
    host: HostProfile,
    cwd: str,
    *,
    session_id: str | None,
    deadline: float | None = None,
) -> list[dict[str, str]]:
    """Return the keys that resolution tries in order.

    At each checkout level (the current checkout first, then a linked worktree's main checkout), the shared workspace
    key precedes this host's legacy workspace key.
    """

    keys: list[dict[str, str]] = []
    if session_id is not None:
        keys.append(session_binding_key(host, session_id))
    for shared_root, host_path in workspace_locations(cwd, git_root=True, timeout=_git_timeout(deadline)):
        shared_key = shared_workspace_key(shared_root)
        if shared_key is not None:
            keys.append(shared_key)
        if host.legacy_workspace_binding and host_path is not None:
            keys.append(_workspace_key(host, host_path))
    return keys


def session_binding_key(host: HostProfile, session_id: str) -> dict[str, str]:
    value = session_id.strip()
    if not value or len(value) > 256:
        raise ScopeBindingError
    return {"integration": host.integration, "kind": "session", "external_id": value}


def workspace_binding_key(host: HostProfile, cwd: str, *, deadline: float | None = None) -> dict[str, str]:
    """Return the shared key of the workspace's own Git top level, the key that binding writes."""

    del host
    shared_root, _host_path = workspace_locations(cwd, git_root=True, timeout=_git_timeout(deadline))[0]
    key = shared_workspace_key(shared_root)
    if key is None:
        raise ScopeBindingError
    return key


def shared_workspace_key(path: str) -> dict[str, str] | None:
    identity = workspace_identity(path)
    if identity is None:
        return None
    return {"integration": SHARED_WORKSPACE_INTEGRATION, "kind": "workspace", "external_id": identity}


def _workspace_key(host: HostProfile, path: str) -> dict[str, str]:
    external_id = sha256(os.fsencode(Path(path).expanduser().resolve())).hexdigest()
    return {"integration": host.integration, "kind": "workspace", "external_id": external_id}


def _request_json(
    path: str,
    payload: Mapping[str, object],
    *,
    host: HostProfile,
    settings: ScopeBindingSettings,
    deadline: float,
    method: str = "POST",
) -> Mapping[str, object]:
    remaining = _remaining_time(deadline)
    request_deadline = min(deadline, monotonic() + settings.request_timeout_seconds)
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": host.user_agent}
    if settings.authorization is not None:
        headers["Authorization"] = settings.authorization
    request = Request(  # noqa: S310 - the host's settings validate the configured transport.
        f"{settings.server_url}{path}",
        data=json.dumps(payload, separators=(",", ":")).encode(),
        headers=headers,
        method=method,
    )
    try:
        with open_bounded(request, timeout=min(settings.request_timeout_seconds, remaining)) as response:
            if response.status < 200 or response.status >= 300:
                raise ScopeBindingStatusError(response.status, path)
            raw = _read_bounded(response, deadline=request_deadline)
    except HTTPError as error:
        if error.code == 401:
            raise ScopeBindingRejectedError from error
        if error.code == 503:
            raise ScopeBindingUnavailableError(503) from error
        try:
            code = read_error_code(error, deadline=request_deadline)
        except ScopeBindingUnavailableError as failure:
            # A truncated error body must not turn a known 4xx into a retryable connection failure.
            raise _IncompleteErrorResponse(error.code) from failure
        raise ScopeBindingStatusError(error.code, path, code) from error
    except (OSError, TimeoutError, HTTPException) as error:
        # http.client reports a truncated or malformed response as HTTPException, not OSError.
        raise ScopeBindingUnavailableError from error
    try:
        value: Any = json.loads(raw)
    except (ValueError, RecursionError) as error:
        # Besides JSONDecodeError, json raises ValueError for an over-long integer and RecursionError for deep nesting.
        raise ScopeBindingResponseError from error
    if not isinstance(value, dict):
        raise ScopeBindingResponseError
    return value


def read_error_code(error: HTTPError, *, deadline: float) -> str | None:
    """Return the code of one error body, failing the request when the body exceeds the size bound or breaks off."""

    try:
        raw = _read_bounded(error, deadline=deadline)
    except (OSError, HTTPException) as failure:
        # A stalled, reset, or truncated body is a transport failure, as it is for a successful response.
        raise ScopeBindingUnavailableError from failure
    try:
        body: Any = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    detail = body.get("error") if isinstance(body, dict) else None
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) else None


def _remaining_time(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise ScopeBindingUnavailableError from TimeoutError
    return remaining


def _set_response_timeout(response: object, timeout: float) -> None:
    """Tighten urllib's socket timeout before each bounded read."""

    raw = getattr(getattr(response, "fp", None), "raw", None)
    sock = getattr(raw, "_sock", None)
    settimeout = getattr(sock, "settimeout", None)
    if settimeout is not None:
        settimeout(timeout)


def _read_bounded(response: _Response, *, deadline: float) -> bytes:
    bind_response_deadline(response, deadline)
    chunks: list[bytes] = []
    size = 0
    while True:
        _set_response_timeout(response, _remaining_time(deadline))
        chunk = response.read(min(65_536, _MAX_RESPONSE_BYTES + 1 - size))
        if not chunk:
            return complete_body(response, b"".join(chunks))
        size += len(chunk)
        if size > _MAX_RESPONSE_BYTES:
            raise ScopeBindingResponseError
        chunks.append(chunk)


def _git_timeout(deadline: float | None) -> float:
    return 2.0 if deadline is None else min(2.0, _remaining_time(deadline))
