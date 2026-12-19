#!/usr/bin/env python3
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

"""Resolve WorkBuddy identities through the PowerContext Scope service."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
from collections.abc import Mapping, Sequence
from http.client import HTTPException
from pathlib import Path
from time import monotonic
from typing import Any, Protocol
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from typing_extensions import override

_SCRIPTS_ROOT = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SCRIPTS_ROOT.parent
sys.path.insert(0, str(_PLUGIN_ROOT / "hooks"))
sys.path.insert(0, str(_PLUGIN_ROOT))

from git_worktree import (  # noqa: E402
    SHARED_WORKSPACE_INTEGRATION,
    workspace_identity,
    workspace_locations,
)
from workbuddy_settings import WorkBuddyPluginSettings  # noqa: E402

_MAX_RESPONSE_BYTES = 1_048_576
_READ_CHUNK_BYTES = 65_536
_REQUEST_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "User-Agent": "powercontext-workbuddy-plugin/0.1.0",
}


class ScopeBindingError(RuntimeError):
    """Raised when WorkBuddy cannot establish one current Scope."""


class ScopeBindingUnavailableError(ScopeBindingError):
    """Transport failure, timeout, or exhausted budget."""


class ScopeBindingRejectedError(ScopeBindingError):
    """The Server rejected the credential."""


class ScopeBindingStatusError(ScopeBindingError):
    """A non-successful HTTP status outside the fixed classifications, with the error code the Server sent."""

    def __init__(self, status: int, path: str, code: str | None = None) -> None:
        self.status = status
        self.path = path
        self.code = code
        super().__init__(f"PowerContext returned HTTP {status}")


class ScopeBindingSettings(Protocol):
    """Settings required by the dependency-free binding client."""

    server_url: str
    authorization: str | None
    scope_id: str | None
    request_timeout_seconds: float


class _Response(Protocol):
    def read(self, amount: int = -1, /) -> bytes: ...


class _RejectRedirects(HTTPRedirectHandler):
    @override
    def redirect_request(
        self,
        req: Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> Request | None:
        return None


_URL_OPENER = build_opener(_RejectRedirects)


def open_bounded(request: Request, *, timeout: float) -> Any:
    """Open one request under a hard wall-clock bound, response headers included.

    urllib applies its timeout to each individual socket read, so a server that
    trickles headers can outlive the caller's deadline. Running the open in a
    daemon worker and abandoning it on expiry keeps the status line inside its
    budget.
    """

    outcome: list[Any] = []

    def _open() -> None:
        try:
            outcome.append(_URL_OPENER.open(request, timeout=timeout))
        except BaseException as error:
            outcome.append(error)

    worker = threading.Thread(target=_open, name="powercontext-http", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError
    result = outcome[0] if outcome else TimeoutError()
    if isinstance(result, BaseException):
        raise result
    return result


def resolve_scope_id(
    cwd: str,
    *,
    session_id: str | None,
    settings: ScopeBindingSettings,
    deadline: float,
) -> str:
    """Resolve explicit, session, workspace, then server-default binding."""

    response = _request_json(
        "/v1/scope-bindings/resolve",
        {
            "explicit_scope_id": settings.scope_id,
            "binding_keys": binding_keys(cwd, session_id=session_id, deadline=deadline),
        },
        settings=settings,
        deadline=deadline,
    )
    scope_id = response.get("scope_id")
    if not isinstance(scope_id, str) or not scope_id.strip() or scope_id != scope_id.strip():
        raise ScopeBindingError
    return scope_id


def bind_scope(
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
        {"key": workspace_binding_key(cwd, deadline=deadline), "scope_id": scope_id},
        settings=settings,
        deadline=deadline,
        method="PUT",
    )
    resolved = response.get("scope_id")
    if not isinstance(resolved, str) or resolved != scope_id:
        raise ScopeBindingError
    return resolved


def clear_scope_binding(
    cwd: str,
    /,
    *,
    settings: ScopeBindingSettings,
    deadline: float,
) -> bool:
    """Remove the shared workspace binding and WorkBuddy's legacy workspace binding."""

    shared_root, host_path = workspace_locations(cwd, git_root=True, timeout=_git_timeout(deadline))[0]
    keys: list[dict[str, str]] = []
    shared_key = _shared_workspace_key(shared_root)
    if shared_key is not None:
        keys.append(shared_key)
    if host_path is not None:
        keys.append(_workspace_key(host_path))
    cleared_any = False
    for key in keys:
        response = _request_json(
            "/v1/scope-bindings/clear",
            {"key": key},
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
    cwd: str,
    *,
    session_id: str | None,
    settings: ScopeBindingSettings,
    deadline: float,
) -> dict[str, Any]:
    """Resolve the active Scope first, then optionally probe which candidate key matched under a separate budget."""

    if settings.scope_id is not None:
        scope_id = resolve_scope_id(cwd, session_id=session_id, settings=settings, deadline=deadline)
        return {
            "scope_id": scope_id,
            "source": "explicit",
            "matched_key": "explicit",
        }
    candidates = binding_keys(cwd, session_id=session_id, deadline=deadline)
    response = _request_json(
        "/v1/scope-bindings/resolve",
        {"explicit_scope_id": None, "binding_keys": candidates},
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


def binding_keys(cwd: str, *, session_id: str | None, deadline: float | None = None) -> list[dict[str, str]]:
    keys: list[dict[str, str]] = []
    if session_id is not None:
        keys.append(session_binding_key(session_id))
    for shared_root, host_path in workspace_locations(cwd, git_root=True, timeout=_git_timeout(deadline)):
        shared_key = _shared_workspace_key(shared_root)
        if shared_key is not None:
            keys.append(shared_key)
        if host_path is not None:
            keys.append(_workspace_key(host_path))
    return keys


def session_binding_key(session_id: str) -> dict[str, str]:
    value = session_id.strip()
    if not value or len(value) > 256:
        raise ScopeBindingError
    return {"integration": "workbuddy", "kind": "session", "external_id": value}


def workspace_binding_key(cwd: str, *, deadline: float | None = None) -> dict[str, str]:
    """Return the shared key of the workspace's own Git top level, the key that binding writes."""

    shared_root, _host_path = workspace_locations(cwd, git_root=True, timeout=_git_timeout(deadline))[0]
    key = _shared_workspace_key(shared_root)
    if key is None:
        raise ScopeBindingError
    return key


def _shared_workspace_key(path: str) -> dict[str, str] | None:
    identity = workspace_identity(path)
    if identity is None:
        return None
    return {"integration": SHARED_WORKSPACE_INTEGRATION, "kind": "workspace", "external_id": identity}


def _workspace_key(path: str) -> dict[str, str]:
    return {
        "integration": "workbuddy",
        "kind": "workspace",
        "external_id": hashlib.sha256(os.fsencode(Path(path).expanduser().resolve())).hexdigest(),
    }


def _git_timeout(deadline: float | None) -> float:
    return 2.0 if deadline is None else min(2.0, _remaining_time(deadline))


def _request_json(
    path: str,
    payload: Mapping[str, object],
    *,
    settings: ScopeBindingSettings,
    deadline: float,
    method: str = "POST",
) -> Mapping[str, object]:
    remaining = _remaining_time(deadline)
    headers = dict(_REQUEST_HEADERS)
    if settings.authorization is not None:
        headers["Authorization"] = settings.authorization
    request = Request(  # noqa: S310 - settings validates the configured transport.
        f"{settings.server_url}{path}",
        data=json.dumps(payload, separators=(",", ":")).encode(),
        headers=headers,
        method=method,
    )
    request_timeout = min(settings.request_timeout_seconds, remaining)
    request_deadline = min(deadline, monotonic() + request_timeout)
    try:
        with open_bounded(request, timeout=request_timeout) as response:
            if response.status < 200 or response.status >= 300:
                raise ScopeBindingStatusError(response.status, path)
            raw = _read_bounded(response, deadline=request_deadline)
    except HTTPError as error:
        if error.code == 401:
            raise ScopeBindingRejectedError from error
        if error.code == 503:
            raise ScopeBindingUnavailableError from error
        raise ScopeBindingStatusError(error.code, path, _read_error_code(error, deadline=request_deadline)) from error
    except (OSError, TimeoutError) as error:
        raise ScopeBindingUnavailableError from error
    try:
        value: Any = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ScopeBindingError from error
    if not isinstance(value, dict):
        raise ScopeBindingError
    return value


def _decode_error_code(raw: bytes) -> str | None:
    """Return the ``error.code`` of one error body, or None when the body carries no code."""

    try:
        body: Any = json.loads(raw)
    except (ValueError, RecursionError):
        # Besides JSONDecodeError, json raises ValueError for an over-long integer and RecursionError for deep nesting.
        return None
    detail = body.get("error") if isinstance(body, dict) else None
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) else None


