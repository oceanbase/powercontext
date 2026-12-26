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

"""Synchronize credentials for an explicitly configured, colocated Gateway."""

from __future__ import annotations

import json
import os
import plistlib
import re
import secrets
import stat
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

from pydantic import SecretStr

from powercontext.cli.config_wizard_document import update_document
from powercontext.cli.installation import published
from powercontext.env_file import EnvironmentFileError, parse_environment
from powercontext.server.configuration import ServerConfigurationError
from powercontext.server.settings import ServerSettings
from powercontext.service import native_command
from powercontext.service.adapters.launchd import LaunchdUserAdapter
from powercontext.service.adapters.systemd import SystemdUserAdapter
from powercontext.service.environment import read_protected_file
from powercontext.service.model import EnvironmentFileIdentity, ManagerState, ServiceDefinition, ServiceError
from powercontext.transport import is_loopback_host

_HEADERS = "POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_HEADERS"
_KEY_EXPORT = '''export PC_GATEWAY_KEY="$(. "$HOME/powercontext/gateway.env"; printf '%s' "$PC_GATEWAY_API_KEY")"'''
_OPENCODE_CONFIG = 'export OPENCODE_CONFIG="$HOME/powercontext/opencode-gateway.json"'


def install_gateway_configuration(
    transaction: ExitStack,
    definition: ServiceDefinition,
    settings: ServerSettings,
    *,
    server_files: ExitStack | None = None,
) -> ServiceDefinition:
    """Commit the two environment files and their native Server registration together."""
    identity = definition.env_file
    if identity is None or not _has_gateway(Path(identity.path)):
        return definition
    server = Path(identity.path)
    try:
        content = read_protected_file(server, expected=identity).content.decode()
        _synchronize(transaction, server, settings, content, server_files=server_files)
    except (EnvironmentFileError, UnicodeError) as error:
        raise ServerConfigurationError(error) from error
    return replace(definition, env_file=EnvironmentFileIdentity.from_path(server))


def configure_foreground_gateway(server: Path, settings: ServerSettings) -> None:
    """Use the effective foreground settings without persisting process overrides."""
    if not _has_gateway(server):
        return
    try:
        with ExitStack() as transaction:
            _synchronize(transaction, server, settings)
    except ServiceError as error:
        raise ServerConfigurationError(ValueError(str(error))) from error
    except (EnvironmentFileError, OSError, UnicodeError) as error:
        raise ServerConfigurationError(error) from error


def _has_gateway(server: Path) -> bool:
    return os.name != "nt" and server.name != "gateway.env" and server.with_name("gateway.env").exists()


def _synchronize(
    transaction: ExitStack,
    server: Path,
    settings: ServerSettings,
    content: str | None = None,
    *,
    server_files: ExitStack | None = None,
) -> None:
    import fcntl

    # Parallel Server roles must agree on the first key across atomic file replacements.
    descriptor = os.open(server.parent, os.O_RDONLY | os.O_DIRECTORY)
    transaction.callback(os.close, descriptor)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    gateway = server.with_name("gateway.env")
    mode = _owned_file_mode(gateway)
    document = gateway.read_bytes().decode()
    values = parse_environment(document, source=str(gateway))
    if values.get("PC_GATEWAY_MAX_BODY_BYTES") == "0":
        return
    listener = _listener(values.get("PC_GATEWAY_LISTEN", "127.0.0.1:8787"))
    key = _gateway_key(values, settings)
    changed = values.get("PC_GATEWAY_API_KEY") != key
    writes: dict[Path, bytes] = {}
    if changed or mode != 0o600:
        writes[gateway] = update_document(document, {"PC_GATEWAY_API_KEY": key}).encode()

    url = settings.inference.prefix_extraction_gateway_url
    if url is not None and _matches(listener, str(url), ""):
        updated = _configure_callback(settings, key, content)
        if updated is not None:
            writes[server] = updated

    modes: dict[Path, int] = {}
    if content is not None and gateway.parent == Path.home() / "powercontext":
        _migrate_hosts(gateway.parent, listener, writes, modes)
    if server_files is not None and server in writes:
        # The registered Server pins this file even if its first start fails.
        transaction.enter_context(server_files)
        server_files.enter_context(published(writes={server: writes.pop(server)}, preserve_inodes=True))
    if writes:
        reload_dir = gateway.parent if changed else None
        transaction.enter_context(
            _publish_configuration(writes, modes, reload_dir, defer_reload=server_files is not None)
        )


