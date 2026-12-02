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

"""Install and diagnose the native OpenCode PowerContext plugin."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from shutil import which
from typing import Any, cast
from urllib.error import URLError
from urllib.parse import urlparse
from urllib.request import url2pathname, urlopen
from uuid import uuid4

from powercontext.cli.guidance import HOST_GUIDANCE, SKILL_FILE, refresh_skill, write_if_changed
from powercontext.cli.installation import publish
from powercontext.cli.system import Diagnostic, DiagnosticStatus, SetupError
from powercontext.cli.transport import configure_connection, remove_connection
from powercontext.paths import powercontext_data_dir

OPENCODE_PLUGIN_NAME = "powercontext-opencode"
OPENCODE_PLUGIN_RELATIVE = Path(HOST_GUIDANCE["opencode"].plugin)
OPENCODE_BUNDLE = Path("lib") / "index.js"
OPENCODE_TUI_BUNDLE = Path("lib") / "tui.js"
OPENCODE_SKILL = SKILL_FILE
SKILL_MANIFEST = ".powercontext.json"
PLUGIN_MANIFEST = ".powercontext-opencode.json"
OPENCODE_TUI_USER = "OpenCode's TUI config"
MINIMUM_VERSION = (1, 18, 21)
_VERSION = re.compile(r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)")
_ACTIVATION_PROBE_PATH = "POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH"
_ACTIVATION_PROBE_NONCE = "POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE"
_ACTIVATION_PROBE_TIMEOUT = 15


def opencode_executable() -> str:
    """Return a subprocess-launchable OpenCode CLI path."""

    executable = which("opencode")
    if executable is None:
        raise SetupError("OpenCode CLI is not installed or is not on PATH.")  # noqa: TRY003
    return executable


def _version() -> str:
    value = _run_opencode("--version").strip()
    match = _VERSION.match(value)
    if match is None:
        raise SetupError(f"`{' '.join([opencode_executable(), '--version'])}` returned an invalid version")  # noqa: TRY003
    current = tuple(int(match.group(name)) for name in ("major", "minor", "patch"))
    if current[0] != 1 or current < MINIMUM_VERSION:
        raise SetupError(  # noqa: TRY003
            f"OpenCode v{value} is unsupported; PowerContext requires OpenCode v1.18.21 or newer in the 1.x line."
        )
    return value


def require_complete_plugin(path: Path) -> None:
    if (
        not (path / OPENCODE_BUNDLE).is_file()
        or not (path / OPENCODE_TUI_BUNDLE).is_file()
        or not (path / OPENCODE_SKILL).is_file()
    ):
        raise SetupError(  # noqa: TRY003
            f"PowerContext OpenCode plugin at {path} is missing lib/index.js, lib/tui.js, or powercontext-project-context Skill."
        )


def opencode_config_dir() -> Path:
    output = _run_opencode("debug", "paths")
    for line in output.splitlines():
        key, separator, value = line.strip().partition(" ")
        if key == "config" and separator and value.strip():
            return Path(value.strip()).expanduser().resolve()
    raise SetupError(f"`{' '.join([opencode_executable(), 'debug', 'paths'])}` returned no config path")  # noqa: TRY003


def require_replaceable_skill(target: Path) -> None:
    if target.exists() and not _owned_skill(target):
        raise SetupError(f"OpenCode Skill path {target} already exists and is not owned by PowerContext.")  # noqa: TRY003


def require_replaceable_plugin(target: Path) -> None:
    if target.exists() and not _owned_plugin(target):
        raise SetupError(f"OpenCode plugin path {target} already exists and is not owned by PowerContext.")  # noqa: TRY003


def _stage_skill(source: Path, target: Path, staging: Path) -> None:
    if target.exists():
        shutil.copytree(target, staging)
    refresh_skill(source, staging)
    write_if_changed(
        staging / SKILL_MANIFEST,
        (json.dumps({"schema": 1, "owner": "powercontext", "integration": "opencode"}, indent=2) + "\n").encode(
            "utf-8"
        ),
    )


def _owned_skill(path: Path) -> bool:
    try:
        payload = json.loads((path / SKILL_MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return payload == {"schema": 1, "owner": "powercontext", "integration": "opencode"}


def _plugin_manifest_path(path: Path) -> Path:
    return path.parent / PLUGIN_MANIFEST


def _owned_plugin(path: Path) -> bool:
    try:
        payload = json.loads(_plugin_manifest_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(payload, dict) and {key: value for key, value in payload.items() if key != "memory_protocol"} == {
        "schema": 1,
        "owner": "powercontext",
        "integration": "opencode-plugin",
    }


def _tui_config_path(config_dir: Path) -> Path:
    for name in ("tui.json", "tui.jsonc"):
        candidate = config_dir / name
        if candidate.is_file():
            return candidate
    return config_dir / "tui.json"


def _tui_entry_path(entry: object) -> Path | None:
    spec = entry[0] if isinstance(entry, list) and entry else entry
    if not isinstance(spec, str):
        return None
    try:
        parsed = urlparse(spec)
        if parsed.scheme == "file":
            authority = f"//{parsed.netloc}" if parsed.netloc else ""
            raw = url2pathname(f"{authority}{parsed.path}")
        else:
            raw = spec
        return Path(raw).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _owns_tui_entry(entry: object, *, target: Path) -> bool:
    """Return whether one ``tui.json`` plugin entry belongs to this installation."""

    path = _tui_entry_path(entry)
    if path is None:
        return False
    if path == target or path.name in {f"{OPENCODE_PLUGIN_NAME}-tui.js", f"{OPENCODE_PLUGIN_NAME}.tui.js"}:
        return True
    if path.name != OPENCODE_TUI_BUNDLE.name:
        return False
    if HOST_GUIDANCE["opencode"].recognizes(path.parent.parent):
        return True
    return _is_opencode_checkout_entry(path)


def _is_opencode_checkout_entry(path: Path) -> bool:
    """Recognize a stale TUI bundle from a remote checkout, deleted or not."""

    root = (powercontext_data_dir() / "checkouts" / "opencode").resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _read_tui_config(config_path: Path) -> tuple[dict[str, object], list[object]]:
    if config_path.exists():
        payload = json.loads(_strip_jsonc(config_path.read_text(encoding="utf-8")))
    else:
        payload = {"$schema": "https://opencode.ai/tui.json"}
    if not isinstance(payload, dict):
        raise TypeError
    typed_payload = cast(dict[str, object], payload)
    plugins_value = typed_payload.setdefault("plugin", [])
    if not isinstance(plugins_value, list):
        raise TypeError
    plugins = cast(list[object], plugins_value)
    return typed_payload, plugins


def _copy_string(text: str, start: int) -> int:
    length = len(text)
    end = start + 1
    while end < length:
        if text[end] == "\\":
            end += 2
            continue
        if text[end] == '"':
            return end + 1
        end += 1
    return length


def _skip_jsonc_space(text: str, index: int) -> int:
    """Advance past whitespace and comments to the next significant character."""

    length = len(text)
    while index < length:
        character = text[index]
        if character.isspace():
            index += 1
            continue
        if character == "/" and index + 1 < length:
            if text[index + 1] == "/":
                newline = text.find("\n", index + 2)
                index = length if newline == -1 else newline + 1
                continue
            if text[index + 1] == "*":
                end = text.find("*/", index + 2)
                index = length if end == -1 else end + 2
                continue
        break
    return index


def _matching_bracket(text: str, start: int) -> int | None:
    """Return the index of the ``]`` that closes the array opened at ``start``."""

    depth = 0
    index = start
    length = len(text)
    while index < length:
        character = text[index]
        if character == '"':
            index = _copy_string(text, index)
            continue
        if character == "/" and index + 1 < length and text[index + 1] in "/*":
            index = _skip_jsonc_space(text, index)
            continue
        if character in "[{":
            depth += 1
        elif character in "]}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _plugin_array_span(text: str) -> tuple[int, int, int] | None:
    """Locate the top-level ``"plugin"`` member in the original JSONC text: its key's start and its array's span."""

    index = 0
    depth = 0
    length = len(text)
    while index < length:
        character = text[index]
        if character == '"':
            end = _copy_string(text, index)
            if depth == 1 and text[index:end] == '"plugin"':
                cursor = _skip_jsonc_space(text, end)
                if cursor < length and text[cursor] == ":":
                    cursor = _skip_jsonc_space(text, cursor + 1)
                    if cursor < length and text[cursor] == "[":
                        close = _matching_bracket(text, cursor)
                        if close is not None:
                            return index, cursor, close + 1
            index = end
            continue
        if character == "/" and index + 1 < length and text[index + 1] in "/*":
            index = _skip_jsonc_space(text, index)
            continue
        if character in "[{":
            depth += 1
        elif character in "}]":
            depth -= 1
        index += 1
    return None


def _rewrite_jsonc_plugin_array(text: str, plugins: list[object]) -> str | None:
    """Replace only the plugin array so surrounding JSONC comments survive."""

    span = _plugin_array_span(text)
    if span is None:
        return None
    key, start, end = span
    serialized = json.dumps(plugins, indent=2)
    indent = ""
    line_start = text.rfind("\n", 0, key) + 1
    candidate = text[line_start:key]
    if candidate and not candidate.strip():
        indent = candidate
    if indent:
        serialized = serialized.replace("\n", f"\n{indent}")
    return f"{text[:start]}{serialized}{text[end:]}"


def _drop_jsonc_plugin_member(text: str) -> str | None:
    """Delete the top-level ``"plugin"`` member so surrounding JSONC comments survive, or None when unsure how."""

    span = _plugin_array_span(text)
    if span is None:
        return None
    key, start, end = span
    after = _skip_jsonc_space(text, end)
    if after < len(text) and text[after] == ",":
        following = after + 1
        while following < len(text) and text[following].isspace():
            following += 1
        if following < len(text) and text[following] != "}":
            return text[:key] + text[following:]  # The next member takes over this one's indentation.
        start = after + 1  # A trailing comma: drop it with the member, as for the last member.
    else:
        start = end
    before = key
    while before > 0 and text[before - 1].isspace():
        before -= 1
    if before > 0 and text[before - 1] == ",":
        return text[: before - 1] + text[start:]
    if before > 0 and text[before - 1] == "{":
        return text[:before] + text[start:]
    return None


def _checked_jsonc(text: str | None, payload: dict[str, object]) -> str | None:
    """Return a rewritten config only when it parses to exactly ``payload``, so no edit writes broken or lossy JSONC."""

    if text is None:
        return None
    try:
        return text if json.loads(_strip_jsonc(text)) == payload else None
    except ValueError:
        return None


def _without_tui_entries(config_path: Path, payload: dict[str, object], kept: list[object]) -> str:
    """Return the TUI config with only the ``kept`` plugin entries, edited in place so its comments survive.

    Each edit must parse back to exactly the intended config. Removal drops the plugin array once it is empty, as setup
    creates it when it is missing; failing that, the array stays empty; failing that, plain JSON is rewritten.
    """
    original = config_path.read_text(encoding="utf-8")
    payload["plugin"] = kept
    text = _checked_jsonc(_rewrite_jsonc_plugin_array(original, kept), payload)
    if not kept:
        del payload["plugin"]
        text = _checked_jsonc(_drop_jsonc_plugin_member(original), payload) or text
    if text is not None:
        return text
    try:
        json.loads(original)
    except ValueError:  # Rewriting this JSONC file as plain JSON would drop its comments.
        raise SetupError(  # noqa: TRY003
            f"Cannot remove PowerContext's entries from {config_path} without losing its comments; "
            "remove them from its plugin array by hand, then run the removal again."
        ) from None
    return json.dumps(payload, indent=2) + "\n"


def _strip_jsonc(text: str) -> str:
    # OpenCode accepts tui.jsonc, so comments and trailing commas are valid user
    # configuration. Strings are copied verbatim so "http://..." survives.
    without_comments: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        character = text[index]
        if character == '"':
            end = _copy_string(text, index)
            without_comments.append(text[index:end])
            index = end
            continue
        if character == "/" and index + 1 < length and text[index + 1] == "/":
            newline = text.find("\n", index)
            index = length if newline == -1 else newline
            continue
        if character == "/" and index + 1 < length and text[index + 1] == "*":
            end = text.find("*/", index + 2)
            without_comments.append(" ")
            index = length if end == -1 else end + 2
            continue
        without_comments.append(character)
        index += 1
    stripped = "".join(without_comments)

    without_trailing_commas: list[str] = []
    index = 0
    length = len(stripped)
    while index < length:
        character = stripped[index]
        if character == '"':
            end = _copy_string(stripped, index)
            without_trailing_commas.append(stripped[index:end])
            index = end
            continue
        if character == ",":
            ahead = index + 1
            while ahead < length and stripped[ahead] in " \t\r\n":
                ahead += 1
            if ahead < length and stripped[ahead] in "}]":
                index += 1
                continue
        without_trailing_commas.append(character)
        index += 1
    return "".join(without_trailing_commas)


def checkout_links() -> tuple[list[tuple[str, Path]], list[str]]:
    """Name the paths that OpenCode's TUI plugin entries load, and a config that can't be located or read.

    Only the OpenCode CLI reports its configuration directory, so OpenCode is consulted whenever that CLI is on
    ``PATH``, whether or not PowerContext's OpenCode connection is still saved. Without the CLI, a saved connection
    makes the config count as one that can't be located; with neither, there is no OpenCode to consult.
    """
    from powercontext.client.transport_policy import load_client_settings

    if which("opencode") is None:
        with suppress(ValueError):  # An unreadable Client configuration can't rule OpenCode out.
            if not load_client_settings("opencode"):
                return [], []
    try:
        config_path = _tui_config_path(opencode_config_dir())
    except SetupError as error:
        return [], [f"OpenCode's TUI config could not be located ({str(error).rstrip('.')})"]
    try:
        _, plugins = _read_tui_config(config_path)
    except (OSError, TypeError, ValueError):
        return [], [f"the OpenCode TUI config {config_path} could not be read"]
    return [(OPENCODE_TUI_USER, path) for entry in plugins if (path := _tui_entry_path(entry)) is not None], []


def _prepare_tui_config(config_dir: Path, plugin_path: Path) -> tuple[Path, str | None]:
    config_path = _tui_config_path(config_dir)
    try:
        payload, plugins = _read_tui_config(config_path)
    except (OSError, TypeError, ValueError) as error:
        raise SetupError(f"Cannot run {' '.join(['read', 'OpenCode', 'TUI config'])}: {error}") from error  # noqa: TRY003
    target = plugin_path.resolve()
    resolved = [entry for entry in plugins if not _owns_tui_entry(entry, target=target)]
    if not any(_tui_entry_path(entry) == target for entry in resolved):
        resolved.append(str(target))
    if resolved == plugins:
        return config_path, None
    payload["plugin"] = resolved
    if config_path.exists():
        original = config_path.read_text(encoding="utf-8")
        rewritten = _checked_jsonc(_rewrite_jsonc_plugin_array(original, resolved), payload)
        if rewritten is not None:
            return config_path, rewritten
    return config_path, json.dumps(payload, indent=2) + "\n"


def _configured_plugin(output: str) -> bool:
    payload = _debug_config_payload(output)
    if payload is None:
        return False
    plugins = payload.get("plugin") if isinstance(payload, dict) else None
    if not isinstance(plugins, list):
        return False
    for entry in plugins:
        spec = entry[0] if isinstance(entry, list) and entry else entry
        if not isinstance(spec, str):
            continue
        parsed = urlparse(spec)
        if parsed.scheme == "file":
            authority = f"//{parsed.netloc}" if parsed.netloc else ""
            path = Path(url2pathname(f"{authority}{parsed.path}"))
        else:
            path = Path(spec)
        if HOST_GUIDANCE["opencode"].recognizes(path) or HOST_GUIDANCE["opencode"].recognizes(path.parent):
            return True
    return False


def _debug_config_payload(output: str) -> dict[str, object] | None:
    """Extract OpenCode's config when a loaded plugin writes to stdout first."""

    decoder = json.JSONDecoder()
    for index, character in enumerate(output):
        if character != "{":
            continue
        try:
            payload, _ = decoder.raw_decode(output, index)
        except ValueError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("plugin"), list):
            return payload
    return None


