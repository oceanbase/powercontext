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

"""Binding-independent Ops v2 discovery and local default instance identity."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from powercontext.cli.installation import SetupError
from powercontext.cli.minimax_config import installation_filename
from powercontext.ops import agent_hosts, protocol
from powercontext.ops.agent_files import Directory, mapping, user_home
from powercontext.ops.protocol import OpsError
from powercontext.paths import powercontext_data_dir
from powercontext.transport import is_plaintext_non_loopback, normalize_client_url


@dataclass(frozen=True)
class Instance:
    root: Path
    executable: Path | None
    status: dict[str, Any]


def _supported() -> bool:
    return sys.platform in {"linux", "darwin"} and os.uname().machine in {"arm64", "aarch64", "x86_64"}


def _reference(host: str, root: Directory) -> str:
    identity = os.fstat(root.fd)
    if not os.path.samestat(identity, root.path.lstat()):
        raise ValueError
    digest = hashlib.sha256()
    for item in ("powercontext-instance-v1", host, str(root.path), str(identity.st_dev), str(identity.st_ino)):
        encoded = os.fsencode(item)
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
    return digest.hexdigest()


def _connection(home: Directory, host: str, root: Path, notices: list[dict[str, Any]]) -> dict[str, Any]:
    def notice(source: str) -> None:
        notices.append({"host_id": host, "source": source, "location_hint": None})

    keys = ("CODEX_HOME",) if host == "codex" else ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR")
    for key in keys:
        value = os.environ.get(key, "").strip()
        if value and value not in {str(root), f"~/{root.name}"}:
            notice("known_override")
    if host == "minimax" and os.environ.get("MAVIS_PROFILE", "").strip():
        notice("known_override")
    data = home.json(".config/powercontext/clients.json")
    if not data:
        return {}
    if type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError
    saved = mapping(mapping(data.get("hosts")).get(host, {}))
    key = "minimax_data_dir" if host == "minimax" else "codex_home"
    if key in saved and saved[key] != str(root):
        notice("connection_record")
        return {}
    return saved


def _installation(home: Directory, root: Path, notices: list[dict[str, Any]]) -> dict[str, Any]:
    # Only the bounded PowerContext record directory, never a path named by a record.
    directory = powercontext_data_dir().relative_to(home.path) / "installations/minimax"
    expected = installation_filename(root)
    default = {}
    for name in home.names(directory, limit=64):
        if not re.fullmatch(r"[a-f0-9]{64}\.json", name):
            continue
        if name != expected:
            if len(notices) < 7:
                notices.append({"host_id": "minimax", "source": "installation_record", "location_hint": None})
            continue
        default = home.json(directory / name)
        if type(default.get("version")) is not int or default["version"] != 1 or default.get("data_dir") != str(root):
            raise ValueError
    return default


def _apply_connection(status: dict[str, Any], saved: dict[str, Any]) -> None:
    endpoint = status["configured_endpoint"]
    if endpoint and "server_url" in saved:
        if normalize_client_url(saved["server_url"]) == endpoint:
            status["allow_insecure_http"] = saved.get("allow_insecure_http") is True
        elif status["plugin_version"]:
            status.update(integration_status="needs_repair", diagnostic_code="endpoint_mismatch")
    if endpoint and is_plaintext_non_loopback(endpoint) and not status["allow_insecure_http"]:
        status["configured_endpoint"] = None
        raise ValueError
    if status["credential_status"] in {"url_mismatch", "invalid", "unsafe_permissions"}:
        status.update(integration_status="needs_repair", diagnostic_code=status["credential_status"])


def _status(host: str) -> dict[str, Any]:
    name, availability, bundled = agent_hosts.HOSTS[host]
    return {
        "host_id": host,
        "instance_ref": None,
        "display_name": name,
        "declared_availability": availability,
        "install_state": "not_installed",
        "integration_status": "not_installed",
        "plugin_enabled": None,
        "configured_endpoint": None,
        "allow_insecure_http": False,
        "credential_status": "not_applicable",
        "binding_scope_kind": "none",
        "configured_scope_id": None,
        "capture_prompts": False,
        "host_version": None,
        "plugin_version": None,
        "bundled_plugin_version": bundled,
        "update_available": False,
        "host_guidance_code": "minimax_manage_in_host" if host == "minimax" else None,
        "diagnostic_code": None,
        "supported_actions": [],
    }


def _inspect(host: str, notices: list[dict[str, Any]]) -> Instance:
    status = _status(host)
    if not _supported():
        status.update(
            install_state="unsupported_on_platform",
            integration_status="unsupported_on_platform",
            diagnostic_code="unsupported_on_platform",
            binding_scope_kind="unknown",
        )
        return Instance(Path(), None, status)
    executable = None
    path = Path()
    try:
        with user_home() as home:
            path = home.path / f".{host}"
            executable = agent_hosts.executable(home, host, status)
            if executable:
                status["install_state"] = "installed"
            saved = _connection(home, host, path, notices)
            record = _installation(home, path, notices) if host == "minimax" else {}
            try:
                path.lstat()
            except FileNotFoundError:
                # A binary or saved endpoint cannot prove a first-install target.
                return Instance(path, executable, status)
            if status["install_state"] != "installed":
                status["install_state"] = "config_only_cli_not_found"
            status["integration_status"] = "installed_not_configured"
            with home.child(path.name) as root:
                owned = (
                    agent_hosts.codex(root, status) if host == "codex" else agent_hosts.minimax(root, status, record)
                )
                _apply_connection(status, saved)
                if any(n["host_id"] == host and n["source"] == "connection_record" for n in notices):
                    status["diagnostic_code"] = "target_conflict"
                elif owned:
                    status["instance_ref"] = _reference(host, root)
                    if executable:
                        status["supported_actions"] = ["verify"]
    except (OSError, ValueError, TypeError, RecursionError, OverflowError, SetupError, sqlite3.Error):
        status.update(
            integration_status="unreadable_config",
            diagnostic_code="unreadable_config",
            binding_scope_kind="unknown",
            configured_endpoint=None,
        )
    return Instance(path, executable, status)


def revalidate_instance(host_id: str, instance_ref: str) -> Instance:
    """Resolve again immediately before verification. No caller-provided paths."""
    if host_id in protocol.AGENT_HOSTS and isinstance(instance_ref, str):
        current = _inspect(host_id, [])
        if current.status["instance_ref"] == instance_ref and "verify" in current.status["supported_actions"]:
            return current
    raise OpsError("instance_changed")


def discover(hosts: list[str] | None = None, *, refresh_host_versions: bool = False) -> dict[str, Any]:
    """Always refresh static metadata; only explicit verification can execute host commands."""
    if hosts is None:
        hosts = list(protocol.AGENT_HOSTS) if _supported() else []
    if any(host not in protocol.AGENT_HOSTS for host in hosts) or len(hosts) != len(set(hosts)):
        raise OpsError("invalid_request")
    notices: list[dict[str, Any]] = []
    results = [_inspect(host, notices).status for host in hosts]
    return {"schema_version": 1, "hosts": results, "other_configurations": notices[:8]}


def handle(request: dict[str, Any]) -> dict[str, Any]:
    if request["action"] == "agent_verify":
        from powercontext.ops.agent_verify import verify

        return verify(request)
    return {
        "protocol_version": protocol.AGENT_PROTOCOL_VERSION,
        "request_id": request["request_id"],
        "type": "result",
        "outcome": "succeeded",
        **discover(request.get("hosts"), refresh_host_versions=request.get("refresh_host_versions", False)),
    }
