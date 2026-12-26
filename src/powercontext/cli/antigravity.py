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

"""Install and diagnose the PowerContext Antigravity (AGY) plugin."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from shutil import which
from typing import Any, ClassVar

from powercontext.cli.authorization import (
    credential_path,
    normalize_authorization,
    read_stored_authorization,
    setup_authorization_value,
)
from powercontext.cli.guidance import (
    HOST_GUIDANCE,
    SKILL_DIRECTORY,
    SKILL_FILE,
    preserve_installed_guidance,
    refresh_skill,
)
from powercontext.cli.installation import SetupError, publish
from powercontext.cli.memory_protocol import installed_memory_protocol, read_plugin_memory_protocol
from powercontext.cli.system import Diagnostic, DiagnosticStatus
from powercontext.cli.transport import configure_connection, reject_shared_server_url, remove_connection
from powercontext.client.transport_policy import normalize_client_url

OWNER_MARKER = ".powercontext-owned"
_PLUGIN_METADATA = ".powercontext.json"
DEFAULT_SERVER_URL = "http://127.0.0.1:8000"
_REQUIRED_FILES = (
    Path("plugin.json"),
    Path("hooks.json"),
    Path("mcp_config.json"),
    Path("hooks") / "hook.py",
    Path("hooks") / "bind_tools.py",
    SKILL_FILE,
)
_HOOK_EVENTS = ("SessionStart", "PreInvocation", "PreToolUse")


def antigravity_home() -> Path:
    """Return Antigravity's global customization directory (~/.gemini/config)."""

    return Path.home() / ".gemini" / "config"


def antigravity_plugin_dir() -> Path:
    """Return the installed PowerContext plugin directory under Antigravity."""

    return antigravity_home() / "plugins" / "powercontext"


def antigravity_executable() -> str | None:
    """Locate the Antigravity CLI (`agy`) or macOS desktop app."""

    if os.name == "nt":
        cmd = which("agy.cmd")
        if cmd:
            return cmd
    cli = which("agy")
    if cli:
        return cli
    if sys.platform == "darwin":
        app = Path("/Applications/Antigravity.app")
        if app.is_dir():
            return str(app)
    return None


def _require_plugin_package(path: Path) -> None:
    missing = [rel.as_posix() for rel in _REQUIRED_FILES if not (path / rel).is_file()]
    if missing:
        raise SetupError(f"PowerContext Antigravity package at {path} is missing: {', '.join(missing)}")  # noqa: TRY003


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, UnicodeError, ValueError):
        return {}


def saved_server_comes_first(plugin: Path) -> bool:
    """Return whether the Hooks of this plugin copy use the saved Server before POWERCONTEXT_CLIENT_SERVER_URL.

    Older copies read the variable first and declare nothing, so a missing declaration means the older order.
    """
    metadata = _read_json(plugin / _PLUGIN_METADATA).get("powercontext")
    return isinstance(metadata, dict) and metadata.get("savedServerUrlFirst") is True


def _is_owned_or_recognized(destination: Path) -> bool:
    if (destination / OWNER_MARKER).is_file():
        return True
    return destination.is_symlink() and (destination / "antigravity_host.py").is_file()


def _resolve_hook_python() -> tuple[str, str]:
    """Return (executable_path, quoted_shell_prefix) for Antigravity hook scripts."""

    executable = sys.executable if os.name == "nt" else (which("python3") or sys.executable)
    quoted = subprocess.list2cmdline([executable]) if os.name == "nt" else shlex.quote(executable)
    return executable, quoted


