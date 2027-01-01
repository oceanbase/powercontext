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

"""Install and diagnose the PowerContext WorkBuddy integration."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from powercontext.cli.authorization import (
    AuthorizationResolution,
    credential_path,
    normalize_authorization,
    read_stored_authorization,
    setup_authorization_value,
    stored_authorization,
)
from powercontext.cli.guidance import (
    ENTRY_NAME,
    HOST_GUIDANCE,
    SKILL_DIRECTORY,
    GuidanceError,
    refresh_skill,
    write_if_changed,
)
from powercontext.cli.installation import publish, write_json
from powercontext.cli.system import Diagnostic, DiagnosticStatus, SetupError
from powercontext.cli.transport import configure_connection, reject_shared_server_url, remove_connection
from powercontext.client.transport_policy import load_client_settings, normalize_client_url
from powercontext.paths import powercontext_data_dir

WORKBUDDY_HOME_ENV = "WORKBUDDY_HOME"
WORKBUDDY_PLUGIN_NAME = "powercontext"
WORKBUDDY_PLUGIN_RELATIVE = Path(HOST_GUIDANCE["workbuddy"].plugin)
WORKBUDDY_HOOKS_DIRNAME = "hooks"
WORKBUDDY_SKILLS_DIRNAME = SKILL_DIRECTORY.parent.name
WORKBUDDY_SKILL_NAME = ENTRY_NAME
WORKBUDDY_SKILL_MANIFEST = ".powercontext.json"
WORKBUDDY_PYTHON_PLACEHOLDER = "${POWERCONTEXT_PYTHON}"
WORKBUDDY_SCOPE_BINDING_PLACEHOLDER = "${POWERCONTEXT_SCOPE_BINDING_SCRIPT}"
WORKBUDDY_HOOK_DRIVER = "workbuddy_powercontext_hook.py"
WORKBUDDY_SCOPE_RESOLVER = "powercontext_scope_binding.py"
WORKBUDDY_HOOK_MODULES = (
    "workbuddy_powercontext_hook.py",
    "workbuddy_settings.py",
    "powercontext_client_config.py",
    "prepared_context.py",
    "prompt_privacy.py",
    "git_worktree.py",
)
WORKBUDDY_SCRIPT_MODULES = ("__init__.py", "workspace_scope.py")
WORKBUDDY_SERVER_URL_ENV = "POWERCONTEXT_WORKBUDDY_SERVER_URL"
WORKBUDDY_AUTHORIZATION_ENV = "POWERCONTEXT_WORKBUDDY_AUTHORIZATION"
WORKBUDDY_MCP_URL = f"${{{WORKBUDDY_SERVER_URL_ENV}:-http://127.0.0.1:8000}}/mcp"
WORKBUDDY_MCP_AUTHORIZATION = f"${{{WORKBUDDY_AUTHORIZATION_ENV}:-}}"
WORKBUDDY_MCP_DESCRIPTION = "PowerContext agent memory & handoff MCP server (local service on port 8000)"
WORKBUDDY_HOOK_STATUS_MESSAGE = "Syncing PowerContext"
WORKBUDDY_HOOK_TIMEOUT = 30


def require_workbuddy_plugin(path: Path) -> None:
    """Reject a directory that cannot provide the WorkBuddy hooks, MCP, and Skill."""

    if not all((path / "hooks" / name).is_file() for name in WORKBUDDY_HOOK_MODULES) or not all(
        (path / "scripts" / name).is_file() for name in WORKBUDDY_SCRIPT_MODULES
    ):
        raise SetupError(f"PowerContext WorkBuddy plugin was not found under {path}.")  # noqa: TRY003


def workbuddy_home() -> Path:
    """Return WorkBuddy's user home, honoring the host's environment override."""

    configured = os.environ.get(WORKBUDDY_HOME_ENV, "").strip()
    return Path(configured).expanduser().resolve() if configured else (Path.home() / ".workbuddy").resolve()


def _install_hook_files(plugin_dir: Path, hooks_dir: Path) -> None:
    """Copy the hook driver, its modules, and the scope resolver into the hooks directory."""

    try:
        hooks_dir.mkdir(parents=True, exist_ok=True)
        source_hooks = plugin_dir / WORKBUDDY_HOOKS_DIRNAME
        for name in WORKBUDDY_HOOK_MODULES:
            shutil.copy2(source_hooks / name, hooks_dir / name)
        shutil.copy2(plugin_dir / "scripts" / "workspace_scope.py", hooks_dir / WORKBUDDY_SCOPE_RESOLVER)
    except OSError as error:
        raise SetupError(f"Cannot install PowerContext WorkBuddy hooks at {hooks_dir}: {error}") from error  # noqa: TRY003


def hook_uses_saved_connection(hooks_dir: Path) -> bool:
    """Return whether this copy of the Hook reads the saved credential, and the saved Server before the shared variable.

    Older copies do neither and declare nothing, so a missing declaration means an older Hook.
    """
    try:
        settings = (hooks_dir / "workbuddy_settings.py").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return "USES_SAVED_CONNECTION = True" in settings.splitlines()


def _merge_workbuddy_settings(settings_file: Path, hooks_dir: Path) -> None:
    """Register the PowerContext UserPromptSubmit hook without dropping existing settings."""

    settings = _load_json_object(
        settings_file,
        invalid=lambda: SetupError(
            f"WorkBuddy settings at {settings_file} must contain a JSON object with a hooks mapping."
        ),
        io_error=lambda error: SetupError(f"Cannot update WorkBuddy settings at {settings_file}: {error}"),
    )
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SetupError(f"WorkBuddy settings at {settings_file} must contain a JSON object with a hooks mapping.")  # noqa: TRY003
    hooks_dict = cast(dict[str, Any], hooks)
    matchers = hooks_dict.setdefault("UserPromptSubmit", [])
    if not isinstance(matchers, list):
        raise SetupError(f"WorkBuddy settings at {settings_file} must contain a JSON object with a hooks mapping.")  # noqa: TRY003

    _upsert_powercontext_hook(cast(list[Any], matchers), hooks_dir, settings_file)

    try:
        write_json(settings_file, settings)
    except OSError as error:
        raise SetupError(f"Cannot update WorkBuddy settings at {settings_file}: {error}") from error  # noqa: TRY003


def _merge_workbuddy_mcp(mcp_file: Path, *, server_url: str) -> None:
    """Register the PowerContext MCP server without dropping existing servers."""

    config = _load_json_object(
        mcp_file,
        invalid=lambda: SetupError(
            f"WorkBuddy MCP configuration at {mcp_file} must contain a JSON object with an mcpServers mapping."
        ),
        io_error=lambda error: SetupError(f"Cannot update WorkBuddy MCP configuration at {mcp_file}: {error}"),
    )
    servers = config.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise SetupError(  # noqa: TRY003
            f"WorkBuddy MCP configuration at {mcp_file} must contain a JSON object with an mcpServers mapping."
        )
    servers_dict = cast(dict[str, Any], servers)

    existing = servers_dict.get(WORKBUDDY_PLUGIN_NAME)
    entry = _workbuddy_mcp_entry(existing)
    headers = entry["headers"]
    authorization = _mcp_authorization(_authorization_values(headers), url=entry["url"], server_url=server_url)
    endpoint = server_url.rstrip("/") + "/mcp"
    if entry["url"] != endpoint:
        entry["url"] = f"${{{WORKBUDDY_SERVER_URL_ENV}:-{server_url}}}/mcp"
    if authorization is not None:
        entry["headers"] = {name: value for name, value in headers.items() if name.casefold() != "authorization"}
        entry["headers"]["Authorization"] = authorization
        if authorization != WORKBUDDY_MCP_AUTHORIZATION:
            # A URL variable could move the template to another Server, and the credential with it.
            entry["url"] = endpoint
    if isinstance(existing, dict):
        servers_dict[WORKBUDDY_PLUGIN_NAME] = {**cast(dict[str, Any], existing), **entry}
    else:
        servers_dict[WORKBUDDY_PLUGIN_NAME] = entry

    try:
        write_json(mcp_file, config)
    except OSError as error:
        raise SetupError(f"Cannot update WorkBuddy MCP configuration at {mcp_file}: {error}") from error  # noqa: TRY003


def _workbuddy_mcp_entry(existing: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "type": "http",
        "url": WORKBUDDY_MCP_URL,
        "headers": {"Authorization": WORKBUDDY_MCP_AUTHORIZATION},
        "description": WORKBUDDY_MCP_DESCRIPTION,
        "disabled": False,
    }
    if isinstance(existing, dict):
        entry["disabled"] = existing.get("disabled", False)
        existing_url = existing.get("url")
        if isinstance(existing_url, str) and existing_url.strip():
            entry["url"] = existing_url
        existing_headers = existing.get("headers")
        if isinstance(existing_headers, dict) and existing_headers:
            entry["headers"] = cast(dict[str, Any], existing_headers)
    return entry


def _authorization_values(headers: Any) -> list[Any]:
    """Return the values of every Authorization header, whatever the case of its name."""

    if not isinstance(headers, dict):
        return []
    return [value for name, value in headers.items() if name.casefold() == "authorization"]


def _mcp_server(url: str) -> str | None:
    """Return the Server written in the entry's URL, or None when the URL does not name one."""

    address = url.removeprefix(f"${{{WORKBUDDY_SERVER_URL_ENV}:-").removesuffix("}/mcp")
    try:
        return normalize_client_url(address).removesuffix("/mcp").rstrip("/")
    except ValueError:
        return None


