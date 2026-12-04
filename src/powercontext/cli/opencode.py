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
OPENCODE_CLI_USER = "OpenCode's CLI config"
MINIMUM_VERSION = (1, 18, 21)
MINIMUM_VERSION_2 = (2, 4, 1)
_VERSION = re.compile(r"^(?:opencode\s+)?v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:\s|$)")
_ACTIVATION_PROBE_PATH = "POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH"
_ACTIVATION_PROBE_NONCE = "POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE"
_ACTIVATION_PROBE_TIMEOUT = 15


def opencode_executable() -> str:
    """Return a subprocess-launchable OpenCode CLI path."""

    executable = which("opencode")
    if executable is None:
        raise SetupError("OpenCode CLI is not installed or is not on PATH.")  # noqa: TRY003
    return executable


def _version_tuple(value: str) -> tuple[int, int, int]:
    match = _VERSION.match(value.strip())
    if match is None:
        raise SetupError(f"`{' '.join([opencode_executable(), '--version'])}` returned an invalid version")  # noqa: TRY003
    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
    )


def _version() -> str:
    value = _run_opencode("--version").strip()
    current = _version_tuple(value)
    if current[0] == 1:
        if current < MINIMUM_VERSION:
            raise SetupError(  # noqa: TRY003
                f"OpenCode v{value} is unsupported; PowerContext requires OpenCode v1.18.21 or newer in the 1.x line."
            )
    elif current[0] == 2:
        if current < MINIMUM_VERSION_2:
            raise SetupError(  # noqa: TRY003
                f"OpenCode v{value} is unsupported; PowerContext requires OpenCode v2.4.1 or newer in the 2.x line."
            )
    else:
        raise SetupError(  # noqa: TRY003
            f"OpenCode v{value} is unsupported; PowerContext requires OpenCode v1.18.21 or newer in the 1.x line, "
            "or v2.4.1 or newer in the 2.x line."
        )
    return value


def _opencode_major() -> int:
    return _version_tuple(_version())[0]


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


def _config_path(config_dir: Path, name: str) -> Path:
    for candidate_name in (f"{name}.json", f"{name}.jsonc"):
        candidate = config_dir / candidate_name
        if candidate.is_file():
            return candidate
    return config_dir / f"{name}.json"


def _tui_config_path(config_dir: Path) -> Path:
    return _config_path(config_dir, "tui")


def _cli_config_path(config_dir: Path) -> Path:
    return _config_path(config_dir, "cli")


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
    if path.name == OPENCODE_PLUGIN_NAME or path.parent == target:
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


def _read_plugin_config(
    config_path: Path, *, keys: tuple[str, ...], schema: str
) -> tuple[dict[str, object], str, list[object]]:
    if config_path.exists():
        payload = json.loads(_strip_jsonc(config_path.read_text(encoding="utf-8")))
    else:
        payload = {"$schema": schema}
    if not isinstance(payload, dict):
        raise TypeError
    typed_payload = cast(dict[str, object], payload)
    for key in keys:
        if key not in typed_payload:
            continue
        plugins_value = typed_payload[key]
        if not isinstance(plugins_value, list):
            raise TypeError
        return typed_payload, key, cast(list[object], plugins_value)
    key = keys[0]
    typed_payload[key] = []
    return typed_payload, key, []


def _read_tui_config(config_path: Path) -> tuple[dict[str, object], list[object]]:
    return _read_plugin_config(config_path, keys=("plugin",), schema="https://opencode.ai/tui.json")[::2]


def _read_cli_config(config_path: Path) -> tuple[dict[str, object], str, list[object]]:
    return _read_plugin_config(config_path, keys=("plugins", "plugin"), schema="https://opencode.ai/cli.json")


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
    """Locate one top-level plugin-array member in the original JSONC text: its key's start and its array's span."""

    index = 0
    depth = 0
    length = len(text)
    while index < length:
        character = text[index]
        if character == '"':
            end = _copy_string(text, index)
            if depth == 1 and text[index:end] == f'"{key}"':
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


def _rewrite_jsonc_plugin_array(text: str, plugins: list[object], *, key: str = "plugin") -> str | None:
    """Replace only the plugin array so surrounding JSONC comments survive."""

    span = _plugin_array_span(text, key)
    if span is None:
        return None
    member_start, start, end = span
    serialized = json.dumps(plugins, indent=2)
    indent = ""
    line_start = text.rfind("\n", 0, member_start) + 1
    candidate = text[line_start:member_start]
    if candidate and not candidate.strip():
        indent = candidate
    if indent:
        serialized = serialized.replace("\n", f"\n{indent}")
    return f"{text[:start]}{serialized}{text[end:]}"


