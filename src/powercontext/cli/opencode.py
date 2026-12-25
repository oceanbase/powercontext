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

import base64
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
from urllib.request import Request, url2pathname, urlopen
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
# The files setup copies into the OpenCode 2 plugin directory. The manifest records the files it copied there only
# while setup owns that directory, so a directory of the same name that setup did not create is never replaced or
# deleted, and a release that copies other files still recognizes a directory an earlier release created.
PLUGIN_DIRECTORY_FILES = ("index.js", "tui.js")
OPENCODE_TUI_USER = "OpenCode's TUI config"
# The oldest supported release of each OpenCode major line. OpenCode 1 loads the plugin file and the tui.json entry;
# OpenCode 2 loads a plugin directory that holds both parts, through the same bundles' V2 entrypoints.
MINIMUM_VERSIONS = {1: (1, 18, 21), 2: (2, 4, 1)}
_SUPPORTED = "v1.18.21 or newer in the 1.x line, or v2.4.1 or newer in the 2.x line"
# OpenCode 1 prints the bare version; OpenCode 2 prints `opencode v2.4.1`.
_VERSION = re.compile(r"^(?:opencode\s+)?v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)")
_ACTIVATION_PROBE_PATH = "POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH"
_ACTIVATION_PROBE_NONCE = "POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE"
_ACTIVATION_PROBE_TIMEOUT = 15
_OPENCODE_PASSWORD = "OPENCODE_PASSWORD"  # noqa: S105 - the name of OpenCode 2's server password variable.


def opencode_executable() -> str:
    """Return a subprocess-launchable OpenCode CLI path."""

    executable = which("opencode")
    if executable is None:
        raise SetupError("OpenCode CLI is not installed or is not on PATH.")  # noqa: TRY003
    return executable


def _version() -> str:
    """Return the installed OpenCode version as ``major.minor.patch``, rejecting an unsupported release."""

    output = _run_opencode("--version").strip()
    match = _VERSION.match(output)
    if match is None:
        raise SetupError(f"`{' '.join([opencode_executable(), '--version'])}` returned an invalid version")  # noqa: TRY003
    current = tuple(int(match.group(name)) for name in ("major", "minor", "patch"))
    value = ".".join(str(part) for part in current)
    minimum = MINIMUM_VERSIONS.get(current[0])
    if minimum is None or current < minimum:
        raise SetupError(f"OpenCode v{value} is unsupported; PowerContext requires OpenCode {_SUPPORTED}.")  # noqa: TRY003
    return value


def _major(version: str) -> int:
    return int(version.split(".", 1)[0])


def _plugin_file(root: Path) -> Path:
    """The OpenCode 1 server plugin, which OpenCode 1 discovers as one file."""

    return root / "plugins" / f"{OPENCODE_PLUGIN_NAME}.js"


def _plugin_directory(root: Path) -> Path:
    """The OpenCode 2 plugin directory, whose ``index.js`` and ``tui.js`` OpenCode 2 loads as one plugin.

    OpenCode 2 also loads a plugin file it finds beside it, and OpenCode 1 ignores directories, so each layout is
    installed only for its own major version.
    """
    return root / "plugins" / OPENCODE_PLUGIN_NAME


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


