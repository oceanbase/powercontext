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

"""Read static facts from the two qualified host formats."""

from __future__ import annotations

import hashlib
import os
import plistlib
import re
import shlex
import sqlite3
import stat
import sys
import tomllib
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from powercontext.cli.authorization import (
    AuthorizationResolution,
    codex_headers_helper,
    inspect_codex_authorization,
    inspect_native_header,
)
from powercontext.cli.installation import codex_cache
from powercontext.cli.minimax_config import endpoint_url, parse_mcp_entry, private_enabled
from powercontext.ops.agent_files import Directory, mapping
from powercontext.ops.protocol import decode
from powercontext.transport import is_loopback_host
from powercontext_integration_lifecycle.client_config import parse_boolean

# Release pins. The contract test compares these to both source manifests and capabilities.toml.
HOSTS = {
    "codex": ("Codex", "master_only", "1.1.0"),
    "minimax": ("MiniMax Code", "experimental", "0.2.0"),
}


_SYSTEM_APPLICATIONS = Path("/Applications")
_SYSTEM_PREFIXES = (Path("/opt/homebrew"), Path("/usr/local"), Path("/usr"))
_VERSION = re.compile(r"[0-9]{1,8}(?:\.[0-9]{1,8}){1,3}")


def version(value: object) -> str:
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise ValueError
    return value


def _plugin_version(status: dict[str, Any], manifest: dict[str, Any]) -> str:
    if manifest.get("name") != "powercontext":
        raise ValueError
    installed = version(manifest.get("version"))
    status["plugin_version"] = installed
    status["update_available"] = tuple(map(int, installed.split("."))) < tuple(
        map(int, status["bundled_plugin_version"].split("."))
    )
    return installed


def _enabled(entry: dict[str, Any]) -> bool:
    value = entry.get("enabled", True)
    if not isinstance(value, bool):
        raise TypeError
    return value


def _mcp(status: dict[str, Any], entry: dict[str, Any]) -> None:
    value = entry.get("url")
    if not isinstance(value, str) or re.search(r"[\x00-\x20\x7f?#\\]|%(?![0-9a-fA-F]{2})", value):
        raise ValueError
    raw = urlsplit(value)
    if not raw.hostname or "@" in raw.netloc:
        raise ValueError
    for segment in raw.path.split("/"):
        decoded = unquote(segment, errors="strict")
        if decoded in (".", "..") or re.search(r"[\x00-\x1f\x7f/\\%]", decoded):
            raise ValueError
    endpoint = endpoint_url(entry)
    if len(endpoint) > 2048 or is_loopback_host(raw.hostname) != is_loopback_host(urlsplit(endpoint).hostname):
        raise ValueError
    status.update(
        configured_endpoint=endpoint,
        integration_status="configured" if _enabled(entry) else "disabled",
        binding_scope_kind="workspace_dynamic",
    )


def _repair(status: dict[str, Any], code: str) -> None:
    status.update(integration_status="needs_repair", diagnostic_code=code)


def _codex_mcp(root: Directory, status: dict[str, Any], entry: dict[str, Any]) -> None:
    if "command" not in entry:
        _mcp(status, entry)
        status["diagnostic_code"] = "mcp_only"
        status["credential_status"] = _codex_headers(root, Path("config.toml"), entry).status
        return
    command = entry["command"]
    args = entry.get("args", [])
    env = mapping(entry.get("env", {}))
    if (
        "url" in entry
        or not isinstance(command, str)
        or not command.strip()
        or not isinstance(args, list)
        or not all(isinstance(arg, str) for arg in args)
        or not all(isinstance(value, str) for value in env.values())
    ):
        raise ValueError
    _enabled(entry)
    _repair(status, "unsupported_transport")


@dataclass(frozen=True)
class HostCredentials:
    """Only the native source selected for this local probe. Never part of a discovery reply."""

    credential_file: Path | None = None
    helper_url: str | None = None
    authorization: str | None = field(default=None, repr=False)