def _probe_plugin_activation() -> bool:
    token = uuid4().hex
    with tempfile.TemporaryDirectory(prefix="powercontext-opencode-probe-") as directory:
        path = Path(directory) / "active"
        port = _available_local_port()
        command = [
            opencode_executable(),
            "serve",
            "--hostname",
            "127.0.0.1",
            "--port",
            str(port),
        ]
        try:
            # `debug config` only resolves configuration and does not load plugins.
            # Start a short-lived headless server so OpenCode initializes the plugin
            # lifecycle without creating a session or invoking a model.
            _run_opencode_probe(
                command,
                {
                    _ACTIVATION_PROBE_PATH: str(path),
                    _ACTIVATION_PROBE_NONCE: token,
                },
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise SetupError(f"Cannot run {' '.join(command)}: {error}") from error  # noqa: TRY003
        try:
            activated = path.read_text(encoding="utf-8") == token
        except OSError:
            activated = False
    return activated


def _run_opencode_probe(command: list[str], env: dict[str, str]) -> None:
    process: subprocess.Popen[str] | None = None
    try:
        process = subprocess.Popen(  # noqa: S603 - command uses the fixed OpenCode executable and literal arguments.
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            env=os.environ | env,
        )
        port = int(command[command.index("--port") + 1])
        deadline = time.monotonic() + _ACTIVATION_PROBE_TIMEOUT
        probe_path = Path(env[_ACTIVATION_PROBE_PATH])
        nonce = env[_ACTIVATION_PROBE_NONCE]
        while time.monotonic() < deadline:
            if probe_path.exists():
                try:
                    if probe_path.read_text(encoding="utf-8") == nonce:
                        return
                except OSError:
                    pass
            if process.poll() is not None:
                return
            try:
                with urlopen(f"http://127.0.0.1:{port}/session", timeout=1) as response:
                    response.read(1)
            except (OSError, URLError):
                pass
            time.sleep(0.05)
        raise subprocess.TimeoutExpired(command, _ACTIVATION_PROBE_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        raise SetupError(f"Cannot run {' '.join(command)}: {error}") from error  # noqa: TRY003
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def _available_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _run_opencode(*arguments: str, env: dict[str, str] | None = None) -> str:
    command = [opencode_executable(), *arguments]
    try:
        completed = subprocess.run(  # noqa: S603 - arguments are passed directly to the fixed OpenCode executable.
            command,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            env=None if env is None else os.environ | env,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SetupError(f"Cannot run {' '.join(command)}: {error}") from error  # noqa: TRY003
    if completed.returncode != 0:
        detail = (
            (completed.stderr or "").strip() or (completed.stdout or "").strip() or f"exit code {completed.returncode}"
        )
        raise SetupError(f"`{' '.join(command)}` failed: {detail}")  # noqa: TRY003
    return completed.stdout or ""


__all__ = ["OPENCODE_PLUGIN_NAME", "opencode_config_dir", "opencode_executable", "require_complete_plugin"]


class OpenCodeInstaller:
    def install(self, source):
        from powercontext.cli.memory_protocol import read_plugin_memory_protocol

        opencode_executable()
        _version()
        root = opencode_config_dir()
        with source.package("opencode", linked=True) as package:
            require_complete_plugin(package)
            plugin = root / "plugins" / f"{OPENCODE_PLUGIN_NAME}.js"
            legacy = plugin.with_name(f"{OPENCODE_PLUGIN_NAME}-tui.js")
            skill = root / "skills" / "powercontext-project-context"
            require_replaceable_plugin(plugin)
            require_replaceable_plugin(legacy)
            require_replaceable_skill(skill)
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".powercontext-", dir=root) as temporary:
                candidate = Path(temporary) / "skill"
                _stage_skill(package / OPENCODE_SKILL.parent, skill, candidate)
                writes = {
                    _plugin_manifest_path(plugin): (
                        json.dumps(
                            {
                                "schema": 1,
                                "owner": "powercontext",
                                "integration": "opencode-plugin",
                                "memory_protocol": read_plugin_memory_protocol(package),
                            },
                            indent=2,
                        )
                        + "\n"
                    ).encode(),
                    plugin: (package / OPENCODE_BUNDLE).read_bytes(),
                    legacy: None,
                }
                tui_path, text = _prepare_tui_config(root, package / OPENCODE_TUI_BUNDLE)
                if text is not None:
                    writes[tui_path] = text.encode()
                publish([(candidate, skill)], writes)
            return {
                "plugin": OPENCODE_PLUGIN_NAME,
                "plugin_path": str(package),
                "skill_path": str(skill),
                "data_dir": str(powercontext_data_dir()),
            }

    def configure(self, connection):
        if not (opencode_config_dir() / "plugins" / f"{OPENCODE_PLUGIN_NAME}.js").is_file():
            raise SetupError("PowerContext is not installed in opencode; run powercontext setup opencode")  # noqa: TRY003
        return {"authorization_state": configure_connection(connection)}

    def remove(self) -> dict[str, Any]:
        """Delete the owned plugin, manifest, and Skill, drop PowerContext TUI entries, and forget the connection."""
        from powercontext.cli.git_source import retained_checkouts

        try:
            root = opencode_config_dir()
        except SetupError as error:
            # OpenCode may already be uninstalled; PowerContext's own state must still be removable.
            return {
                "removed": remove_connection("opencode"),
                "host_registration": "not_checked",
                "notes": [
                    f"Cannot locate OpenCode's configuration directory ({str(error).rstrip('.')}), so the PowerContext "
                    "plugin, Skill, and TUI entries there, and any source checkout they load, were not removed; run "
                    "`powercontext setup opencode --remove` again once the OpenCode CLI works, or delete them by hand. "
                    "Until then, removing another agent can't see these TUI entries and may delete a checkout they load."
                ],
            }
        plugin = root / "plugins" / f"{OPENCODE_PLUGIN_NAME}.js"
        skill = root / "skills" / "powercontext-project-context"
        writes: dict[Path, bytes | None] = {}
        notes: list[str] = []
        if _owned_plugin(plugin):
            for path in (plugin, plugin.with_name(f"{OPENCODE_PLUGIN_NAME}-tui.js"), _plugin_manifest_path(plugin)):
                if path.is_file() or path.is_symlink():
                    writes[path] = None
        if _owned_skill(skill) and not skill.is_symlink():
            writes[skill] = None
        config_path = _tui_config_path(root)
        if config_path.exists():
            try:
                payload, plugins = _read_tui_config(config_path)
            except (OSError, TypeError, ValueError) as error:
                raise SetupError(f"Cannot read OpenCode TUI config at {config_path}: {error}") from error  # noqa: TRY003
            owned = [entry for entry in plugins if _owns_tui_entry(entry, target=plugin)]
            if owned:
                kept = [entry for entry in plugins if entry not in owned]
                writes[config_path] = _without_tui_entries(config_path, payload, kept).encode()
                # The OpenCode reader runs before the config is rewritten, so the entries that stay keep their checkout.
                unused, notes = retained_checkouts(
                    (OPENCODE_TUI_USER, path) for entry in owned if (path := _tui_entry_path(entry)) is not None
                )
                writes.update(dict.fromkeys(unused))
        publish(writes=writes)
        removed = [f"{config_path} plugin" if path == config_path else str(path) for path in writes]
        return {"removed": removed + remove_connection("opencode"), "notes": notes}

    def verify(self) -> dict[str, Diagnostic]:
        """Collect model-free diagnostics for the optional OpenCode integration."""

        try:
            executable = opencode_executable()
            actual = _version()
        except SetupError as error:
            return {
                "opencode": Diagnostic(status=DiagnosticStatus.FAILED, detail=str(error)),
                "plugin": Diagnostic(
                    status=DiagnosticStatus.SKIPPED, detail="not checked because OpenCode is unavailable"
                ),
                "skill": Diagnostic(
                    status=DiagnosticStatus.SKIPPED, detail="not checked because OpenCode is unavailable"
                ),
            }
        try:
            config_dir = opencode_config_dir()
            configured = _configured_plugin(_run_opencode("debug", "config")) or _owned_plugin(
                config_dir / "plugins" / f"{OPENCODE_PLUGIN_NAME}.js"
            )
            # Without a configured plugin nothing can write the activation file, so the probe
            # would only wait for its timeout.
            activated = configured and _probe_plugin_activation()
        except SetupError as error:
            return {
                "opencode": Diagnostic(status=DiagnosticStatus.OK, detail=f"{executable} ({actual})"),
                "plugin": Diagnostic(status=DiagnosticStatus.FAILED, detail=str(error)),
                "skill": Diagnostic(
                    status=DiagnosticStatus.SKIPPED, detail="not checked because config is unavailable"
                ),
            }
        from powercontext.cli.memory_protocol import installed_memory_protocol

        try:
            manifest = json.loads(
                _plugin_manifest_path(config_dir / "plugins" / f"{OPENCODE_PLUGIN_NAME}.js").read_text()
            )
            protocol = manifest.get("memory_protocol") if isinstance(manifest, dict) else None
        except (OSError, ValueError):
            protocol = None
        skill = config_dir / "skills" / "powercontext-project-context"
        skill_ok = _owned_skill(skill) and (skill / "SKILL.md").is_file()
        return {
            "opencode": Diagnostic(status=DiagnosticStatus.OK, detail=f"{executable} ({actual})"),
            "plugin_memory_protocol": installed_memory_protocol(protocol, "opencode"),
            "plugin": Diagnostic(
                status=DiagnosticStatus.OK if configured and activated else DiagnosticStatus.FAILED,
                detail=(
                    f"{OPENCODE_PLUGIN_NAME} is configured and active"
                    if configured and activated
                    else (
                        "PowerContext OpenCode plugin is configured but did not activate"
                        if configured
                        else "PowerContext OpenCode plugin is not configured"
                    )
                ),
            ),
            "skill": Diagnostic(
                status=DiagnosticStatus.OK if skill_ok else DiagnosticStatus.FAILED,
                detail=(str(skill) if skill_ok else "PowerContext OpenCode Skill is not installed"),
            ),
        }