def _drop_jsonc_plugin_member(text: str, key: str = "plugin") -> str | None:
    """Delete one top-level plugin member so surrounding JSONC comments survive, or None when unsure how."""

    span = _plugin_array_span(text, key)
    if span is None:
        return None
    member_start, start, end = span
    after = _skip_jsonc_space(text, end)
    if after < len(text) and text[after] == ",":
        following = after + 1
        while following < len(text) and text[following].isspace():
            following += 1
        if following < len(text) and text[following] != "}":
            return text[:member_start] + text[following:]  # The next member takes over this one's indentation.
        start = after + 1  # A trailing comma: drop it with the member, as for the last member.
    else:
        start = end
    before = member_start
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


def _without_tui_entries(
    config_path: Path, payload: dict[str, object], kept: list[object], *, key: str = "plugin"
) -> str:
    """Return a host config with only the ``kept`` plugin entries, edited so its comments survive.

    Each edit must parse back to exactly the intended config. Removal drops the plugin array once it is empty, as setup
    creates it when it is missing; failing that, the array stays empty; failing that, plain JSON is rewritten.
    """
    original = config_path.read_text(encoding="utf-8")
    payload[key] = kept
    text = _checked_jsonc(_rewrite_jsonc_plugin_array(original, kept, key=key), payload)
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
        config_dir = opencode_config_dir()
    except SetupError as error:
        return [], [f"OpenCode's TUI config could not be located ({str(error).rstrip('.')})"]
    links: list[tuple[str, Path]] = []
    problems: list[str] = []
    configs = (
        (_tui_config_path(config_dir), ("plugin",), "https://opencode.ai/tui.json", OPENCODE_TUI_USER, "TUI"),
        (_cli_config_path(config_dir), ("plugins", "plugin"), "https://opencode.ai/cli.json", OPENCODE_CLI_USER, "CLI"),
    )
    for config_path, keys, schema, user, label in configs:
        try:
            _, _key, plugins = _read_plugin_config(config_path, keys=keys, schema=schema)
        except (OSError, TypeError, ValueError):
            problems.append(f"the OpenCode {label} config {config_path} could not be read")
            continue
        links.extend((user, path) for entry in plugins if (path := _tui_entry_path(entry)) is not None)
    return links, problems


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


def _v1_plugin_path(root: Path) -> Path:
    return root / "plugins" / f"{OPENCODE_PLUGIN_NAME}.js"


def _v2_plugin_path(root: Path) -> Path:
    return root / "plugins" / OPENCODE_PLUGIN_NAME


def _stage_plugin_package(package: Path, target: Path) -> None:
    target.mkdir()
    shutil.copy2(package / "package.json", target / "package.json")
    shutil.copytree(package / "lib", target / "lib")


def _owned_config_entries(
    root: Path, targets: tuple[Path, ...], *, delete_checkouts: bool
) -> tuple[dict[Path, bytes | None], list[list[tuple[str, Path]]]]:
    """Remove PowerContext plugin entries from both terminal configs and return their loaded paths."""
    removed: dict[Path, bytes | None] = {}
    loaded: list[list[tuple[str, Path]]] = []
    configs = (
        (_tui_config_path(root), ("plugin",), "https://opencode.ai/tui.json", OPENCODE_TUI_USER),
        (_cli_config_path(root), ("plugins", "plugin"), "https://opencode.ai/cli.json", OPENCODE_CLI_USER),
    )
    for config_path, keys, schema, user in configs:
        if not config_path.exists():
            continue
        try:
            payload, key, plugins = _read_plugin_config(config_path, keys=keys, schema=schema)
        except (OSError, TypeError, ValueError) as error:
            raise SetupError(f"Cannot read OpenCode config at {config_path}: {error}") from error  # noqa: TRY003
        owned = [entry for entry in plugins if any(_owns_tui_entry(entry, target=target) for target in targets)]
        if not owned:
            continue
        kept = [entry for entry in plugins if entry not in owned]
        removed[config_path] = _without_tui_entries(config_path, payload, kept, key=key).encode()
        if delete_checkouts:
            loaded.append([(user, path) for entry in owned if (path := _tui_entry_path(entry)) is not None])
    return removed, loaded


def _owns_versioned_plugin(root: Path) -> bool:
    plugin = _v2_plugin_path(root)
    return (
        _owned_plugin(plugin)
        and (plugin / "package.json").is_file()
        and (plugin / OPENCODE_BUNDLE).is_file()
        and (plugin / OPENCODE_TUI_BUNDLE).is_file()
    )