def codex(root: Directory, status: dict[str, Any]) -> tuple[bool, HostCredentials | None]:
    """A standalone MCP table is not evidence of a plugin or its credential helper."""
    config = mapping(tomllib.loads((root.optional("config.toml") or b"").decode("utf-8")))
    plugins = mapping(config.get("plugins", {}))
    registered = [key for key in plugins if key.startswith("powercontext@")]
    servers = mapping(config.get("mcp_servers", {}))
    if "powercontext" in servers:
        if registered:
            _repair(status, "target_conflict")
        else:
            _codex_mcp(root, status, mapping(servers["powercontext"]))
        return False, None
    if not registered:
        return False, None
    if len(registered) != 1:
        _repair(status, "target_conflict")
        return False, None
    key = registered[0]
    plugins_enabled = mapping(config.get("features", {})).get("plugins", True)
    if not isinstance(plugins_enabled, bool):
        raise TypeError
    return _codex_plugin(root, status, key.partition("@")[2], mapping(plugins[key]), plugins_enabled)


def _codex_plugin(
    root: Directory, status: dict[str, Any], market: str, registration: dict[str, Any], plugins_enabled: bool
) -> tuple[bool, HostCredentials | None]:
    if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,95}", market):
        raise ValueError
    cache = codex_cache(market)
    versions = [name for name in root.names(cache, limit=32) if _VERSION.fullmatch(name)]
    if len(versions) != 1:
        _repair(status, "multiple_plugin_versions" if versions else "plugin_damaged")
        return False, None
    plugin = cache / versions[0]
    manifest = root.json(plugin / ".codex-plugin/plugin.json")
    if not manifest or _plugin_version(status, manifest) != versions[0]:
        _repair(status, "plugin_damaged")
        return False, None
    status["plugin_enabled"] = plugins_enabled and _enabled(registration)
    override = mapping(mapping(registration.get("mcp_servers", {})).get("powercontext", {}))
    mcp = mapping(root.json(plugin / ".mcp.json").get("mcpServers", {}))
    if "powercontext" not in mcp or manifest.get("mcpServers") != "./.mcp.json":
        _repair(status, "plugin_damaged")
        return False, None
    entry = mapping(mcp["powercontext"])
    if entry.get("type") != "http":
        raise ValueError
    _mcp(status, entry)
    hooks = mapping(root.json(plugin / "hooks/hooks.json").get("hooks", {}))
    if not all(hooks.get(event) for event in ("SessionStart", "PreToolUse", "UserPromptSubmit")):
        _repair(status, "plugin_damaged")
        return False, None
    status["capture_prompts"] = _codex_capture_setting() if status["plugin_enabled"] else False
    if not status["plugin_enabled"] or not _enabled(override) or status["integration_status"] == "disabled":
        status["integration_status"] = "disabled"
        return market == "powercontext", None
    if market != "powercontext":
        status["diagnostic_code"] = "external_ownership"
        return False, None
    return _codex_credentials(root, plugin, status, entry)


def _codex_capture_setting() -> bool | None:
    # Desktop clears the environment. Hook presence alone cannot prove capture is enabled.
    value = os.environ.get("POWERCONTEXT_CODEX_CAPTURE_PROMPTS")
    if value is not None:
        with suppress(ValueError):
            return parse_boolean(value)
    return None


def _authorization_header(headers: object) -> str | None:
    values = [value for key, value in mapping(headers).items() if key.lower() == "authorization"]
    if len(values) > 1 or (values and not isinstance(values[0], str)):
        raise ValueError
    return values[0] if values else None


def _codex_headers(root: Directory, config: Path, entry: dict[str, Any]) -> AuthorizationResolution:
    def resolve(value: str | None, *, token_only: bool = False) -> AuthorizationResolution:
        if value is None:
            return AuthorizationResolution("not_configured", None)
        state = inspect_native_header(value, token_only=token_only)
        header = f"Bearer {value}" if token_only else value
        return AuthorizationResolution(state, header if state == "configured" else None)

    literal = _authorization_header(entry.get("http_headers", {}))
    variable = _authorization_header(entry.get("env_http_headers", {}))
    token = entry.get("bearer_token_env_var")
    if literal is not None:
        try:
            root.size(config, private=True)
        except PermissionError:
            return AuthorizationResolution("unsafe_permissions", None)
    if token is not None:
        if not isinstance(token, str) or not token or literal is not None or variable is not None:
            return AuthorizationResolution("invalid", None)
        return resolve(os.environ.get(token), token_only=True)
    if variable is not None:
        if not variable:
            return AuthorizationResolution("invalid", None)
        value = os.environ.get(variable)
        if value is not None:
            return resolve(value)
    return resolve(literal)