def _iter_hook_entries(group: dict[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for event in ("SessionStart", "PreInvocation"):
        items = group.get(event)
        if isinstance(items, list):
            entries.extend(item for item in items if isinstance(item, dict))
    pre_tool = group.get("PreToolUse")
    if isinstance(pre_tool, list):
        for matcher_group in pre_tool:
            nested = matcher_group.get("hooks") if isinstance(matcher_group, dict) else None
            if isinstance(nested, list):
                entries.extend(item for item in nested if isinstance(item, dict))
    return entries


def _rewrite_installed_hooks_commands(staged: Path) -> None:
    hooks_path = staged / "hooks.json"
    data = _read_json(hooks_path)
    group = data.get("powercontext")
    if not isinstance(group, dict):
        return
    _, python_cmd = _resolve_hook_python()
    for entry in _iter_hook_entries(group):
        cmd = entry.get("command")
        if isinstance(cmd, str) and cmd.startswith("python3 "):
            entry["command"] = f"{python_cmd} {cmd[len('python3 ') :]}"
    hooks_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _extract_command_strings(hooks_data: dict[str, Any]) -> dict[str, list[str]]:
    commands: dict[str, list[str]] = {}
    for event in _HOOK_EVENTS:
        entries = hooks_data.get(event)
        found: list[str] = []
        if isinstance(entries, list):
            for item in entries:
                if not isinstance(item, dict):
                    continue
                if event == "PreToolUse" and isinstance(item.get("hooks"), list):
                    for nested in item["hooks"]:
                        if isinstance(nested, dict) and isinstance(nested.get("command"), str):
                            found.append(nested["command"])
                elif isinstance(item.get("command"), str):
                    found.append(item["command"])
        commands[event] = found
    return commands


def _split_shell_words(command: str) -> list[str]:
    return [part.strip('"') for part in shlex.split(command, posix=(os.name != "nt"))]


def _validate_smoke_output(event: str, stdout: str) -> str | None:
    try:
        parsed = json.loads(stdout.strip())
    except ValueError:
        return f"{event} hook emitted invalid JSON during smoke probe"
    if event == "PreToolUse":
        if not isinstance(parsed, dict) or parsed.get("decision") != "ask":
            return f"PreToolUse hook failed bind_tools smoke probe: {parsed!r}"
        return None
    if not isinstance(parsed, dict):
        return f"{event} hook emitted non-object JSON during smoke probe"
    return None


def _smoke_check_hook_command(destination: Path, command: str, event: str) -> str | None:
    words = _split_shell_words(command)
    if len(words) < 2:
        return f"{event} hook command is malformed: {command}"
    python_token, script_token = words[0], words[1]
    python_exe = python_token if Path(python_token).is_file() else which(python_token)
    if not python_exe:
        return f"{event} hook interpreter not found: {python_token}"
    script_path = Path(script_token) if Path(script_token).is_absolute() else destination / script_token
    if not script_path.is_file():
        return f"{event} hook script missing: {script_path}"
    args = [python_exe, "-S", str(script_path), *words[2:]]
    try:
        completed = subprocess.run(  # noqa: S603 - validated command words from installed hooks.json.
            args,
            input="{}",
            text=True,
            capture_output=True,
            cwd=destination,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return f"{event} hook smoke probe failed: {error}"
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}"
        return f"{event} hook failed under python -S: {detail}"
    return _validate_smoke_output(event, completed.stdout)


def _verify_host(home: Path) -> Diagnostic:
    executable = antigravity_executable()
    if executable:
        return Diagnostic(DiagnosticStatus.OK, executable)
    if home.is_dir():
        return Diagnostic(
            DiagnosticStatus.DEGRADED, f"Antigravity config dir found at {home}, CLI/App binary not on PATH"
        )
    return Diagnostic(DiagnosticStatus.FAILED, "Antigravity CLI/App and config directory not found")


def _verify_plugin(home: Path, destination: Path) -> Diagnostic:
    installed = (destination / OWNER_MARKER).is_file() and HOST_GUIDANCE["antigravity"].recognizes(destination)
    if not installed:
        return Diagnostic(DiagnosticStatus.FAILED, "PowerContext Antigravity plugin is not installed")
    native_cfg = _read_json(destination / "powercontext.json")
    capture_prompts = native_cfg.get("capture_prompts", True)
    checks = {
        "capture_prompts": str(bool(capture_prompts)).lower(),
    }
    cfg = _read_json(home / "config.json")
    plugin_cfg = (cfg.get("plugins") or {}).get("powercontext") if isinstance(cfg.get("plugins"), dict) else None
    if isinstance(plugin_cfg, dict) and plugin_cfg.get("enabled") is False:
        return Diagnostic(
            DiagnosticStatus.DEGRADED,
            f"installed at {destination}, disabled in config.json",
            checks=checks,
        )
    return Diagnostic(
        DiagnosticStatus.OK,
        f"{destination} (capture_prompts={bool(capture_prompts)})",
        checks=checks,
    )


def _verify_runtime(destination: Path) -> Diagnostic:
    hooks_data = _read_json(destination / "hooks.json").get("powercontext", {})
    configured_python: str | None = None
    if isinstance(hooks_data, dict):
        for cmds in _extract_command_strings(hooks_data).values():
            if cmds:
                words = _split_shell_words(cmds[0])
                if words:
                    configured_python = which(words[0]) or (words[0] if Path(words[0]).is_file() else None)
                    break
    python_runtime = configured_python or which("python3") or sys.executable
    if python_runtime:
        return Diagnostic(DiagnosticStatus.OK, f"stdlib ({python_runtime})")
    return Diagnostic(DiagnosticStatus.FAILED, "python3 not found on PATH for stdlib hooks")


def _verify_hooks(destination: Path) -> Diagnostic:
    hooks_data = _read_json(destination / "hooks.json").get("powercontext", {})
    if not isinstance(hooks_data, dict):
        return Diagnostic(DiagnosticStatus.FAILED, "missing or invalid hooks.json")
    commands_by_event = _extract_command_strings(hooks_data)
    missing_events = [ev for ev in _HOOK_EVENTS if not commands_by_event.get(ev)]
    if missing_events:
        return Diagnostic(DiagnosticStatus.FAILED, f"missing hooks for: {', '.join(missing_events)}")
    for event in _HOOK_EVENTS:
        for cmd in commands_by_event[event]:
            error = _smoke_check_hook_command(destination, cmd, event)
            if error is not None:
                return Diagnostic(DiagnosticStatus.FAILED, error)
    return Diagnostic(DiagnosticStatus.OK, "valid (python -S smoke probe passed)")


def _authorization_headers_from_entry(entry: object) -> list[tuple[str, object]]:
    if not isinstance(entry, dict):
        return []
    headers = entry.get("headers")
    if not isinstance(headers, dict):
        return []
    return [(str(key), value) for key, value in headers.items() if str(key).lower() == "authorization"]


def _verify_mcp_and_credentials(home: Path, destination: Path) -> Diagnostic:
    mcp_data = _read_json(destination / "mcp_config.json")
    native_cfg = _read_json(destination / "powercontext.json")
    endpoint = native_cfg.get("server_url")
    entry = (mcp_data.get("mcpServers") or {}).get("powercontext") or {}
    mcp_url = entry.get("url") if isinstance(entry, dict) else None
    mcp_ok = (
        isinstance(endpoint, str)
        and bool(endpoint)
        and isinstance(mcp_url, str)
        and mcp_url.rstrip("/") == endpoint.rstrip("/") + "/mcp"
    )
    if not mcp_ok or not isinstance(endpoint, str) or not isinstance(mcp_url, str):
        return Diagnostic(DiagnosticStatus.FAILED, "missing or mismatched")

    headers_raw = entry.get("headers") if isinstance(entry, dict) else None
    if headers_raw is not None and not isinstance(headers_raw, dict):
        return Diagnostic(
            DiagnosticStatus.FAILED,
            "mcp_config.json headers must be a JSON object; re-run powercontext setup antigravity",
        )
    auth_headers = _authorization_headers_from_entry(entry)
    if len(auth_headers) > 1 or any(not isinstance(value, str) for _, value in auth_headers):
        return Diagnostic(
            DiagnosticStatus.FAILED,
            "mcp_config.json contains duplicate or invalid Authorization headers; re-run powercontext setup antigravity",
        )

    cred_file = credential_path("antigravity")
    cred_status = "not_configured"
    if cred_file.is_symlink() or cred_file.exists():
        if cred_file.is_symlink() or (
            os.name != "nt" and stat.S_IMODE(cred_file.stat().st_mode) & (stat.S_IRWXG | stat.S_IRWXO)
        ):
            return Diagnostic(
                DiagnosticStatus.FAILED,
                f"{cred_file} must have 0600 permissions; hooks ignore group/world-accessible credentials",
            )
        stored = read_stored_authorization(cred_file, server_url=endpoint)
        cred_status = stored.status
        if stored.authorization is not None and auth_headers != [("Authorization", stored.authorization)]:
            return Diagnostic(
                DiagnosticStatus.FAILED,
                "mcp_config.json Authorization header is out of sync with credentials.json; re-run powercontext setup antigravity",
            )

    global_mcp = _read_json(home / "mcp_config.json")
    global_entry = (global_mcp.get("mcpServers") or {}).get("powercontext")
    if isinstance(global_entry, dict):
        return Diagnostic(
            DiagnosticStatus.DEGRADED,
            f"duplicate 'powercontext' MCP server in {home / 'mcp_config.json'} and plugin mcp_config.json; remove the global entry so tools are not listed twice",
            checks={"global_duplicate": "present", "credential_file": cred_status},
        )

    return Diagnostic(
        DiagnosticStatus.OK,
        mcp_url,
        checks={"global_duplicate": "none", "credential_file": cred_status},
    )


@dataclass
class AntigravityInstaller:
    # The plugin decides whether POWERCONTEXT_CLIENT_SERVER_URL overrides the saved Server, so the installer checks it.
    checks_shared_server_url: ClassVar[bool] = True
    capture_prompts: bool | None = None

    def install(self, source: Any, *, connection: Any = None) -> dict[str, Any]:
        with source.package("antigravity") as plugin:
            _require_plugin_package(plugin)
            if connection is not None and not saved_server_comes_first(plugin):
                reject_shared_server_url(connection.server_url)
            destination = antigravity_plugin_dir()
            was_symlink = destination.is_symlink()
            if (destination.exists() or was_symlink) and not _is_owned_or_recognized(destination):
                message = f"Antigravity plugin path {destination} already exists and is not owned by PowerContext"
                raise SetupError(message)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".powercontext-", dir=destination.parent) as temporary:
                staged = Path(temporary) / "powercontext"
                shutil.copytree(
                    plugin,
                    staged,
                    ignore=shutil.ignore_patterns(".venv", "__pycache__", ".pytest_cache", "tests"),
                )
                _rewrite_installed_hooks_commands(staged)
                _, python_cmd = _resolve_hook_python()
                had_previous = destination.is_dir()
                if had_previous:
                    preserve_installed_guidance(destination, staged)
                    for name in ("powercontext.json", "mcp_config.json"):
                        if (destination / name).is_file():
                            shutil.copy2(destination / name, staged / name)
                refresh_skill(
                    plugin / SKILL_DIRECTORY,
                    staged / SKILL_DIRECTORY,
                    replacements={
                        'python3 "${PLUGIN_ROOT}/scripts/scope_binding.py"': (
                            f'{python_cmd} "${{PLUGIN_ROOT}}/scripts/scope_binding.py"'
                        ),
                    },
                    previous=(destination / SKILL_DIRECTORY) if had_previous else None,
                )
                (staged / OWNER_MARKER).write_text("powercontext-antigravity-v1\n", encoding="utf-8")
                if was_symlink:
                    destination.unlink()
                publish([(staged, destination)])
            return {"plugin": "powercontext", "plugin_path": str(destination)}

    def configure(self, connection: Any) -> dict[str, Any]:
        destination = antigravity_plugin_dir()
        if not (destination / OWNER_MARKER).is_file():
            raise SetupError("PowerContext is not installed in Antigravity; run powercontext setup antigravity")  # noqa: TRY003
        endpoint = normalize_client_url(connection.server_url).removesuffix("/mcp").rstrip("/")
        if not saved_server_comes_first(destination):
            reject_shared_server_url(endpoint)
        previous = _read_json(destination / "powercontext.json")
        capture = self.capture_prompts if self.capture_prompts is not None else previous.get("capture_prompts", True)

        mcp_path = destination / "mcp_config.json"
        mcp = _read_json(mcp_path)
        servers = mcp.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            servers = {}
            mcp["mcpServers"] = servers
        entry = servers.setdefault("powercontext", {})
        if not isinstance(entry, dict):
            entry = {}
            servers["powercontext"] = entry
        entry["url"] = endpoint + "/mcp/"

        raw_auth = setup_authorization_value("antigravity")
        auth_header = (
            normalize_authorization(raw_auth)
            if raw_auth is not None and raw_auth.strip()
            else read_stored_authorization(credential_path("antigravity"), server_url=endpoint).authorization
        )
        headers = entry.get("headers")
        clean_headers = (
            {str(k): v for k, v in headers.items() if str(k).lower() != "authorization"}
            if isinstance(headers, dict)
            else {}
        )
        if auth_header:
            clean_headers["Authorization"] = auth_header
            entry["headers"] = clean_headers
        elif clean_headers:
            entry["headers"] = clean_headers
        else:
            entry.pop("headers", None)

        settings = {
            "server_url": endpoint,
            "allow_insecure_http": connection.allow_insecure_http,
            "capture_prompts": bool(capture),
        }
        # Setup has no option for prompt recall, so it keeps the value that the user wrote.
        if "prompt_recall" in previous:
            settings["prompt_recall"] = previous["prompt_recall"]
        writes = {
            destination / "powercontext.json": (json.dumps(settings, ensure_ascii=False, indent=2) + "\n").encode(),
            mcp_path: (json.dumps(mcp, ensure_ascii=False, indent=2) + "\n").encode(),
        }
        auth_state = configure_connection(connection, writes=writes)
        return {"plugin_path": str(destination), "authorization_state": auth_state, "server_url": endpoint}

    def remove(self) -> dict[str, Any]:
        """Delete the owned plugin copy and forget the saved Antigravity connection."""
        destination = antigravity_plugin_dir()
        writes: dict[Path, bytes | None] = {}
        removed: list[str] = []
        if (destination / OWNER_MARKER).is_file() and not destination.is_symlink():
            writes[destination] = None
            removed.append(str(destination))
        publish(writes=writes)
        return {"removed": removed + remove_connection("antigravity")}

    def verify(self) -> dict[str, Diagnostic]:
        home = antigravity_home()
        destination = antigravity_plugin_dir()
        protocol = read_plugin_memory_protocol(destination, _PLUGIN_METADATA)
        return {
            "antigravity": _verify_host(home),
            "plugin": _verify_plugin(home, destination),
            "plugin_runtime": _verify_runtime(destination),
            "plugin_memory_protocol": installed_memory_protocol(protocol, "antigravity"),
            "hooks": _verify_hooks(destination),
            "mcp_configuration": _verify_mcp_and_credentials(home, destination),
        }


__all__ = [
    "AntigravityInstaller",
    "antigravity_executable",
    "antigravity_home",
    "antigravity_plugin_dir",
]