__all__ = ["OPENCODE_PLUGIN_NAME", "opencode_config_dir", "opencode_executable", "require_complete_plugin"]


class OpenCodeInstaller:
    def install(self, source):
        from powercontext.cli.memory_protocol import read_plugin_memory_protocol

        opencode_executable()
        major = _opencode_major()
        root = opencode_config_dir()
        with source.package("opencode", linked=True) as package:
            require_complete_plugin(package)
            plugin = _v1_plugin_path(root)
            versioned = _v2_plugin_path(root)
            legacy = plugin.with_name(f"{OPENCODE_PLUGIN_NAME}-tui.js")
            skill = root / "skills" / "powercontext-project-context"
            require_replaceable_plugin(plugin)
            require_replaceable_plugin(versioned)
            require_replaceable_plugin(legacy)
            require_replaceable_skill(skill)
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".powercontext-", dir=root) as temporary:
                candidate = Path(temporary) / "skill"
                _stage_skill(package / OPENCODE_SKILL.parent, skill, candidate)
                writes: dict[Path, bytes | None] = {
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
                }
                replacements: list[tuple[Path, Path]] = [(candidate, skill)]
                if major >= 2:
                    candidate_plugin = Path(temporary) / "plugin"
                    _stage_plugin_package(package, candidate_plugin)
                    replacements.append((candidate_plugin, versioned))
                    writes[plugin] = None
                    writes[legacy] = None
                    config_writes, _ = _owned_config_entries(root, (versioned, plugin, legacy), delete_checkouts=False)
                    writes.update(config_writes)
                else:
                    writes[plugin] = (package / OPENCODE_BUNDLE).read_bytes()
                    writes[legacy] = None
                    if _owned_plugin(versioned):
                        writes[versioned] = None
                    tui_path, text = _prepare_tui_config(root, package / OPENCODE_TUI_BUNDLE)
                    if text is not None:
                        writes[tui_path] = text.encode()
                publish(replacements, writes)
            return {
                "plugin": OPENCODE_PLUGIN_NAME,
                "plugin_path": str(package),
                "skill_path": str(skill),
                "data_dir": str(powercontext_data_dir()),
            }

    def configure(self, connection):
        root = opencode_config_dir()
        installed = _owns_versioned_plugin(root) if _opencode_major() >= 2 else _v1_plugin_path(root).is_file()
        if not installed:
            raise SetupError("PowerContext is not installed in opencode; run powercontext setup opencode")  # noqa: TRY003
        return {"authorization_state": configure_connection(connection)}

    def remove(self) -> dict[str, Any]:
        """Delete the owned plugin layout, manifest, and Skill, drop terminal entries, and forget the connection."""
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
                    "plugin, Skill, and terminal entries there, and any source checkout they load, were not removed; run "
                    "`powercontext setup opencode --remove` again once the OpenCode CLI works, or delete them by hand. "
                    "Until then, removing another agent can't see these terminal entries and may delete a checkout they load."
                ],
            }
        plugin = _v1_plugin_path(root)
        versioned = _v2_plugin_path(root)
        legacy = plugin.with_name(f"{OPENCODE_PLUGIN_NAME}-tui.js")
        skill = root / "skills" / "powercontext-project-context"
        writes: dict[Path, bytes | None] = {}
        notes: list[str] = []
        owned: list[Path] = []
        for target in (plugin, versioned):
            if _owned_plugin(target):
                owned.append(target)
        for target in owned:
            writes[target] = None
            if target == plugin:
                writes[legacy] = None
            writes[_plugin_manifest_path(target)] = None
        if _owned_skill(skill) and not skill.is_symlink():
            writes[skill] = None
        config_writes, loaded = _owned_config_entries(root, (versioned, plugin, legacy), delete_checkouts=True)
        writes.update(config_writes)
        for group in loaded:
            unused, group_notes = retained_checkouts(group)
            writes.update(dict.fromkeys(unused))
            notes.extend(group_notes)
        publish(writes=writes)
        removed = [str(path) for path in writes]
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
            if _version_tuple(actual)[0] >= 2:
                # OpenCode 2 no longer prints the resolved config, and discovers this directory automatically.
                configured = _owns_versioned_plugin(config_dir)
            else:
                configured = _configured_plugin(_run_opencode("debug", "config")) or _owned_plugin(
                    _v1_plugin_path(config_dir)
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
            manifest = json.loads(_plugin_manifest_path(_v1_plugin_path(config_dir)).read_text())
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
