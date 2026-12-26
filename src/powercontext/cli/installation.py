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

"""Compose native installation and connection configuration."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4


class SetupError(RuntimeError):
    """Report a failed installation or external setup command."""


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def write_json(path: Path, value: object) -> None:
    write_bytes(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())


def write_bytes(path: Path, value: bytes) -> None:
    """Replace one complete configuration file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(value)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def publish(replacements=(), writes=None, *, action: Callable[[], object] | None = None) -> None:
    """Publish local changes, restoring previous contents if writing or the action fails."""
    with published(replacements, writes):
        if action is not None:
            action()


@contextmanager
def published(replacements=(), writes=None, *, preserve_inodes: bool = False) -> Iterator[None]:  # noqa: C901
    """Keep the previous files available until the caller commits their registration."""
    previous: list[tuple[Path, Path | None]] = []
    changes = [(target, source) for source, target in replacements] + list((writes or {}).items())
    for target, value in changes:
        if value is not None and not target.exists() and not target.is_symlink():
            backup = next(target.parent.glob(f".{target.name}.*.bak"), None)
            if backup is not None:
                message = f"Restore {target} from {backup} before retrying setup"
                raise SetupError(message)
    try:
        for target, value in changes:
            target.parent.mkdir(parents=True, exist_ok=True)
            backup = None
            if target.exists() or target.is_symlink():
                backup = target.with_name(f".{target.name}.{uuid4().hex}.bak")
                if value is None or (target.is_dir() and not target.is_symlink()):
                    os.replace(target, backup)
                elif preserve_inodes:
                    # A registered Server checks the original env file identity on every start.
                    os.link(target, backup, follow_symlinks=False)
                else:
                    shutil.copy2(target, backup, follow_symlinks=False)
            previous.append((target, backup))
            if isinstance(value, Path):
                os.replace(value, target)
            elif value is not None:
                write_bytes(target, value)
        yield
    except BaseException as error:
        for target, backup in reversed(previous):
            try:
                if backup is None or (target.is_dir() and not target.is_symlink()):
                    _remove(target)
                if backup is not None:
                    os.replace(backup, target)
                    if preserve_inodes:
                        # rename is a no-op when a failed write left both names on the same inode.
                        backup.unlink(missing_ok=True)
            except OSError:
                error.add_note(f"Could not restore {target}; previous contents remain at {backup}")
        raise
    for _, backup in previous:
        if backup is not None:
            _remove(backup)


@dataclass(frozen=True)
class PluginSource:
    location: str
    ref: str = "master"

    @contextmanager
    def package(self, host: str, *, linked: bool = False):
        from powercontext.cli.git_source import clone_github_source, is_local_source, resolve_plugin_source

        if linked or is_local_source(self.location):
            yield resolve_plugin_source(self.location, self.ref, host)
        else:
            with tempfile.TemporaryDirectory(prefix="powercontext-source-") as temporary:
                checkout = Path(temporary) / "checkout"
                clone_github_source(self.location, self.ref, checkout)
                yield resolve_plugin_source(str(checkout), self.ref, host)


def installers():
    from powercontext.cli.antigravity import AntigravityInstaller
    from powercontext.cli.dsh import DshInstaller
    from powercontext.cli.hermes import HermesInstaller
    from powercontext.cli.kimi_code import KimiInstaller
    from powercontext.cli.minimax import MiniMaxInstaller
    from powercontext.cli.openclaw import OpenClawInstaller
    from powercontext.cli.opencode import OpenCodeInstaller
    from powercontext.cli.pi import PiInstaller
    from powercontext.cli.system import ClaudeInstaller, CodexInstaller
    from powercontext.cli.workbuddy import WorkBuddyInstaller
    from powercontext.cli.zcode import ZCodeInstaller

    return {
        "antigravity": AntigravityInstaller,
        "codex": CodexInstaller,
        "claude-code": ClaudeInstaller,
        "dsh": DshInstaller,
        "hermes": HermesInstaller,
        "kimi-code": KimiInstaller,
        "minimax": MiniMaxInstaller,
        "openclaw": OpenClawInstaller,
        "opencode": OpenCodeInstaller,
        "pi": PiInstaller,
        "workbuddy": WorkBuddyInstaller,
        "zcode": ZCodeInstaller,
    }


def setup(
    host: str,
    source: str,
    ref: str = "master",
    *,
    server_url: str | None = None,
    allow_insecure_http: bool | None = None,
    json_output: bool = False,
    dsh_pet_bindings: dict[str, str] | None = None,
    dsh_pet_interactive: bool = False,
    **options: Any,
) -> dict[str, Any]:
    from powercontext.cli.authorization import validate_setup_authorization
    from powercontext.cli.transport import prepare_setup_transport

    try:
        validate_setup_authorization(host)
        installer = installers()[host](**options) if host == "minimax" else None
        source_package = PluginSource(source, ref)
        with source_package.package(host) if host == "minimax" else nullcontext() as package:
            native = {"native_endpoint": installer.native_endpoint(package)} if installer is not None else {}
            connection = prepare_setup_transport(
                host,
                server_url=server_url,
                allow_insecure_http=allow_insecure_http,
                json_output=json_output,
                dsh_target=options.get("dsh_target"),
                **native,
            )
            if installer is None:
                installer = installers()[host](**options)
            report = (
                installer.install(source_package, connection=connection, package=package)
                if host == "minimax"
                else installer.install(source_package)
            )
        try:
            report.update(installer.configure(connection))
        except Exception as error:
            error.add_note("Plugin installation completed; connection configuration failed.")
            raise
        try:
            operation = getattr(installer, "enable", None)
            if operation is not None:
                operation()
        except Exception as error:
            error.add_note("Plugin installation and connection configuration completed; native activation failed.")
            raise
        if host == "dsh" and (dsh_pet_bindings is not None or (dsh_pet_interactive and not json_output)):
            from powercontext.cli.dsh_pet import enable_pet_memory
            from powercontext.cli.dsh_runtime import DshProfile, DshTarget

            target = options.get("dsh_target") or DshTarget(DshProfile.WEB)
            report["dsh_pet_memory"] = enable_pet_memory(
                target, Path(report["plugin_path"]), connection, dsh_pet_bindings
            )
        return report  # noqa: TRY300
    except (OSError, ValueError) as error:
        failure = SetupError(f"Could not set up {host}: {error}")
        for note in getattr(error, "__notes__", ()):
            failure.add_note(note)
        raise failure from error


def remove(host: str, **options: Any) -> dict[str, Any]:
    """Undo what setup wrote for one agent; keep the package, Server, data, and Scope bindings."""
    installer_type = installers()[host]
    if not hasattr(installer_type, "remove"):
        # Hermes and OpenClaw activate PowerContext through their own CLIs, and MiniMax keeps enablement in its own
        # state; setup records nothing that tells those settings apart from the user's.
        message = (
            f"Automatic removal is not available for {host}; remove the plugin with {host}'s own plugin management"
        )
        raise SetupError(message)
    try:
        result = installer_type(**options).remove()
    except (OSError, ValueError) as error:
        failure = SetupError(f"Could not remove {host}: {error}")
        for note in getattr(error, "__notes__", ()):
            failure.add_note(note)
        raise failure from error
    # An installer reports "not_checked" when the host CLI that owns the registration is unavailable; PowerContext's
    # own state is removed regardless, so the row still succeeds and the notes say what to check by hand.
    registration = result.pop("host_registration", "checked")
    result.setdefault("notes", [])
    return {
        "status": "ok",
        "removal": "removed" if result["removed"] else "not_set_up",
        "host_registration": registration,
        "result": result,
    }