def _plugin_manifest(path: Path) -> dict[str, object] | None:
    """The PowerContext manifest beside ``path``, or None when setup did not write one."""
    try:
        payload = json.loads(_plugin_manifest_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    identity = {key: value for key, value in payload.items() if key not in {"memory_protocol", "plugin_directory"}}
    return payload if identity == {"schema": 1, "owner": "powercontext", "integration": "opencode-plugin"} else None


def _owned_plugin(path: Path) -> bool:
    return _plugin_manifest(path) is not None


def _installed_plugin_files(directory: Path) -> tuple[str, ...] | None:
    """The files setup copied into this OpenCode 2 plugin directory, or None when setup did not create it."""
    manifest = _plugin_manifest(directory)
    recorded = manifest.get("plugin_directory") if manifest is not None else None
    if not isinstance(recorded, list) or not recorded or not directory.is_dir() or directory.is_symlink():
        return None
    # Only plain file names, so a manifest can never point setup or removal outside the directory. On Windows a colon
    # names a drive (`D:x.js`) or an alternate data stream (`index.js:x`).
    names = tuple(
        name
        for name in recorded
        if isinstance(name, str) and name not in {"", ".", ".."} and not any(mark in name for mark in "/\\:")
    )
    return names if len(names) == len(recorded) == len(set(names)) else None


def _owned_plugin_directory(directory: Path) -> bool:
    return _installed_plugin_files(directory) is not None


def _require_replaceable_plugin_directory(directory: Path) -> None:
    if not (directory.exists() or directory.is_symlink()):
        return
    installed = _installed_plugin_files(directory)
    if installed is None:
        raise SetupError(  # noqa: TRY003
            f"OpenCode plugin path {directory} already exists and is not owned by PowerContext. "
            "Move or delete it, then run setup again."
        )
    # A file the user added under a name that this release now installs would otherwise be overwritten.
    added = sorted(
        name
        for name in PLUGIN_DIRECTORY_FILES
        if name not in installed and ((directory / name).exists() or (directory / name).is_symlink())
    )
    if added:
        raise SetupError(  # noqa: TRY003
            f"OpenCode plugin directory {directory} holds {', '.join(added)}, which PowerContext did not install; "
            "move it out of the directory and run setup again."
        )


def _plugin_directory_removal(directory: Path) -> tuple[dict[Path, bytes | None], list[str]]:
    """Plan the removal of the OpenCode 2 plugin directory, deleting only what setup put there."""
    installed = _installed_plugin_files(directory)
    if installed is None:
        return {}, []
    others = sorted(entry.name for entry in directory.iterdir() if entry.name not in installed)
    if not others:
        return {directory: None}, []
    owned = [directory / name for name in installed]
    note = f"Kept {directory} because it holds files that PowerContext did not install: {', '.join(others)}."
    return dict.fromkeys(path for path in owned if path.exists() or path.is_symlink()), [note]


def _tui_config_path(config_dir: Path) -> Path:
    for name in ("tui.json", "tui.jsonc"):
        candidate = config_dir / name
        if candidate.is_file():
            return candidate
    return config_dir / "tui.json"


def _tui_configs(config_dir: Path) -> list[tuple[Path, str]]:
    """Each terminal config that lists TUI plugins, with the member that lists them.

    OpenCode 1 reads ``tui.json``'s ``plugin``. OpenCode 2 reads ``cli.json``'s ``plugins``, and its first start copies
    the ``tui.json`` entries there.
    """
    return [(_tui_config_path(config_dir), "plugin"), (config_dir / "cli.json", "plugins")]


def _tui_entry_path(entry: object) -> Path | None:
    # OpenCode 2 rewrites tui.json's ``[spec, options]`` entries as ``{"package": spec, "options": ...}`` in cli.json.
    if isinstance(entry, dict):
        spec = entry.get("package")
    elif isinstance(entry, list) and entry:
        spec = entry[0]
    else:
        spec = entry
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


def _read_tui_config(config_path: Path, key: str = "plugin") -> tuple[dict[str, object], list[object]]:
    if config_path.exists():
        payload = json.loads(_strip_jsonc(config_path.read_text(encoding="utf-8")))
    else:
        payload = {"$schema": "https://opencode.ai/tui.json"}
    if not isinstance(payload, dict):
        raise TypeError
    typed_payload = cast(dict[str, object], payload)
    plugins_value = typed_payload.setdefault(key, [])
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


def _plugin_array_span(text: str, key: str = "plugin") -> tuple[int, int, int] | None:
    """Locate the top-level ``key`` member in the original JSONC text: its key's start and its array's span."""

    quoted = json.dumps(key)
    index = 0
    depth = 0
    length = len(text)
    while index < length:
        character = text[index]
        if character == '"':
            end = _copy_string(text, index)
            if depth == 1 and text[index:end] == quoted:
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


def _rewrite_jsonc_plugin_array(text: str, plugins: list[object], key: str = "plugin") -> str | None:
    """Replace only the plugin array so surrounding JSONC comments survive."""

    span = _plugin_array_span(text, key)
    if span is None:
        return None
    member, start, end = span
    serialized = json.dumps(plugins, indent=2)
    indent = ""
    line_start = text.rfind("\n", 0, member) + 1
    candidate = text[line_start:member]
    if candidate and not candidate.strip():
        indent = candidate
    if indent:
        serialized = serialized.replace("\n", f"\n{indent}")
    return f"{text[:start]}{serialized}{text[end:]}"


def _drop_jsonc_plugin_member(text: str, key: str = "plugin") -> str | None:
    """Delete the top-level ``key`` member so surrounding JSONC comments survive, or None when unsure how."""

    span = _plugin_array_span(text, key)
    if span is None:
        return None
    member, start, end = span
    after = _skip_jsonc_space(text, end)
    if after < len(text) and text[after] == ",":
        following = after + 1
        while following < len(text) and text[following].isspace():
            following += 1
        if following < len(text) and text[following] != "}":
            return text[:member] + text[following:]  # The next member takes over this one's indentation.
        start = after + 1  # A trailing comma: drop it with the member, as for the last member.
    else:
        start = end
    before = member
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


def _without_tui_entries(config_path: Path, payload: dict[str, object], kept: list[object], key: str = "plugin") -> str:
    """Return the TUI config with only the ``kept`` plugin entries, edited in place so its comments survive.

    Each edit must parse back to exactly the intended config. Removal drops the plugin array once it is empty, as setup
    creates it when it is missing; failing that, the array stays empty; failing that, plain JSON is rewritten.
    """
    original = config_path.read_text(encoding="utf-8")
    payload[key] = kept
    text = _checked_jsonc(_rewrite_jsonc_plugin_array(original, kept, key), payload)
    if not kept:
        del payload[key]
        text = _checked_jsonc(_drop_jsonc_plugin_member(original, key), payload) or text
    if text is not None:
        return text
    try:
        json.loads(original)
    except ValueError:  # Rewriting this JSONC file as plain JSON would drop its comments.
        raise SetupError(  # noqa: TRY003
            f"Cannot remove PowerContext's entries from {config_path} without losing its comments; "
            f"remove them from its {key} array by hand, then run the removal again."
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
        configs = _tui_configs(opencode_config_dir())
    except SetupError as error:
        return [], [f"OpenCode's TUI config could not be located ({str(error).rstrip('.')})"]
    links: list[tuple[str, Path]] = []
    unreadable: list[str] = []
    for config_path, key in configs:
        if key != "plugin" and not config_path.exists():
            continue
        try:
            _, plugins = _read_tui_config(config_path, key)
        except (OSError, TypeError, ValueError):
            unreadable.append(f"the OpenCode TUI config {config_path} could not be read")
            continue
        links += [(OPENCODE_TUI_USER, path) for entry in plugins if (path := _tui_entry_path(entry)) is not None]
    return links, unreadable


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


def _owned_tui_entries(config_dir: Path, target: Path) -> list[tuple[Path, str, list[object]]]:
    """Each terminal config that lists PowerContext's TUI entries, the rewritten config, and the entries it drops."""

    rewritten = []
    for config_path, key in _tui_configs(config_dir):
        if not config_path.exists():
            continue
        try:
            payload, plugins = _read_tui_config(config_path, key)
        except (OSError, TypeError, ValueError) as error:
            raise SetupError(f"Cannot read OpenCode TUI config at {config_path}: {error}") from error  # noqa: TRY003
        owned = [entry for entry in plugins if _owns_tui_entry(entry, target=target)]
        if owned:
            kept = [entry for entry in plugins if entry not in owned]
            rewritten.append((config_path, _without_tui_entries(config_path, payload, kept, key), owned))
    return rewritten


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
            # lifecycle without creating a session or invoking a model. OpenCode 2
            # requires this password for its API and ignores it otherwise.
            _run_opencode_probe(
                command,
                {
                    _ACTIVATION_PROBE_PATH: str(path),
                    _ACTIVATION_PROBE_NONCE: token,
                    _OPENCODE_PASSWORD: uuid4().hex,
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
        requests = _probe_requests(port, env.get(_OPENCODE_PASSWORD))
        while time.monotonic() < deadline:
            if probe_path.exists():
                try:
                    if probe_path.read_text(encoding="utf-8") == nonce:
                        return
                except OSError:
                    pass
            if process.poll() is not None:
                return
            _poke(requests)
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


def _probe_requests(port: int, password: str | None) -> list[Request]:
    """Requests that make each OpenCode major version load its plugins without starting a session.

    OpenCode 1 loads them for the server's directory on its first ``/session`` request. OpenCode 2 answers
    ``/session`` with its web app and loads them when ``/api/plugin`` lists them for the server's directory; listing
    sessions does not load them.
    """
    requests = [Request(f"http://127.0.0.1:{port}/session")]
    if password:
        credentials = base64.b64encode(f"opencode:{password}".encode()).decode()
        requests.append(
            Request(
                f"http://127.0.0.1:{port}/api/plugin",
                headers={"Authorization": f"Basic {credentials}"},
            )
        )
    return requests


def _poke(requests: list[Request]) -> None:
    for request in requests:
        try:
            with urlopen(request, timeout=1) as response:  # noqa: S310 - a loopback URL built by this module.
                response.read(1)
        except (OSError, URLError):
            pass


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
    def __init__(self, *, connection: Any = None) -> None:
        self.connection = connection  # Only install needs it.

    def install(self, source):
        from powercontext.cli.git_source import retained_checkouts
        from powercontext.cli.memory_protocol import read_plugin_memory_protocol

        opencode_executable()
        major = _major(_version())
        root = opencode_config_dir()
        # OpenCode 1's tui.json entry loads the TUI bundle from the source checkout, so that checkout stays. OpenCode 2
        # loads copies from the plugin directory and needs no checkout after setup.
        with source.package("opencode", linked=major == 1) as package:
            require_complete_plugin(package)
            plugin = _plugin_file(root)
            directory = _plugin_directory(root)
            legacy = plugin.with_name(f"{OPENCODE_PLUGIN_NAME}-tui.js")
            skill = root / "skills" / "powercontext-project-context"
            for path in (plugin, legacy):
                require_replaceable_plugin(path)
            if major == 2:
                _require_replaceable_plugin_directory(directory)
            require_replaceable_skill(skill)
            notes: list[str] = []
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".powercontext-", dir=root) as temporary:
                candidate = Path(temporary) / "skill"
                _stage_skill(package / OPENCODE_SKILL.parent, skill, candidate)
                replacements = [(candidate, skill)]
                manifest: dict[str, object] = {
                    "schema": 1,
                    "owner": "powercontext",
                    "integration": "opencode-plugin",
                    "memory_protocol": read_plugin_memory_protocol(package),
                }
                if major == 2:
                    manifest["plugin_directory"] = list(PLUGIN_DIRECTORY_FILES)
                writes: dict[Path, bytes | None] = {
                    _plugin_manifest_path(plugin): (json.dumps(manifest, indent=2) + "\n").encode(),
                    legacy: None,
                }
                tui_target = (package / OPENCODE_TUI_BUNDLE).resolve()
                if major == 1:
                    writes[plugin] = (package / OPENCODE_BUNDLE).read_bytes()
                    # OpenCode 1 ignores directories, so one that setup did not create stays as it is.
                    removal, notes = _plugin_directory_removal(directory)
                    writes.update(removal)
                    tui_path, text = _prepare_tui_config(root, tui_target)
                    if text is not None:
                        writes[tui_path] = text.encode()
                else:
                    # OpenCode 2 loads the TUI part from the plugin directory. An entry that its first start copied
                    # from tui.json into cli.json would load a second copy from the source checkout, so setup drops it.
                    # Files that the user added to the plugin directory stay, as in the Skill directory.
                    staged = Path(temporary) / "plugin"
                    if directory.exists():
                        shutil.copytree(directory, staged, symlinks=True)
                        # An earlier release may have installed files that this one does not.
                        for name in _installed_plugin_files(directory) or ():
                            (staged / name).unlink(missing_ok=True)
                    else:
                        staged.mkdir()
                    for name, bundle in zip(
                        PLUGIN_DIRECTORY_FILES, (OPENCODE_BUNDLE, OPENCODE_TUI_BUNDLE), strict=True
                    ):
                        # A copied symlink would send the new bundle to wherever it points.
                        (staged / name).unlink(missing_ok=True)
                        shutil.copyfile(package / bundle, staged / name)
                    replacements.append((staged, directory))
                    writes[plugin] = None
                    dropped: list[tuple[str, Path]] = []
                    for config_path, rewritten, owned in _owned_tui_entries(root, tui_target):
                        writes[config_path] = rewritten.encode()
                        dropped += [(OPENCODE_TUI_USER, path) for entry in owned if (path := _tui_entry_path(entry))]
                    # Nothing would remove an OpenCode 1 checkout that no entry loads any more.
                    unused, notes = retained_checkouts(dropped)
                    writes.update(dict.fromkeys(unused))
                # A running OpenCode 2 service loads the plugin directory as soon as it appears, and the plugin reads
                # its connection only then.
                configure_connection(self.connection, action=lambda: publish(replacements, writes))
            return {
                "plugin": OPENCODE_PLUGIN_NAME,
                "plugin_path": str(package if major == 1 else directory),
                "skill_path": str(skill),
                "data_dir": str(powercontext_data_dir()),
                "notes": notes,
            }

    def configure(self, connection):
        root = opencode_config_dir()
        if not (_plugin_file(root).is_file() or (_plugin_directory(root) / "index.js").is_file()):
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
        plugin = _plugin_file(root)
        skill = root / "skills" / "powercontext-project-context"
        writes: dict[Path, bytes | None] = {}
        notes: list[str] = []
        if _owned_plugin(plugin):
            directory_removal, notes = _plugin_directory_removal(_plugin_directory(root))
            writes.update(directory_removal)
            for path in (plugin, plugin.with_name(f"{OPENCODE_PLUGIN_NAME}-tui.js"), _plugin_manifest_path(plugin)):
                if path.exists() or path.is_symlink():
                    writes[path] = None
        if _owned_skill(skill) and not skill.is_symlink():
            writes[skill] = None
        members = dict(_tui_configs(root))
        dropped: list[object] = []
        for config_path, rewritten, owned in _owned_tui_entries(root, plugin):
            writes[config_path] = rewritten.encode()
            dropped += owned
        if dropped:
            # The OpenCode reader runs before the configs are rewritten, so the entries that stay keep their checkout.
            unused, checkout_notes = retained_checkouts(
                (OPENCODE_TUI_USER, path) for entry in dropped if (path := _tui_entry_path(entry)) is not None
            )
            notes += checkout_notes
            writes.update(dict.fromkeys(unused))
        publish(writes=writes)
        removed = [f"{path} {members[path]}" if path in members else str(path) for path in writes]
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
            if _major(actual) == 1:
                # The manifest stays beside an OpenCode 2 plugin directory, so the plugin file must exist too.
                plugin = _plugin_file(config_dir)
                configured = _configured_plugin(_run_opencode("debug", "config")) or (
                    _owned_plugin(plugin) and plugin.is_file()
                )
            else:
                # OpenCode 2's `debug config` lists configuration sources and starts its background service; the
                # plugin directory is what OpenCode 2 loads.
                directory = _plugin_directory(config_dir)
                configured = _owned_plugin_directory(directory) and (directory / "index.js").is_file()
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
            manifest = json.loads(_plugin_manifest_path(_plugin_file(config_dir)).read_text())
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