def _read_error_code(error: HTTPError, *, deadline: float) -> str | None:
    try:
        raw = _read_bounded(error, deadline=deadline)
    except (OSError, HTTPException) as failure:
        # A stalled, reset, or truncated error body is a transport failure.
        raise ScopeBindingUnavailableError from failure
    return _decode_error_code(raw)


def _remaining_time(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise ScopeBindingUnavailableError
    return remaining


class _DeadlineSocket:
    """Enforce one absolute deadline on every response socket read.

    ``http.client`` can consume many socket reads inside a single ``read`` call
    while it parses chunk framing, so tightening the socket timeout once per
    bounded read cannot stop a server that trickles chunk extensions. Recomputing
    the timeout before every receive keeps the caller's absolute deadline,
    framing included.
    """

    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def _remaining_time(self) -> float:
        remaining = self._deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def recv(self, *args: Any) -> Any:
        self._sock.settimeout(self._remaining_time())
        return self._sock.recv(*args)

    def recv_into(self, *args: Any) -> Any:
        self._sock.settimeout(self._remaining_time())
        return self._sock.recv_into(*args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


def bind_response_deadline(response: object, deadline: float) -> None:
    """Keep every socket read of one open response inside the absolute deadline."""

    if isinstance(response, HTTPError):
        response = response.fp
    raw: Any = getattr(getattr(response, "fp", None), "raw", None)
    if raw is None:
        return
    sock = getattr(raw, "_sock", None)
    if sock is None or isinstance(sock, _DeadlineSocket) or not hasattr(sock, "recv_into"):
        return
    raw._sock = _DeadlineSocket(sock, deadline)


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
        chunk = response.read(_READ_CHUNK_BYTES)
        if not chunk:
            return b"".join(chunks)
        size += len(chunk)
        if size > _MAX_RESPONSE_BYTES:
            raise ScopeBindingError
        chunks.append(chunk)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--session-id")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--bind-scope", metavar="SCOPE_ID")
    action.add_argument("--clear-scope", action="store_true")
    action.add_argument("--diagnose", action="store_true")
    arguments = parser.parse_args(argv)
    settings = WorkBuddyPluginSettings.from_environment()
    deadline = monotonic() + settings.http_budget_seconds
    if arguments.bind_scope is not None:
        print(bind_scope(arguments.cwd, arguments.bind_scope, settings=settings, deadline=deadline))
        return 0
    if arguments.clear_scope:
        clear_scope_binding(arguments.cwd, settings=settings, deadline=deadline)
    if arguments.diagnose:
        print(
            json.dumps(
                diagnose_scope_binding(
                    arguments.cwd, session_id=arguments.session_id, settings=settings, deadline=deadline
                )
            )
        )
        return 0
    print(resolve_scope_id(arguments.cwd, session_id=arguments.session_id, settings=settings, deadline=deadline))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