def _codex_credentials(
    root: Directory, plugin: Path, status: dict[str, Any], entry: dict[str, Any]
) -> tuple[bool, HostCredentials | None]:
    credentials = Path("powercontext/credentials.json")
    helper = entry.get("http_headers_helper")
    if helper is not None:
        # Setup resolves the plugin but may preserve a symlink in HOME's ancestors
        # for credentials. Never resolve or execute a command supplied by the host.
        project = root.path / plugin
        script = project / "mcp_headers.py"
        args = shlex.split(helper) if isinstance(helper, str) else []
        defaults = (root.path, Path.home() / ".codex")
        if not any(args == codex_headers_helper(project, script, base / credentials) for base in defaults):
            _repair(status, "target_conflict")
            return False, None
        # The bundled helper loads the plugin's own settings before reading the
        # file. Its required environment mapping must survive manual edits.
        if (
            not root.size(plugin / "mcp_headers.py")
            or entry.get("env_http_headers") != {"Authorization": "POWERCONTEXT_CODEX_AUTHORIZATION"}
            or "required" not in entry
        ):
            _repair(status, "plugin_damaged")
            return False, None
    # Even when an explicit native header overrides storage, a redirected
    # credential file invalidates the default target.
    root.size(credentials)
    native = _codex_headers(root, plugin / ".mcp.json", entry)
    status["credential_status"] = native.status
    if native.status != "not_configured":
        return True, HostCredentials(authorization=native.authorization)
    stored = inspect_codex_authorization(
        lambda: root.read(credentials, private=True),
        server_url=status["configured_endpoint"],
        helper_url=entry["url"] if helper is not None else None,
    )
    if helper is None:
        if stored != "not_configured":
            _repair(status, "plugin_damaged" if stored == "configured" else stored)
        return True, None
    status["credential_status"] = stored
    return True, HostCredentials(
        credential_file=root.path / credentials, helper_url=entry["url"]
    ) if stored == "configured" else None


def _plugin_enabled(root: Directory) -> bool | None:
    # The native loader stores disabled roots in SQLite. Never open the live DB, even
    # read-only, since that may write SHM. Do not guess across an unmerged WAL.
    path = "v2/sqlite/runtime-state.sqlite"
    if root.size(path + "-wal") or (root.size(path) or 0) > 2 * 1024 * 1024:
        return None
    database = root.optional(path)
    if database is None:
        return True
    # SQLite may leave a zero-byte file before its first write. CPython's
    # deserialize(b"") raises MemoryError and would abort discovery of both hosts.
    if not database or root.size(path + "-wal") or not hasattr(sqlite3.Connection, "deserialize"):
        return None
    # A checkpointed WAL-mode database still advertises WAL. SQLite's in-memory
    # deserializer requires rollback mode. Change only the private copy.
    if database.startswith(b"SQLite format 3\0") and database[18:20] == b"\x02\x02":
        database = database[:18] + b"\x01\x01" + database[20:]
    connection = sqlite3.connect(":memory:")
    try:
        connection.deserialize(database)
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA query_only=ON")
        connection.set_progress_handler(lambda: 1, 100_000)
        table = connection.execute(
            "SELECT type FROM sqlite_master WHERE name='local_runtime_plugin_local_disabled'"
        ).fetchone()
        if table != ("table",):
            raise ValueError
        return (
            connection.execute(
                "SELECT 1 FROM local_runtime_plugin_local_disabled WHERE canonical_root=? LIMIT 1",
                (str(root.path / "plugins/powercontext"),),
            ).fetchone()
            is None
        )
    finally:
        connection.close()