def _mcp_authorization(current: list[Any], *, url: str, server_url: str) -> str | None:
    """Choose the Authorization header for the MCP entry, or None to keep the current one.

    The entry cannot refer to the saved credential, so setup copies the credential into it. A token given to this run
    replaces any header. A credential saved earlier replaces only what setup wrote, not the user's own header.
    """

    given = setup_authorization_value("workbuddy")
    if given is not None and given.strip():
        return normalize_authorization(given)
    path = credential_path("workbuddy")
    copied = stored_authorization(path)
    if any(value not in ("", WORKBUDDY_MCP_AUTHORIZATION, copied) for value in current):
        # The user wrote this header, or setup copied it from a record that is now missing or unusable. Setup cannot
        # tell which, so the header stays with the Server that the entry names.
        if _mcp_server(url) != _mcp_server(server_url):
            raise SetupError(  # noqa: TRY003
                f"Cannot switch WorkBuddy to {server_url}: the Authorization header of the PowerContext entry in "
                f"{workbuddy_home() / 'mcp.json'} is not the saved credential and may belong to another Server. "
                f"Try again with the new Server's token in {WORKBUDDY_AUTHORIZATION_ENV}, or remove that header first."
            )
        return None
    saved = read_stored_authorization(path, server_url=server_url).authorization
    if saved is None and copied in current:
        return WORKBUDDY_MCP_AUTHORIZATION  # The copy belongs to another Server.
    return saved


