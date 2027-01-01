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
from contextlib import suppress
from dataclasses import dataclass, field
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
    node: Path | None = None
    credential_file: Path | None = None
    helper_url: str | None = None
    authorization: str | None = field(default=None, repr=False)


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


class _FutureRecord(ValueError):
    """An existing record is newer than the format discovery understands."""


def _check_version(record: dict[str, Any]) -> None:
    version = record.get("version")
    if type(version) is not int or version < 1:
        raise ValueError
    if version > 1:
        raise _FutureRecord


def _connection(home: Directory, host: str, root: Path, notices: list[dict[str, Any]]) -> dict[str, Any]:
    def notice(source: str) -> None:
        notices.append({"host_id": host, "source": source, "location_hint": None})

    defaults = (str(root), str(Path.home() / root.name))
    keys = ("CODEX_HOME",) if host == "codex" else ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR")
    for key in keys:
        value = os.environ.get(key, "").strip()
        if value and value not in (*defaults, f"~/{root.name}"):
            notice("known_override")
    if host == "minimax" and os.environ.get("MAVIS_PROFILE", "").strip():
        notice("known_override")
    data = home.json(".config/powercontext/clients.json")
    if not data:
        return {}
    _check_version(data)
    saved = mapping(mapping(data.get("hosts")).get(host, {}))
    key = "minimax_data_dir" if host == "minimax" else "codex_home"
    if key in saved and saved[key] not in defaults:
        notice("connection_record")
        return {}
    return saved


def _installation_records(
    home: Directory, directory: Path, defaults: dict[str, str], names: list[str]
) -> list[tuple[str, dict[str, Any]]]:
    records = []
    for name in names:
        record = home.json(directory / name)
        _check_version(record)
        if record.get("data_dir") != defaults[name]:
            raise ValueError
        records.append((name, record))
    return records


def _installation(
    home: Directory, root: Path, notices: list[dict[str, Any]], *, notices_only: bool = False
) -> dict[str, Any]:
    # Platform defaults can retain HOME's lexical spelling. Anchor both
    # spellings to the verified fd and never open records outside HOME.
    data = powercontext_data_dir()
    base = home.path if data.is_relative_to(home.path) else Path.home()
    if not data.is_relative_to(base):
        return {}
    directory = data.relative_to(base) / "installations/minimax"
    if ".." in directory.parts:
        return {}
    defaults = {installation_filename(path): str(path) for path in (root, Path.home() / root.name)}
    matches = []
    for name in home.names(directory, limit=64):
        if name in defaults:
            matches.append(name)
        elif len(notices) < 7 and re.fullmatch(r"[a-f0-9]{64}\.json", name):
            notices.append({"host_id": "minimax", "source": "installation_record", "location_hint": None})
    if notices_only or not matches:
        return {}
    records = _installation_records(home, directory, defaults, matches)
    if len(records) == 1:
        return records[0][1]
    inventories = [mapping(record.get("files", {})) for _, record in records]
    if any(inventory != inventories[0] for inventory in inventories[1:]):
        raise ValueError
    preferred = installation_filename(root)
    return next(record for name, record in records if name == preferred)


def _alternate_notices(home: Directory, host: str, path: Path, notices: list[dict[str, Any]]) -> None:
    # Each source may still identify other locations. Neither is evidence
    # of a broken installation when there is no default root.
    errors = (OSError, ValueError, TypeError, RecursionError, OverflowError)
    with suppress(*errors):
        _connection(home, host, path, notices)
    if host == "minimax":
        with suppress(*errors):
            _installation(home, path, notices, notices_only=True)


def _apply_connection(status: dict[str, Any], saved: dict[str, Any]) -> bool:
    """Apply endpoint-bound consent and withhold targets with unsafe transport."""
    endpoint = status["configured_endpoint"]
    if endpoint and "server_url" in saved:
        if normalize_client_url(saved["server_url"]) == endpoint:
            status["allow_insecure_http"] = saved.get("allow_insecure_http") is True
        elif status["plugin_version"]:
            status.update(integration_status="needs_repair", diagnostic_code="endpoint_mismatch")
    if endpoint and is_plaintext_non_loopback(endpoint) and not status["allow_insecure_http"]:
        status.update(configured_endpoint=None, integration_status="needs_repair", diagnostic_code="insecure_endpoint")
        return False
    if status["credential_status"] in {"url_mismatch", "invalid", "unsafe_permissions"}:
        status.update(integration_status="needs_repair", diagnostic_code=status["credential_status"])
    return True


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


def _inspect_default(
    home: Directory, root: Directory, status: dict[str, Any], notices: list[dict[str, Any]]
) -> tuple[bool, agent_hosts.HostCredentials | None]:
    """Identify a manageable default and the credential source its native MCP uses."""
    host = status["host_id"]
    saved = _connection(home, host, root.path, notices)
    if host == "codex":
        owned, credentials = agent_hosts.codex(root, status)
    else:
        record = _installation(home, root.path, notices)
        owned, credentials = agent_hosts.minimax(root, status, record)
    if not _apply_connection(status, saved):
        return False, None
    if any(n["host_id"] == host and n["source"] == "connection_record" for n in notices):
        status["diagnostic_code"] = "target_conflict"
        return False, None
    return owned, credentials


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
    node = None
    credentials = None
    path = Path()
    try:
        with user_home() as home:
            path = home.path / f".{host}"
            executable, node = agent_hosts.launcher(home, host, status)
            try:
                path.lstat()
            except FileNotFoundError:
                _alternate_notices(home, host, path, notices)
                return Instance(path, executable, status, node)
            if status["install_state"] != "installed":
                status["install_state"] = "config_only_cli_not_found"
            status["integration_status"] = "installed_not_configured"
            with home.child(path.name) as root:
                owned, credentials = _inspect_default(home, root, status, notices)
                if owned:
                    status["instance_ref"] = _reference(host, root)
                    if executable and status["integration_status"] != "disabled":
                        status["supported_actions"] = ["verify"]
    except _FutureRecord:
        status.update(
            integration_status="needs_repair",
            diagnostic_code="unsupported_record_version",
            binding_scope_kind="unknown",
        )
    except (OSError, ValueError, TypeError, RecursionError, OverflowError, SetupError, sqlite3.Error):
        status.update(
            integration_status="unreadable_config",
            diagnostic_code="unreadable_config",
            binding_scope_kind="unknown",
            configured_endpoint=None,
        )
    return Instance(
        path,
        executable,
        status,
        node,
        credential_file=credentials.credential_file if credentials else None,
        helper_url=credentials.helper_url if credentials else None,
        authorization=credentials.authorization if credentials else None,
    )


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