def minimax(root: Directory, status: dict[str, Any], record: dict[str, Any]) -> tuple[bool, HostCredentials | None]:
    private = parse_mcp_entry(root.json("mcp.json"))
    plugin = Path("plugins/powercontext")
    manifest_path = plugin / ".minimax-plugin/plugin.json"
    bundle_path = plugin / "powercontext.mcp.json"
    manifest = root.optional(manifest_path)
    bundle = root.optional(bundle_path)
    if manifest is None and bundle is None:
        if private is not None:
            _mcp(status, private)
            status["diagnostic_code"] = "mcp_only"
            _headers(root, status, private, "mcp.json")
        elif record:
            _repair(status, "plugin_damaged")
        return False, None
    if manifest is None or bundle is None:
        _repair(status, "plugin_damaged")
        return False, None
    metadata = mapping(decode(manifest))
    config = mapping(decode(bundle))
    if (
        type(metadata.get("schemaVersion")) is not int
        or metadata["schemaVersion"] != 1
        or type(config.get("schemaVersion")) is not int
        or not isinstance(metadata.get("mcpServers"), list)
        or config.get("schemaVersion") != 1
        or "powercontext.mcp.json" not in metadata.get("mcpServers", [])
    ):
        raise ValueError
    _plugin_version(status, metadata)
    bundled = parse_mcp_entry(config, required=True)
    if bundled is None:
        raise ValueError
    enabled = _plugin_enabled(root)
    status["plugin_enabled"] = enabled
    valid, credentials = _minimax_connection(root, status, private, bundled, bundle_path, enabled)
    if not valid or not _owned_minimax(
        status, record, {str(manifest_path.relative_to(plugin)): manifest, bundle_path.name: bundle}
    ):
        return False, None
    return True, credentials


def _owned_minimax(status: dict[str, Any], record: dict[str, Any], files: dict[str, bytes]) -> bool:
    inventory = mapping(record.get("files", {}))
    if not inventory:
        status["diagnostic_code"] = "external_ownership"
        return False
    for path, data in files.items():
        if inventory.get(path) != hashlib.sha256(data).hexdigest():
            _repair(status, "external_ownership")
            return False
    return True


def _minimax_connection(
    root: Directory,
    status: dict[str, Any],
    private: dict[str, Any] | None,
    bundled: dict[str, Any],
    bundle_path: Path,
    enabled: bool | None,
) -> tuple[bool, HostCredentials | None]:
    active = private if private_enabled(private) else bundled if enabled else None
    _mcp(status, active or bundled)
    if active is None:
        if enabled is None:
            _repair(status, "plugin_state_unknown")
            return False, None
        status["integration_status"] = "disabled"
    if (
        active is private
        and enabled
        and private is not None
        and (endpoint_url(private) != endpoint_url(bundled) or private.get("headers", {}) != bundled.get("headers", {}))
    ):
        _repair(status, "endpoint_mismatch")
        return False, None
    _headers(root, status, active or bundled, "mcp.json" if active is private and private else bundle_path)
    if active is private and enabled and status["credential_status"] != "unsafe_permissions":
        _headers(root, status, bundled, bundle_path)
    if active and status["credential_status"] == "configured":
        return True, HostCredentials(authorization=_authorization_header(active.get("headers", {})))
    return True, None


def _headers(root: Directory, status: dict[str, Any], entry: dict[str, Any], path: str | Path) -> None:
    header = _authorization_header(entry.get("headers", {}))
    if header is None:
        status["credential_status"] = "not_configured"
        return
    try:
        root.size(path, private=True)
    except PermissionError:
        status["credential_status"] = "unsafe_permissions"
    else:
        status["credential_status"] = inspect_native_header(header)


def _binary(prefix: Path, name: str) -> Path | None:
    try:
        resolved = (prefix / "bin" / name).resolve(strict=True)
        if resolved.is_relative_to(prefix) and _trusted_binary(resolved) and os.access(resolved, os.X_OK):
            return resolved
    except (OSError, RuntimeError):
        # pathlib reports symlink cycles as RuntimeError before Python 3.13.
        pass
    return None


def _standalone_codex(home: Directory) -> Path | None:
    # The standalone installer links the user launcher to a version under
    # .codex, outside the .local prefix. Accept only that exact current binary.
    launcher = home.path / ".local/bin/codex"
    if not launcher.is_symlink():
        return None
    with suppress(OSError, RuntimeError, ValueError), home.child(".codex/packages/standalone") as packages:
        current = (packages.path / "current").resolve(strict=True)
        relative = current.relative_to(packages.path)
        with packages.child(relative / "bin") as directory:
            binary = directory.path / "codex"
            if launcher.resolve(strict=True) == binary and _trusted_binary(binary) and os.access(binary, os.X_OK):
                return binary
    return None