def require_replaceable_workbuddy_skill(target: Path) -> None:
    if target.exists() and not _owned_workbuddy_skill(target):
        raise SetupError(f"WorkBuddy Skill path {target} already exists and is not owned by PowerContext.")  # noqa: TRY003


def _owned_workbuddy_skill(path: Path) -> bool:
    try:
        payload = json.loads((path / WORKBUDDY_SKILL_MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return payload == {"schema": 1, "owner": "powercontext", "integration": "workbuddy"}


def _install_workbuddy_skill(plugin_dir: Path, skills_dir: Path, hooks_dir: Path) -> None:
    """Copy the powercontext-project-context Skill and resolve its hooks directory placeholder."""

    source = plugin_dir / WORKBUDDY_SKILLS_DIRNAME / WORKBUDDY_SKILL_NAME
    target = skills_dir / WORKBUDDY_SKILL_NAME
    try:
        skills_dir.mkdir(parents=True, exist_ok=True)
        refresh_skill(
            source,
            target,
            replacements={
                WORKBUDDY_PYTHON_PLACEHOLDER: _shell_argument(_python_executable()),
                WORKBUDDY_SCOPE_BINDING_PLACEHOLDER: _shell_argument((hooks_dir / WORKBUDDY_SCOPE_RESOLVER).as_posix()),
            },
        )
        write_if_changed(
            target / WORKBUDDY_SKILL_MANIFEST,
            (json.dumps({"schema": 1, "owner": "powercontext", "integration": "workbuddy"}, indent=2) + "\n").encode(
                "utf-8"
            ),
        )
    except OSError as error:
        raise SetupError(f"Cannot install PowerContext WorkBuddy skill at {target}: {error}") from error  # noqa: TRY003
    except GuidanceError as error:
        raise SetupError(str(error)) from error


def _upsert_powercontext_hook(matchers: list[Any], hooks_dir: Path, settings_file: Path) -> None:
    """Insert or update the PowerContext command hook inside the UserPromptSubmit matchers."""

    entry: dict[str, Any] = {
        "type": "command",
        "command": _workbuddy_hook_command(hooks_dir),
        "timeout": WORKBUDDY_HOOK_TIMEOUT,
        "statusMessage": WORKBUDDY_HOOK_STATUS_MESSAGE,
    }
    for matcher in matchers:
        if not isinstance(matcher, dict):
            raise SetupError(f"WorkBuddy settings at {settings_file} must contain a JSON object with a hooks mapping.")  # noqa: TRY003
        matcher_dict = cast(dict[str, Any], matcher)
        group = matcher_dict.get("hooks")
        if group is None:
            continue
        if not isinstance(group, list):
            raise SetupError(f"WorkBuddy settings at {settings_file} must contain a JSON object with a hooks mapping.")  # noqa: TRY003
        group_list = cast(list[Any], group)
        for index, existing in enumerate(group_list):
            if isinstance(existing, dict) and _is_powercontext_hook(cast(dict[str, Any], existing)):
                group_list[index] = {**cast(dict[str, Any], existing), **entry}
                return
    matchers.append({"hooks": [entry]})


def _drop_powercontext_hook(settings: dict[str, Any]) -> bool:
    """Remove PowerContext command hooks, and the matcher groups setup added once they are empty."""
    hooks = settings.get("hooks")
    matchers = hooks.get("UserPromptSubmit") if isinstance(hooks, dict) else None
    if not isinstance(matchers, list):
        return False
    changed = False
    kept: list[Any] = []
    for matcher in cast(list[Any], matchers):
        group = matcher.get("hooks") if isinstance(matcher, dict) else None
        if isinstance(group, list):
            remaining = [
                entry
                for entry in cast(list[Any], group)
                if not (isinstance(entry, dict) and _is_powercontext_hook(cast(dict[str, Any], entry)))
            ]
            if len(remaining) != len(group):
                changed = True
                if not remaining:
                    continue
                matcher["hooks"] = remaining
        kept.append(matcher)
    if changed:
        events = cast(dict[str, Any], hooks)
        if kept:
            events["UserPromptSubmit"] = kept
        else:  # Setup creates these containers when they are missing, so drop the ones that removal left empty.
            del events["UserPromptSubmit"]
            if not events:
                del settings["hooks"]
    return changed


def _workbuddy_hook_command(hooks_dir: Path) -> str:
    script = hooks_dir / WORKBUDDY_HOOK_DRIVER
    return f"{_shell_argument(_python_executable())} {_shell_argument(script.as_posix())}"


def _python_executable() -> str:
    return Path(sys.executable).as_posix()


def _shell_argument(value: str | Path) -> str:
    text = str(value)
    if os.name == "nt":
        return subprocess.list2cmdline([text])
    return shlex.quote(text)


def _is_powercontext_hook(entry: dict[str, Any]) -> bool:
    command = entry.get("command")
    return isinstance(command, str) and WORKBUDDY_HOOK_DRIVER in command


def _hooks_diagnostic(hooks_dir: Path) -> Diagnostic:
    missing_modules = [name for name in WORKBUDDY_HOOK_MODULES if not (hooks_dir / name).is_file()]
    if missing_modules or not (hooks_dir / WORKBUDDY_SCOPE_RESOLVER).is_file():
        return Diagnostic(
            status=DiagnosticStatus.FAILED,
            detail="PowerContext WorkBuddy hooks are not installed",
        )
    return Diagnostic(status=DiagnosticStatus.OK, detail=f"hooks installed in {hooks_dir}")


def _settings_diagnostic(settings_file: Path) -> Diagnostic:
    try:
        settings = json.loads(settings_file.read_text(encoding="utf-8")) if settings_file.exists() else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return Diagnostic(status=DiagnosticStatus.FAILED, detail=f"cannot read {settings_file}")
    if not isinstance(settings, dict):
        return Diagnostic(
            status=DiagnosticStatus.FAILED,
            detail="PowerContext WorkBuddy hook is not registered in settings.json",
        )
    if not _settings_have_powercontext_hook(cast(dict[str, Any], settings)):
        return Diagnostic(
            status=DiagnosticStatus.FAILED,
            detail="PowerContext WorkBuddy hook is not registered in settings.json",
        )
    return Diagnostic(status=DiagnosticStatus.OK, detail=str(settings_file))


def _mcp_diagnostic(mcp_file: Path, *, authorization: str | None) -> Diagnostic:
    try:
        config = json.loads(mcp_file.read_text(encoding="utf-8")) if mcp_file.exists() else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return Diagnostic(status=DiagnosticStatus.FAILED, detail=f"cannot read {mcp_file}")
    servers = config.get("mcpServers") if isinstance(config, dict) else None
    if not isinstance(servers, dict) or not isinstance(servers.get(WORKBUDDY_PLUGIN_NAME), dict):
        return Diagnostic(
            status=DiagnosticStatus.FAILED,
            detail="PowerContext WorkBuddy MCP server is not registered in mcp.json",
        )
    if servers[WORKBUDDY_PLUGIN_NAME].get("disabled") is True:
        return Diagnostic(DiagnosticStatus.FAILED, "PowerContext MCP is disabled; enable it in WorkBuddy")
    headers = _authorization_values(servers[WORKBUDDY_PLUGIN_NAME].get("headers"))
    if authorization is not None and headers != [authorization]:
        replaceable = all(value in ("", WORKBUDDY_MCP_AUTHORIZATION, authorization) for value in headers)
        return Diagnostic(
            DiagnosticStatus.FAILED,
            "the PowerContext entry in mcp.json does not contain the saved credential; "
            f"run powercontext setup workbuddy again{'' if replaceable else ' with the token to replace its header'}",
        )
    return Diagnostic(status=DiagnosticStatus.OK, detail=str(mcp_file))


def _saved_credential() -> AuthorizationResolution:
    """Resolve the credential saved for the Server that setup saved."""

    try:
        server_url = load_client_settings("workbuddy").get("server_url")
    except ValueError:  # The transport check reports settings that cannot be read.
        server_url = None
    if server_url is None:
        return AuthorizationResolution("not_configured", None)
    return read_stored_authorization(credential_path("workbuddy"), server_url=server_url)


def _skill_diagnostic(skill_file: Path) -> Diagnostic:
    if not skill_file.is_file() or not _owned_workbuddy_skill(skill_file.parent):
        return Diagnostic(status=DiagnosticStatus.FAILED, detail="PowerContext WorkBuddy skill is not installed")
    try:
        content = skill_file.read_text(encoding="utf-8")
    except OSError:
        return Diagnostic(status=DiagnosticStatus.FAILED, detail=f"cannot read {skill_file}")
    if WORKBUDDY_SCOPE_BINDING_PLACEHOLDER in content or WORKBUDDY_PYTHON_PLACEHOLDER in content:
        return Diagnostic(
            status=DiagnosticStatus.FAILED,
            detail="PowerContext WorkBuddy skill still contains an unresolved command placeholder",
        )
    return Diagnostic(status=DiagnosticStatus.OK, detail=str(skill_file.parent))


def _settings_have_powercontext_hook(settings: dict[str, Any]) -> bool:
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return False
    hooks_dict = cast(dict[str, Any], hooks)
    matchers = hooks_dict.get("UserPromptSubmit")
    if not isinstance(matchers, list):
        return False
    for matcher in cast(list[Any], matchers):
        if not isinstance(matcher, dict):
            continue
        group = cast(dict[str, Any], matcher).get("hooks")
        if not isinstance(group, list):
            continue
        if any(isinstance(entry, dict) and _is_powercontext_hook(cast(dict[str, Any], entry)) for entry in group):
            return True
    return False


def _load_json_object(
    path: Path,
    *,
    invalid: Callable[[], SetupError],
    io_error: Callable[[OSError], SetupError],
) -> dict[str, Any]:
    """Load a JSON object from disk, treating a missing file as an empty object."""

    try:
        payload = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except OSError as error:
        raise io_error(error) from error
    except (UnicodeError, json.JSONDecodeError) as error:
        raise invalid() from error
    if not isinstance(payload, dict):
        raise invalid()
    return cast(dict[str, Any], payload)


__all__ = ["WORKBUDDY_PLUGIN_NAME", "require_workbuddy_plugin", "workbuddy_home"]


class WorkBuddyInstaller:
    # The Hook decides whether POWERCONTEXT_CLIENT_SERVER_URL overrides the saved Server, so the installer checks it.
    checks_shared_server_url = True

    def install(self, source, *, connection=None):
        root = workbuddy_home()
        require_replaceable_workbuddy_skill(root / WORKBUDDY_SKILLS_DIRNAME / WORKBUDDY_SKILL_NAME)
        with source.package("workbuddy") as package:
            require_workbuddy_plugin(package)
            if connection is not None and not hook_uses_saved_connection(package / WORKBUDDY_HOOKS_DIRNAME):
                reject_shared_server_url(connection.server_url)
            hooks = root / WORKBUDDY_HOOKS_DIRNAME
            skill = root / WORKBUDDY_SKILLS_DIRNAME / WORKBUDDY_SKILL_NAME
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".powercontext-", dir=root) as temporary:
                staging = Path(temporary)
                staged_hooks, staged_skills = staging / "hooks", staging / "skills"
                if skill.exists():
                    shutil.copytree(skill, staged_skills / WORKBUDDY_SKILL_NAME, symlinks=True)
                settings_file = root / "settings.json"
                _install_hook_files(package, staged_hooks)
                _install_workbuddy_skill(package, staged_skills, hooks)
                candidate = staging / "settings.json"
                if settings_file.exists():
                    shutil.copy2(settings_file, candidate)
                _merge_workbuddy_settings(candidate, hooks)
                replacements = [
                    (staged_hooks / name, hooks / name) for name in (*WORKBUDDY_HOOK_MODULES, WORKBUDDY_SCOPE_RESOLVER)
                ]
                replacements.append((staged_skills / WORKBUDDY_SKILL_NAME, skill))
                publish(replacements, {settings_file: candidate.read_bytes()})
            return {
                "plugin": WORKBUDDY_PLUGIN_NAME,
                "plugin_path": str(root),
                "workbuddy_home": str(root),
                "hooks_dir": str(hooks),
                "data_dir": str(powercontext_data_dir()),
            }

    def configure(self, connection):
        if not (workbuddy_home() / "hooks" / WORKBUDDY_HOOK_MODULES[0]).is_file():
            raise SetupError("PowerContext is not installed in workbuddy; run powercontext setup workbuddy")  # noqa: TRY003
        root = workbuddy_home()
        if not hook_uses_saved_connection(root / WORKBUDDY_HOOKS_DIRNAME):
            reject_shared_server_url(connection.server_url)
        path = root / "mcp.json"
        with tempfile.TemporaryDirectory(prefix=".powercontext-", dir=root) as temporary:
            candidate = Path(temporary) / "mcp.json"
            if path.exists():
                shutil.copy2(path, candidate)
            _merge_workbuddy_mcp(candidate, server_url=connection.server_url)
            state = configure_connection(connection, writes={path: candidate.read_bytes()})
        return {"authorization_state": state}

    def remove(self) -> dict[str, Any]:
        """Remove the hook entry and files, MCP server, and owned Skill; keep other hooks and servers."""
        root = workbuddy_home()
        hooks, skill = root / WORKBUDDY_HOOKS_DIRNAME, root / WORKBUDDY_SKILLS_DIRNAME / WORKBUDDY_SKILL_NAME
        settings_file, mcp_file = root / "settings.json", root / "mcp.json"
        writes: dict[Path, bytes | None] = {}
        removed: list[str] = []
        settings = _load_json_object(
            settings_file,
            invalid=lambda: SetupError(f"WorkBuddy settings at {settings_file} must contain a JSON object."),
            io_error=lambda error: SetupError(f"Cannot read WorkBuddy settings at {settings_file}: {error}"),
        )
        if _drop_powercontext_hook(settings):
            writes[settings_file] = (json.dumps(settings, ensure_ascii=False, indent=2) + "\n").encode()
            removed.append(f"{settings_file} hooks.UserPromptSubmit PowerContext hook")
        config = _load_json_object(
            mcp_file,
            invalid=lambda: SetupError(f"WorkBuddy MCP configuration at {mcp_file} must contain a JSON object."),
            io_error=lambda error: SetupError(f"Cannot read WorkBuddy MCP configuration at {mcp_file}: {error}"),
        )
        servers = config.get("mcpServers")
        if isinstance(servers, dict) and servers.pop(WORKBUDDY_PLUGIN_NAME, None) is not None:
            if not servers:
                del config["mcpServers"]
            writes[mcp_file] = (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode()
            removed.append(f"{mcp_file} mcpServers.{WORKBUDDY_PLUGIN_NAME}")
        if _owned_workbuddy_skill(skill) and not skill.is_symlink():
            writes[skill] = None
            removed.append(str(skill))
        # The hooks directory is shared and its files carry no owner marker, so delete them by name only when the
        # hook entry, MCP server, Skill, or saved connection shows that PowerContext set this WorkBuddy up.
        if removed or load_client_settings("workbuddy"):
            for name in (*WORKBUDDY_HOOK_MODULES, WORKBUDDY_SCOPE_RESOLVER):
                if (hooks / name).is_file():
                    writes[hooks / name] = None
                    removed.append(str(hooks / name))
        publish(writes=writes)
        return {"removed": removed + remove_connection("workbuddy")}

    def verify(self) -> dict[str, Diagnostic]:
        """Collect diagnostics for the optional WorkBuddy integration."""

        home = workbuddy_home()
        hooks_dir = home / WORKBUDDY_HOOKS_DIRNAME
        skill_file = home / WORKBUDDY_SKILLS_DIRNAME / WORKBUDDY_SKILL_NAME / "SKILL.md"
        saved = _saved_credential()
        checks = {
            "hooks": _hooks_diagnostic(hooks_dir),
            "settings": _settings_diagnostic(home / "settings.json"),
            "mcp": _mcp_diagnostic(home / "mcp.json", authorization=saved.authorization),
            "skill": _skill_diagnostic(skill_file),
        }
        if saved.status in {"invalid", "unsafe_permissions"}:
            checks["authorization"] = Diagnostic(
                DiagnosticStatus.FAILED,
                f"the Hook ignores the saved credential ({saved.status}); "
                "run powercontext setup workbuddy again with the token",
            )
        elif (
            saved.authorization is not None
            and checks["hooks"].ok
            and not hook_uses_saved_connection(hooks_dir)
            and not os.environ.get(WORKBUDDY_AUTHORIZATION_ENV, "").strip()
        ):
            checks["authorization"] = Diagnostic(
                DiagnosticStatus.FAILED,
                "the installed Hook is too old to read the saved credential; run powercontext setup workbuddy again",
            )
        return checks