def _gateway_key(values: dict[str, str], settings: ServerSettings) -> str:
    key = values.get("PC_GATEWAY_API_KEY")
    core_token = values.get("PC_GATEWAY_CORE_TOKEN")
    for name, token in (("PC_GATEWAY_API_KEY", key), ("PC_GATEWAY_CORE_TOKEN", core_token)):
        if token and not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise EnvironmentFileError(f"{name} must be a valid Bearer token")  # noqa: TRY003
    server_token = settings.auth.token.get_secret_value() if settings.auth.token is not None else None
    if not key or key in (core_token, server_token):
        return secrets.token_urlsafe(32)
    return key


def _configure_callback(settings: ServerSettings, key: str, content: str | None) -> bytes | None:
    headers = settings.inference.prefix_extraction_gateway_headers
    auth = next((name for name in headers if name.lower() == "authorization"), "Authorization")
    bearer = SecretStr(f"Bearer {key}")
    if headers.get(auth) == bearer:
        return None
    headers[auth] = bearer
    if content is None:
        return None
    names = {name.upper(): name for name in parse_environment(content)}
    raw = {name: value.get_secret_value() for name, value in headers.items()}
    # Pydantic merges nested JSON by exact key before checking HTTP header uniqueness.
    if "POWERCONTEXT_SERVER_INFERENCE" not in names:
        raw["Authorization"] = raw.pop(auth)
    name = names.get(_HEADERS, _HEADERS)
    return update_document(content, {name: json.dumps(raw, ensure_ascii=False)}).encode()


@contextmanager
def _publish_configuration(
    writes: dict[Path, bytes], modes: dict[Path, int], reload_dir: Path | None, *, defer_reload: bool
) -> Iterator[None]:
    reloaded = False
    try:
        with published(writes=writes, preserve_inodes=True):
            for path, mode in modes.items():
                path.chmod(mode)
            if reload_dir is not None and not defer_reload:
                _reload_running_gateway(reload_dir)
                reloaded = True
            yield
            if reload_dir is not None and defer_reload:
                try:
                    _reload_running_gateway(reload_dir)
                except (EnvironmentFileError, UnicodeError) as error:
                    raise ServiceError(str(error), exit_code=2) from error
                except OSError as error:
                    raise ServiceError(str(error)) from error
    except BaseException:
        if reloaded and reload_dir is not None:
            _reload_running_gateway(reload_dir)
        raise