def _node_runtime(preferred: Path, prefixes: tuple[Path, ...]) -> Path | None:
    """Resolve npm's interpreter from known prefixes even with Desktop's restricted PATH."""
    for prefix in dict.fromkeys((preferred, *prefixes)):
        if node := _binary(prefix, "node"):
            return node
    return None


def launcher(home: Directory, host: str, status: dict[str, Any]) -> tuple[Path | None, Path | None]:
    """Resolve the launcher and its optional interpreter without consulting shell PATH."""
    name, npm = ("codex", "@openai/codex") if host == "codex" else ("mcode", "@minimax-ai/code")
    prefixes = (home.path / ".local", home.path / ".npm-global", *_SYSTEM_PREFIXES)
    for prefix in prefixes:
        resolved = _binary(prefix, name)
        if resolved is None and host == "codex" and prefix == home.path / ".local":
            resolved = _standalone_codex(home)
        if resolved is None:
            continue
        status["install_state"] = "installed"
        package = prefix / "lib/node_modules" / npm
        with suppress(ValueError, OSError):
            if resolved.is_relative_to(package):
                metadata = _metadata(package / "package.json")
                if metadata.get("name") == npm:
                    status["host_version"] = version(metadata.get("version"))
            elif resolved.parent.parent.parent == prefix / "Caskroom" / name:
                status["host_version"] = version(resolved.parent.parent.name)
        entrypoint = "bin/codex.js" if host == "codex" else "cli.js"
        if resolved == package / entrypoint:
            node = _node_runtime(prefix, prefixes)
            return (resolved, node) if node else (None, None)
        return resolved, None
    if sys.platform == "darwin" and host == "codex":
        return _codex_app(home, status), None
    return None, None


def _trusted_binary(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_uid in (0, os.getuid()) and not info.st_mode & stat.S_IWOTH


def _codex_app(home: Directory, status: dict[str, Any]) -> Path | None:
    # Both names can coexist. Rank only runnable bundles and keep the first
    # candidate on a version tie, so user applications still take precedence.
    best: Path | None = None
    best_version: tuple[int, ...] = ()
    for apps in (home.path / "Applications", _SYSTEM_APPLICATIONS):
        for app in ("Codex.app", "ChatGPT.app"):
            contents = apps / app / "Contents"
            try:
                if contents.resolve(strict=True) != contents or not contents.is_dir():
                    continue
            except (OSError, RuntimeError):
                continue
            metadata: dict[str, Any] = {}
            with suppress(ValueError, OSError, RuntimeError):
                metadata = _metadata(contents / "Info.plist")
            if app == "ChatGPT.app" and metadata.get("CFBundleIdentifier") != "com.openai.codex":
                continue
            if not (home.path / ".codex").exists():
                status["install_state"] = "installed"
            release = None
            with suppress(ValueError):
                release = version(metadata.get("CFBundleShortVersionString"))
            rank = tuple(map(int, release.split("."))) if release else ()
            if best is not None and rank <= best_version:
                continue
            for name in ("codex-cli/bin/codex", "codex"):
                candidate = contents / "Resources" / name
                with suppress(OSError, RuntimeError):
                    if (
                        candidate.resolve(strict=True) == candidate
                        and _trusted_binary(candidate)
                        and os.access(candidate, os.X_OK)
                    ):
                        best, best_version = candidate, rank
                        status.update(install_state="installed", host_version=release)
                        break
    return best


def _metadata(path: Path) -> dict[str, Any]:
    # Reject links with lstat before resolving any potentially cyclic target.
    if not _trusted_binary(path) or path.resolve(strict=True) != path:
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 2 * 1024 * 1024 or info.st_nlink != 1:
            raise ValueError
        data = stream.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        raise ValueError
    if path.suffix != ".plist":
        return mapping(decode(data))
    # plistlib does not normalize malformed dates, encodings, XML keys or
    # binary values to InvalidFileException. This optional metadata is best effort.
    try:
        return mapping(plistlib.loads(data))
    except Exception:
        return {}
