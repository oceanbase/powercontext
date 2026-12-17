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
from http.client import HTTPException
from queue import Empty, Queue
from threading import Thread
from typing import Any
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from powercontext.cli.installation import SetupError
from powercontext.cli.minimax import MiniMaxInstaller, _verify_discovery
from powercontext.cli.system import _CODEX_REQUIRED_MCP_TOOLS, _NoDiagnosticRedirects, _probe_codex_mcp_status
from powercontext.ops.agents import Instance, revalidate_instance
from powercontext.ops.protocol import OpsError
from powercontext.transport import is_plaintext_non_loopback


def _liveness(endpoint: str) -> str:
    # Socket timeouts do not bound DNS resolution or a slow trickle. This
    # request owns one short-lived Ops process, so cap the wall time as well.
    results: Queue[str] = Queue()

    def request() -> None:
        code = "server_unavailable"
        try:
            opener = build_opener(ProxyHandler({}), _NoDiagnosticRedirects())
            with opener.open(endpoint + "/health/live", timeout=7) as response:
                raw = response.read(65537)
                if response.status == 200 and len(raw) <= 65536:
                    body = json.loads(raw)
                    if isinstance(body, dict) and body.get("status") == "ok":
                        code = "server_live"
        except TimeoutError:
            code = "server_timeout"
        except URLError as error:
            if isinstance(error.reason, TimeoutError):
                code = "server_timeout"
        except (OSError, HTTPException, ValueError, RecursionError):
            pass
        finally:
            results.put(code)

    Thread(target=request, daemon=True).start()
    try:
        return results.get(timeout=8)
    except Empty:
        return "server_timeout"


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
            result = installer._native_snapshot(revalidate=lambda: _confirm(target))
            _confirm(target)
            installer._verify_connections()
            _verify_discovery(result, installer.plugin)
            return "snapshot_verified", None

        credential = target.root / "powercontext/credentials.json"
        status = _probe_codex_mcp_status(
            executable=str(target.executable),
            mcp_url=endpoint + "/mcp/",
            plugin_version=target.status["plugin_version"],
            credential_file=credential if target.status["credential_status"] == "configured" else None,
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
    configured = bool(endpoint) and not (is_plaintext_non_loopback(endpoint) and not status["allow_insecure_http"])
    if status["integration_status"] != "configured" and status["plugin_enabled"] is not False:
        configured = False
    check("mcp_configuration", "mcp_configured" if configured else "invalid_configuration", ok=configured)
    credential = status["credential_status"]
    if credential in {"url_mismatch", "unsafe_permissions", "invalid"}:
        check("authorization", credential, ok=False)
    else:
        check("authorization", "credential_valid" if credential == "configured" else "no_credential")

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
            code = _liveness(endpoint)
            check("server_liveness", code, ok=code == "server_live")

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