def _owned_file_mode(path: Path) -> int:
    status = path.lstat()
    if not stat.S_ISREG(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o022:
        raise EnvironmentFileError(f"expected an owned, non-writable-by-others regular file: {path}")  # noqa: TRY003
    return stat.S_IMODE(status.st_mode)


def _listener(value: str) -> SplitResult:
    message = "PC_GATEWAY_LISTEN must be an IP address:port"
    try:
        listener = urlsplit(f"//{value}")
        ip_address(listener.hostname or "")
        port = listener.port
    except ValueError as error:
        raise EnvironmentFileError(message) from error
    if port is None or listener.username is not None or listener.path or listener.query or listener.fragment:
        raise EnvironmentFileError(message)
    return listener


def _matches(listener: SplitResult, url: str, path: str) -> bool:
    try:
        target = urlsplit(url)
        if (target.port or 80) != listener.port:
            return False
    except ValueError:
        return False
    host = target.hostname
    if target.scheme != "http" or not is_loopback_host(host) or target.username is not None:
        return False
    if target.path.rstrip("/") != path or target.query or target.fragment:
        return False
    address = ip_address(listener.hostname or "")
    if host == "localhost":
        return address.is_loopback or address.is_unspecified
    destination = ip_address(host or "")
    return address == destination or (address.is_unspecified and address.version == destination.version)


def _migrate_hosts(directory: Path, listener: SplitResult, writes: dict[Path, bytes], modes: dict[Path, int]) -> None:
    launchers = Path.home() / ".local/bin"
    codex = launchers / "codex-pc"
    if codex.is_file():
        mode = _owned_file_mode(codex)
        script = codex.read_text(encoding="utf-8")
        lines = script.splitlines()
        if (
            'exec codex --profile powercontext-gateway "$@"' in lines
            and "export PC_GATEWAY_KEY=local" in lines
            and _local_codex_profile(lines, listener)
        ):
            writes[codex] = re.sub(r"(?m)^export PC_GATEWAY_KEY=local$", _KEY_EXPORT, script).encode()
            modes[codex] = mode

    launcher = launchers / "opencode-pc"
    if not _migrate_opencode_config(directory, listener, writes) or not launcher.is_file():
        return
    mode = _owned_file_mode(launcher)
    script = launcher.read_text(encoding="utf-8")
    if _OPENCODE_CONFIG not in script.splitlines() or 'exec opencode "$@"' not in script.splitlines():
        return
    if "PC_GATEWAY_KEY=" in script:
        updated = re.sub(r"(?m)^export PC_GATEWAY_KEY=local$", _KEY_EXPORT, script)
    else:
        updated = script.replace(_OPENCODE_CONFIG, f"{_OPENCODE_CONFIG}\n{_KEY_EXPORT}", 1)
    if updated != script:
        writes[launcher] = updated.encode()
        modes[launcher] = mode


def _local_codex_profile(lines: list[str], listener: SplitResult) -> bool:
    home = Path.home() / ".codex"
    for line in lines:
        if line.startswith("export CODEX_HOME="):
            home = Path(parse_environment(line)["CODEX_HOME"])
    profile = home / "powercontext-gateway.config.toml"
    if not profile.is_file():
        return True
    try:
        data = tomllib.loads(profile.read_text(encoding="utf-8"))
        provider = data.get("model_providers", {}).get("powercontext-gateway", {})
        endpoint = provider.get("base_url")
    except (ValueError, AttributeError) as error:
        raise EnvironmentFileError("invalid powercontext-gateway.config.toml") from error  # noqa: TRY003
    return isinstance(endpoint, str) and _matches(listener, endpoint, "/gateway/v1")


def _migrate_opencode_config(directory: Path, listener: SplitResult, writes: dict[Path, bytes]) -> bool:
    config = directory / "opencode-gateway.json"
    if not config.is_file():
        return False
    _owned_file_mode(config)
    try:
        data = json.loads(config.read_bytes())
        options = data.get("provider", {}).get("powercontext-gateway", {}).get("options", {})
        endpoint = options.get("baseURL")
    except (ValueError, AttributeError) as error:
        raise EnvironmentFileError("invalid opencode-gateway.json") from error  # noqa: TRY003
    if not isinstance(endpoint, str) or not _matches(listener, endpoint, "/gateway/v1"):
        return False
    if options.get("apiKey") == "local":
        options["apiKey"] = "{env:PC_GATEWAY_KEY}"
        writes[config] = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()
    return options.get("apiKey") == "{env:PC_GATEWAY_KEY}"


def _reload_running_gateway(directory: Path) -> None:
    """Only reload a running registration from the Agent installation guide."""
    script = str(directory / "run-gateway.sh")
    if sys.platform == "linux":
        unit = SystemdUserAdapter(identifier="powercontext-gateway.service").artifact_path
        if not unit.is_file() or f"ExecStart=/bin/sh {script}" not in unit.read_text(encoding="utf-8").splitlines():
            return
        command = ["systemctl", "--user", "try-restart", unit.name]
    elif sys.platform == "darwin":
        label = "io.oceanbase.powercontext.gateway"
        agent = LaunchdUserAdapter(identifier=label)
        if not agent.artifact_path.is_file():
            return
        try:
            job = plistlib.loads(agent.artifact_path.read_bytes())
        except (ValueError, plistlib.InvalidFileException) as error:
            raise EnvironmentFileError("invalid Gateway LaunchAgent configuration") from error  # noqa: TRY003
        if not isinstance(job, dict) or job.get("Label") != label or job.get("ProgramArguments") != ["/bin/sh", script]:
            return
        if agent.manager_state() is not ManagerState.ACTIVE:
            return
        command = ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"]
    else:
        return
    try:
        result = native_command.run_native_command(command, timeout=30)
    except subprocess.TimeoutExpired as error:
        raise OSError("timed out reloading the local Gateway") from error  # noqa: TRY003
    if result.returncode:
        raise OSError("could not reload the local Gateway; check its user service and retry")  # noqa: TRY003
