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

"""On-demand, single-target diagnostics for Desktop. No host output crosses IPC."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from http.client import HTTPException
from queue import Empty, Queue
from threading import Thread
from time import monotonic
from typing import Any
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from powercontext.cli.authorization import probe_mcp_access
from powercontext.cli.installation import SetupError
from powercontext.cli.minimax import MiniMaxInstaller, _verify_discovery
from powercontext.cli.system import _CODEX_REQUIRED_MCP_TOOLS, _NoDiagnosticRedirects, _probe_codex_mcp_status
from powercontext.ops.agent_files import user_home
from powercontext.ops.agents import Instance, revalidate_instance
from powercontext.ops.protocol import OpsError
from powercontext.transport import is_plaintext_non_loopback


def _bounded(probe: Callable[[], str], deadline: float, *, failed: str, timed_out: str) -> str:
    # Socket timeouts do not bound DNS resolution or a slow trickle. This
    # request owns one short-lived Ops process. Both HTTP calls share its budget.
    results: Queue[str] = Queue()

    def request() -> None:
        try:
            code = probe()
        except TimeoutError:
            code = timed_out
        except URLError as error:
            code = timed_out if isinstance(error.reason, TimeoutError) else failed
        except (OSError, HTTPException, ValueError, RecursionError):
            code = failed
        results.put(code)

    if monotonic() >= deadline:
        return timed_out
    Thread(target=request, daemon=True).start()
    try:
        return results.get(timeout=max(0.0, deadline - monotonic()))
    except Empty:
        return timed_out


def _liveness(endpoint: str) -> str:
    opener = build_opener(ProxyHandler({}), _NoDiagnosticRedirects())
    with opener.open(endpoint + "/health/live", timeout=7) as response:
        raw = response.read(65537)
        if response.status == 200 and len(raw) <= 65536:
            body = json.loads(raw)
            if isinstance(body, dict) and body.get("status") == "ok":
                return "server_live"
    return "server_unavailable"


def _access(target: Instance) -> str:
    def read_private() -> bytes:
        with user_home() as home, home.child(".codex") as root:
            if root.path != target.root:
                raise ValueError
            return root.read("powercontext/credentials.json", private=True)

    return probe_mcp_access(
        target.status["configured_endpoint"],
        authorization=target.authorization,
        read_codex_private=read_private if target.credential_file is not None else None,
        helper_url=target.helper_url,
    )


def _confirm(target: Instance) -> None:
    if revalidate_instance(target.status["host_id"], target.status["instance_ref"]) != target:
        raise OpsError("instance_changed")


def _native(target: Instance) -> tuple[str, int | None]:
    _confirm(target)
    if target.executable is None:
        raise OpsError("instance_changed")
    host = target.status["host_id"]
    endpoint = target.status["configured_endpoint"]
    try:
        if host == "minimax":
            installer = MiniMaxInstaller(
                minimax_data_dir=target.root, minimax_command=target.executable, read_only=True
            )
            result = installer._native_snapshot(node=target.node, revalidate=lambda: _confirm(target))
            _confirm(target)
            installer._verify_connections()
            _verify_discovery(result, installer.plugin)
            return "snapshot_verified", None

        status = _probe_codex_mcp_status(
            executable=str(target.executable),
            node=target.node,
            mcp_url=endpoint + "/mcp/",
            plugin_version=target.status["plugin_version"],
            credential_file=target.credential_file,
            authorization=target.authorization,
        )
        tools = status.get("tools")
        if isinstance(tools, dict) and _CODEX_REQUIRED_MCP_TOOLS.issubset(tools):
            return "tools_discovered", len(tools)
    except OpsError:
        raise
    except TimeoutError:
        return "native_timeout", None
    except (SetupError, OSError, ValueError, sqlite3.Error, RecursionError):
        pass
    return "native_failed", None


def _configured(status: dict[str, Any]) -> bool:
    endpoint = status["configured_endpoint"]
    return (
        bool(endpoint)
        and (not is_plaintext_non_loopback(endpoint) or status["allow_insecure_http"])
        and (status["integration_status"] == "configured" or status["plugin_enabled"] is False)
    )


def verify(request: dict[str, Any]) -> dict[str, Any]:
    host, ref = request["host_id"], request["instance_ref"]
    target = revalidate_instance(host, ref)
    status = target.status
    endpoint = status["configured_endpoint"]
    # The directory can survive a service switch. Compare the discovery binding
    # before either probe and use only the locally rediscovered service base.
    if hashlib.sha256((endpoint or "").encode()).hexdigest() != request["endpoint_digest"]:
        raise OpsError("instance_changed")
    checks: list[dict[str, Any]] = []

    def check(name: str, code: str, *, ok: bool = True, count: int | None = None) -> None:
        item: dict[str, Any] = {"id": name, "code": code, "status": "ok" if ok else "failed"}
        if count is not None:
            item["count"] = count
        checks.append(item)

    check("host_binary", "host_found")
    check("plugin", "plugin_installed")
    if status["plugin_enabled"] is not None:
        enabled = status["plugin_enabled"]
        check("plugin_enabled", "plugin_enabled" if enabled else "plugin_disabled", ok=enabled)
    configured = _configured(status)
    check("mcp_configuration", "mcp_configured" if configured else "invalid_configuration", ok=configured)
    credential = status["credential_status"]
    if credential in {"url_mismatch", "unsafe_permissions", "invalid"}:
        check("authorization", credential, ok=False)
    else:
        check("authorization", "credential_configured" if credential == "configured" else "no_credential")

    if all(item["status"] == "ok" for item in checks):
        if request["options"]["probe_native_mcp"]:
            code, count = _native(target)
            check(
                "mcp_tools" if host == "codex" else "native_snapshot",
                code,
                ok=code in {"tools_discovered", "snapshot_verified"},
                count=count,
            )
        if request["options"]["probe_server"]:
            _confirm(target)
            deadline = monotonic() + 8
            code = _bounded(
                lambda: _liveness(endpoint), deadline, failed="server_unavailable", timed_out="server_timeout"
            )
            check("server_liveness", code, ok=code == "server_live")
            if code == "server_live":
                _confirm(target)
                access = _bounded(
                    lambda: _access(target), deadline, failed="mcp_unverified", timed_out="mcp_unverified"
                )
                check("mcp_access", access, ok=access in {"mcp_authorized", "mcp_anonymous"})

    _confirm(target)
    failures = [item["code"] for item in checks if item["status"] == "failed"]
    return {
        "protocol_version": 2,
        "request_id": request["request_id"],
        "type": "result",
        "outcome": "succeeded",
        "host_id": host,
        "instance_ref": ref,
        "host_version": status["host_version"],
        "plugin_version": status["plugin_version"],
        "verification_status": "failed" if failures else "verified",
        "checks": checks,
        "diagnostic_code": failures[-1] if failures else None,
        "repairable": False,
        "repair_codes": [],
    }
