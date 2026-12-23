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

# ruff: noqa: TRY003 - errors carry their own guidance.

"""``pc update``: move Core and the Gateway to one PowerContext release together.

There is no per-component choice. Core (the ``powercontext`` package) and ``pc-gateway`` always end on the same
release; a Gateway on another release than Core counts as something to repair. Going to an older release is refused:
an older Core cannot open a database a newer one migrated, so the way back is ``pc update --rollback <id>``.

Before anything stops (nothing is changed yet):

1. take ``update.lock`` and ``pc-up.lock``; refuse while an earlier update is unfinished;
2. find how PowerContext was installed; only a ``uv tool`` install is managed, any other prints its own command;
3. pick the release (``--version X`` or the newest stable one ``uv pip compile`` finds), read the optional
   ``powercontext-release-manifest.json`` (``POWERCONTEXT_GATEWAY_DOWNLOAD_URL``, then
   ``POWERCONTEXT_RELEASE_DOWNLOAD_URL``, then GitHub Releases) and refuse a ``new_only`` release over existing data;
4. install the new package in an isolated ``uv tool run`` environment (this also fills uv's cache), download and
   verify the Gateway, check free disk space;
5. show one confirmation: versions, whether ``db-migrate`` is involved, backups, downtime and the rollback command.
   Without a terminal ``--yes`` is required, and ``--accept-db-migrate`` as well when a migration is expected.

Then, writing ``updates/<id>/journal.json`` after every step: stop the Gateway (it drains) and Core, run the new
release's read-only ``db-migrate plan`` as the final word (a migration nobody agreed to, ``recovery_required`` or
``blocked`` brings the old services back and stops), take the snapshot, replace Core with ``uv tool install`` and the
Gateway binary, migrate (or re-register Core), and start both. After the package is replaced every Core command runs
in a subprocess of the newly installed ``powercontext``; this process imports nothing new.

* A failure while replacing programs puts the old release back and restarts the old services.
* A failed ``db-migrate apply`` starts nothing and restores nothing; it prints two ways on: retry forward with
  ``pc update --resume``, or go back with ``pc update --rollback <id>``.
* ``db-migrate`` results are read from their JSON ``state`` / ``server_ready``, never from exit codes.

Exit codes: ``0`` done (or nothing to do), ``1`` something failed (the message says what runs now), ``2`` nothing was
changed because the request cannot be carried out as given.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NoReturn
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import click
import typer
from packaging.version import InvalidVersion, Version

from powercontext.cli.pc import components, endpoints, gateway_release, gateway_service, paths, profiles, status
from powercontext.cli.pc import up as up_module
from powercontext.cli.pc import update_journal as journal
from powercontext.cli.pc import update_snapshot as snapshots
from powercontext.cli.pc.redaction import redact_values
from powercontext.cli.pc.status import CoreOwner, GatewayState
from powercontext.cli.pc.update_journal import Installation, InstallMethod, Status, UpdateRecord
from powercontext.env_file import EnvironmentFileError, environment_context, parse_environment
from powercontext.paths import POWERCONTEXT_HOME_ENV, powercontext_data_dir
from powercontext.service.environment import ProtectedEnvironmentFileError, read_protected_file

if TYPE_CHECKING:
    from powercontext.service.model import ServiceDefinition

SCHEMA_VERSION = 1
RELEASE_DOWNLOAD_URL_ENV = "POWERCONTEXT_RELEASE_DOWNLOAD_URL"
GITHUB_RELEASE_URL = "https://github.com/oceanbase/powercontext/releases/download/powercontext-v{version}"
MANIFEST_NAME = "powercontext-release-manifest.json"
MANIFEST_FORMAT = 1
MANIFEST_LIMIT = 1024 * 1024
MANIFEST_TIMEOUT = 10.0
UV_TIMEOUT = 900.0
COMMAND_TIMEOUT = 300.0
CORE_READY_TIMEOUT = 60.0
GATEWAY_HEALTH_TIMEOUT = 15.0
SPACE_MARGIN = 64 * 1024 * 1024
OBSERVABILITY_HOME_ENV = "POWERCONTEXT_OBSERVABILITY_HOME"
OBSERVABILITY_EXTRAS = ("tracing-otlp",)
GATEWAY_DRAIN_SECONDS = gateway_service.STOP_TIMEOUT_SECONDS
_RELEASE = re.compile(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?")
_COMPILED = re.compile(r"^powercontext==(?P<version>\S+)$", re.MULTILINE)
_SERVER_SETTING_PREFIX = "POWERCONTEXT_SERVER_"
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|PWD|CREDENTIAL|HEADERS|COOKIE", re.IGNORECASE)
# Modules this process may still need after uv replaced the package on disk; imported before the swap.
_PRELOAD = (
    "powercontext.service.probe",
    "powercontext.service.model",
    "powercontext.service.environment",
    "encodings.idna",
    "click.termui",
)


class ExitCode(IntEnum):
    OK = 0
    FAILED = 1
    USAGE = 2


class UpdateError(Exception):
    """``pc update`` stops here; ``code`` says whether anything was changed (1) or not (2)."""

    def __init__(
        self,
        message: str,
        code: ExitCode = ExitCode.USAGE,
        *,
        action: str = "refused",
        recovery: Sequence[str] = (),
        update_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.action = action
        self.recovery = list(recovery)
        self.update_id = update_id


class _Abort(Exception):
    """Stop before any program was replaced; the old services are started again."""

    def __init__(self, message: str, recovery: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.recovery = list(recovery)


class _Undo(Exception):
    """Replacing programs failed while the database is untouched; the old release is put back."""


class _MigrationFailed(Exception):
    """``db-migrate apply`` did not finish; nothing is restored and nothing is started."""


class _StartFailed(Exception):
    """The migrated database is ready but the new Core did not start."""


def _platform() -> str:
    return sys.platform


def _interactive() -> bool:
    return sys.stdin.isatty()


def _core_ready(endpoint: str) -> bool:
    from powercontext.service.model import ProbeState
    from powercontext.service.probe import probe_readiness

    return probe_readiness(endpoint).state is ProbeState.LIVE


# Secrets


class Redactor:
    """Replace every secret value read from the settings files in anything ``pc update`` prints."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def add(self, value: str | None) -> None:
        if value and len(value) >= 4:
            self._secrets.add(value)

    def add_url(self, url: str | None) -> None:
        if not url:
            return
        parsed = urlsplit(url)
        if parsed.password:
            self.add(parsed.password)
        if parsed.username and parsed.password:
            self.add(f"{parsed.username}:{parsed.password}")

    def add_environment(self, values: Mapping[str, str]) -> None:
        for name, value in values.items():
            if _SECRET_NAME.search(name):
                self.add(value)
            self.add_url(value)
            with suppress(ValueError, RecursionError):
                self._add_json(name, json.loads(value))

    def _add_json(self, name: str, value: object) -> None:
        """Settings such as ``POWERCONTEXT_SERVER_DATABASE`` hold JSON; their secret fields count too."""

        if isinstance(value, dict):
            for key, item in value.items():
                self._add_json(str(key), item)
        elif isinstance(value, list):
            for item in value:
                self._add_json(name, item)
        elif isinstance(value, str):
            if _SECRET_NAME.search(name):
                self.add(value)
            self.add_url(value)

    def __call__(self, text: str) -> str:
        for value in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(value, "***")
        return text


def _read_values(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    try:
        return parse_environment(read_protected_file(path).content.decode("utf-8"))
    except (OSError, UnicodeError, EnvironmentFileError, ProtectedEnvironmentFileError):
        return {}


def _ambient_core_setting(name: str) -> bool:
    """A shell variable that would change which data and settings a Core command uses."""

    folded = name.casefold()
    return folded == POWERCONTEXT_HOME_ENV.casefold() or folded.startswith(_SERVER_SETTING_PREFIX.casefold())


def _core_environment(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of Core's commands: like Core's service, they see only its registered configuration."""

    environment = {name: value for name, value in os.environ.items() if not _ambient_core_setting(name)}
    return {**environment, **(extra or {})}


# External programs


class Tools:
    """``uv`` and the installed ``powercontext``; each call is a subprocess so this process imports nothing new."""

    def __init__(self, installation: Installation, *, index_url: str | None = None) -> None:
        self.installation = installation
        self.index_url = index_url or installation.index_url
        self._tool_bin = installation.tool_bin

    @property
    def uv(self) -> str:
        found = shutil.which("uv")
        if found is None:
            raise UpdateError("pc update needs uv on PATH; install it from https://docs.astral.sh/uv/")
        return found

    def run(
        self,
        command: Sequence[str],
        *,
        timeout: float | None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> _Result:
        try:
            completed = subprocess.run(  # noqa: S603 - fixed programs with arguments, no shell.
                list(command),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                cwd=cwd,
                env=dict(env) if env is not None else None,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError) as error:
            return _Result(127, "", f"{Path(command[0]).name} could not run ({type(error).__name__})")
        return _Result(completed.returncode, completed.stdout or "", completed.stderr or "")

    def _index(self) -> list[str]:
        return ["--default-index", self.index_url] if self.index_url else []

    def latest(self, *, pre: bool) -> str:
        """Return the newest release ``uv`` finds on the configured index, like the install script does."""

        found = self._resolve("powercontext", pre=pre)
        if found is None:
            raise UpdateError(
                "uv did not find a PowerContext release on the package index; check the index "
                "(`--index-url URL`) or pass `--version X`",
                ExitCode.FAILED,
            )
        return found

    def published(self, release: str) -> bool:
        """Whether the package index has exactly ``release``."""

        return self._resolve(f"powercontext=={release}", pre=True) == release

    def _resolve(self, requirement: str, *, pre: bool) -> str | None:
        with tempfile.TemporaryDirectory(prefix="pc-update-") as temporary:
            root = Path(temporary)
            (root / "release.in").write_text(f"{requirement}\n", encoding="utf-8")
            # Ignore the invoking project's settings while keeping the user's own uv configuration.
            (root / "uv.toml").write_text("", encoding="utf-8")
            command = [
                self.uv,
                "pip",
                "compile",
                "--project",
                str(root),
                "--no-deps",
                "--upgrade",
                "--resolution",
                "highest",
                "--prerelease",
                "allow" if pre else "disallow",
                "--python",
                self.installation.python,
                "--no-python-downloads",
                "--no-header",
                "--no-annotate",
                "--no-generate-hashes",
                "--output-file",
                str(root / "release.txt"),
                str(root / "release.in"),
                *self._index(),
            ]
            result = self.run(command, timeout=UV_TIMEOUT, cwd=root)
            output = (root / "release.txt").read_text(encoding="utf-8") if result.code == 0 else ""
        match = _COMPILED.search(output)
        if match is None or _RELEASE.fullmatch(match.group("version")) is None:
            return None
        return match.group("version")

    def isolated(
        self, release: str, *arguments: str, timeout: float | None = UV_TIMEOUT, cwd: Path | None = None
    ) -> _Result:
        """Run ``powercontext`` of ``release`` from a throwaway uv environment; nothing installed is touched.

        Like :meth:`powercontext`, the command sees only Core's registered configuration.
        """

        return self.run(
            [
                self.uv,
                "tool",
                "run",
                "--isolated",
                "--python",
                self.installation.python,
                "--no-python-downloads",
                "--from",
                self.installation.requirement(release),
                *self._index(),
                "powercontext",
                *arguments,
            ],
            timeout=timeout,
            cwd=cwd,
            env=_core_environment(),
        )

    def install(self, release: str, *, offline: bool = False) -> _Result:
        command = [
            self.uv,
            "tool",
            "install",
            "--force",
            "--python",
            self.installation.python,
            "--no-python-downloads",
            self.installation.requirement(release),
            *self._index(),
        ]
        if offline:
            command.append("--offline")
        return self.run(command, timeout=UV_TIMEOUT)

    def tool_bin(self) -> Path:
        if self._tool_bin is None:
            result = self.run([self.uv, "tool", "dir", "--bin"], timeout=60)
            location = result.out.strip().splitlines()[-1:] if result.code == 0 else []
            if not location:
                raise UpdateError("`uv tool dir --bin` did not report where uv installs commands", ExitCode.FAILED)
            self._tool_bin = Path(location[0])
        return self._tool_bin

    def powercontext(
        self,
        *arguments: str,
        timeout: float | None = COMMAND_TIMEOUT,
        cwd: Path | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> _Result:
        """Run the installed ``powercontext`` with Core's registered configuration only, plus ``extra_env``."""

        name = "powercontext.exe" if _platform() == "win32" else "powercontext"
        command = [str(self.tool_bin() / name), *arguments]
        return self.run(command, timeout=timeout, cwd=cwd, env=_core_environment(extra_env))

    def installed_version(self) -> str | None:
        result = self.powercontext("--version", timeout=60)
        reported = result.out.strip()
        return reported if result.code == 0 and _RELEASE.fullmatch(reported) else None


@dataclass(frozen=True)
class _Result:
    code: int
    out: str
    err: str

    def payload(self) -> dict[str, object]:
        """The last JSON object a ``db-migrate`` command printed; its exit code is never used."""

        for line in reversed(self.out.strip().splitlines()):
            with suppress(ValueError):
                loaded = json.loads(line)
                if isinstance(loaded, dict):
                    return paths.as_dict(loaded)
        return {"state": "blocked", "error": "no_result", "message": "the command printed no JSON result"}

    def reason(self) -> str:
        lines = [line for line in (self.err or self.out).strip().splitlines() if line.strip()]
        return f"exit {self.code}" + (f": {lines[-1].strip()[:300]}" if lines else "")


def _migration_text(payload: Mapping[str, object]) -> str:
    parts = [str(payload.get("state", "unknown"))]
    for name in ("error", "message"):
        value = payload.get(name)
        if isinstance(value, str) and value:
            parts.append(value[:300])
    return ": ".join(parts)


# Release manifest


@dataclass(frozen=True)
class Manifest:
    release: str
    source: str
    existing_databases: str
    requires_migration_from: tuple[str, ...] | None
    gateway_binaries: dict[str, str]
    min_updater_version: str | None


def _download_bases(release: str) -> list[str]:
    bases: list[str] = []
    gateway_base = os.environ.get(gateway_release.DOWNLOAD_URL_ENV)
    release_base = os.environ.get(RELEASE_DOWNLOAD_URL_ENV)
    if gateway_base:
        bases.append(gateway_base)
    if release_base:
        bases.append(release_base.replace("{version}", release))
    bases.append(GITHUB_RELEASE_URL.format(version=release))
    return [base.rstrip("/") for base in bases]


def _allowed_url(url: str) -> bool:
    from powercontext.transport import is_loopback_host

    parsed = urlsplit(url)
    if parsed.username or parsed.password or parsed.query:
        return False
    return parsed.scheme == "https" or (parsed.scheme == "http" and is_loopback_host(parsed.hostname or ""))


def fetch_manifest(release: str) -> tuple[Manifest | None, str]:
    """Return the release manifest from the first source that has one, or why there is none."""

    notes: list[str] = []
    for base in _download_bases(release):
        url = f"{base}/{MANIFEST_NAME}"
        if not _allowed_url(url):
            notes.append(f"{endpoints.display_url(base) or base}: not an https URL")
            continue
        try:
            request = Request(url, headers={"User-Agent": "powercontext-pc"})  # noqa: S310 - scheme checked above.
            with urlopen(request, timeout=MANIFEST_TIMEOUT) as response:  # noqa: S310
                final = response.geturl()
                content = response.read(MANIFEST_LIMIT + 1) if _allowed_url(final) else None
        except HTTPError as error:
            error.close()
            notes.append(f"{endpoints.display_url(base)}: HTTP {error.code}")
            continue
        except (OSError, URLError) as error:
            notes.append(f"{endpoints.display_url(base)}: {type(error).__name__}")
            continue
        if content is None:
            notes.append(f"{endpoints.display_url(base)}: redirected to a URL that is not https")
            continue
        return _parse_manifest(content, release, url), f"read from {endpoints.display_url(base)}"
    return None, "no release manifest was found (" + "; ".join(notes) + ")"


def _parse_manifest(content: bytes, release: str, url: str) -> Manifest:
    try:
        data = paths.as_dict(json.loads(content)) if len(content) <= MANIFEST_LIMIT else {}
    except ValueError:
        data = {}
    if data.get("format") != MANIFEST_FORMAT:
        raise UpdateError(
            f"{MANIFEST_NAME} of {release} has a format this pc does not know; "
            "update pc with the install script first, then run `pc update`",
            ExitCode.FAILED,
        )
    if data.get("release") != release:
        raise UpdateError(f"{MANIFEST_NAME} at {url} describes another release; nothing was changed", ExitCode.FAILED)
    schema = paths.as_dict(data.get("schema"))
    existing = schema.get("existing_databases", "supported")
    sources = schema.get("requires_migration_from")
    binaries: dict[str, str] = {}
    gateway = paths.as_dict(paths.as_dict(data.get("components")).get("gateway"))
    artifacts = gateway.get("artifacts")
    for artifact in artifacts if isinstance(artifacts, list) else []:
        item = paths.as_dict(artifact)
        target, digest = item.get("target"), item.get("binary_sha256")
        if isinstance(target, str) and isinstance(digest, str):
            binaries[target] = digest
    minimum = data.get("min_updater_version")
    return Manifest(
        release=release,
        source=endpoints.display_url(url) or url,
        existing_databases=existing if isinstance(existing, str) else "supported",
        requires_migration_from=tuple(item for item in sources if isinstance(item, str))
        if isinstance(sources, list)
        else None,
        gateway_binaries=binaries,
        min_updater_version=minimum if isinstance(minimum, str) else None,
    )


# Survey: what is installed and where it would go; read-only.


@dataclass
class Survey:
    installation: Installation
    platform: str
    core_version: str
    core: up_module.CoreSnapshot | None
    manager: gateway_service.GatewayService | None
    registration: gateway_service.Registration | None
    database: snapshots.DatabaseTarget
    core_env: Path | None
    target: str | None = None
    latest: str | None = None
    manifest: Manifest | None = None
    manifest_note: str = "not checked"
    migration: str = "unknown"
    explicit: bool = False
    blockers: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)

    @property
    def gateway_definition(self) -> gateway_service.GatewayDefinition | None:
        registration = self.registration
        if registration is None or registration.state is not gateway_service.RegistrationState.INSTALLED:
            return None
        return registration.definition

    @property
    def gateway_version(self) -> str | None:
        definition = self.gateway_definition
        return definition.version if definition is not None else None

    @property
    def gateway_needs_repair(self) -> bool:
        return self.gateway_version is not None and self.gateway_version != self.core_version

    @property
    def update_needed(self) -> bool:
        """A newer release, or the same release with a Gateway on another one; never an older release."""

        target, current = _version(self.target), _version(self.core_version)
        if target is None or current is None:
            return False
        if target > current:
            return True
        return target == current and self.gateway_version is not None and self.gateway_version != self.target

    @property
    def ahead_of_target(self) -> bool:
        """Core is newer than the release found, as a development build or after a newer install is."""

        target, current = _version(self.target), _version(self.core_version)
        return target is not None and current is not None and current > target

    @property
    def core_registered(self) -> bool:
        return self.core is not None and self.core.owner is CoreOwner.CLI and self.core.definition is not None


def _survey(options: Options, tools: Tools, redact: Redactor) -> Survey:
    installation = tools.installation
    platform = _platform()
    try:
        current = version("powercontext")
    except PackageNotFoundError as error:
        raise UpdateError("the powercontext package metadata is missing; reinstall PowerContext") from error
    try:
        core: up_module.CoreSnapshot | None = up_module.core_control().inspect()
    except up_module.UpError:
        core = None
    manager = up_module.gateway_service_manager() if platform != "win32" else None
    registration = manager.inspect() if manager is not None else None
    definition = core.definition if core is not None else None
    core_env = Path(definition.env_file.path) if definition is not None and definition.env_file is not None else None
    values = _read_values(core_env)
    redact.add_environment(values)
    gateway_def = registration.definition if registration is not None else None
    if gateway_def is not None:
        redact.add_environment(_read_values(Path(gateway_def.env_file.path)))
    redact.add_url(tools.index_url)
    database = (
        snapshots.database_target(values, Path(definition.data_dir))
        if definition is not None and core is not None and core.owner is CoreOwner.CLI
        else snapshots.DatabaseTarget("none")
    )
    installation = _effective_extras(installation, database, values, definition, platform)
    tools.installation = installation
    survey = Survey(installation, platform, current, core, manager, registration, database, core_env)
    _choose_target(survey, options, tools)
    _judge(survey)
    if survey.update_needed and definition is not None and survey.core_registered:
        problem = _data_dir_problem(Path(definition.data_dir), core_env)
        if problem is not None:
            survey.blockers.append(problem)
    return survey


def _data_dir_problem(registered: Path, core_env: Path | None) -> str | None:
    """Name a registered data directory that Core's settings do not name, before any service stops.

    The update registers Core again with ``service install``, which takes the directory from the settings, as Core's
    commands do, so the two must agree. Settings that cannot be read are left to those commands to report.
    """

    try:
        from powercontext.server.configuration import ServerConfigurationError, server_settings_context
    except ImportError:
        return None
    try:
        values = parse_environment(read_protected_file(core_env).content.decode("utf-8")) if core_env else {}
        ambient = {name for name in os.environ if _ambient_core_setting(name)}
        with environment_context({}, clear=ambient), server_settings_context(environment=values):
            named = powercontext_data_dir()
    except (OSError, UnicodeError, EnvironmentFileError, ProtectedEnvironmentFileError, ServerConfigurationError):
        return None
    if named.resolve() == registered.expanduser().resolve():
        return None
    if core_env is None:
        return (
            f"Core's service keeps its data in {registered}, but without a settings file Core uses {named}, which "
            f"re-registering it would switch to; register Core with a settings file that holds "
            f"{POWERCONTEXT_HOME_ENV}={registered} (`powercontext service install --env-file FILE`), then run pc "
            "update again"
        )
    return (
        f"Core's service keeps its data in {registered}, but its settings file {core_env} names {named}, which "
        f"re-registering it would switch to; put {POWERCONTEXT_HOME_ENV}={registered} in that file (or move the data "
        f"there), run `powercontext service install --env-file {shlex.quote(str(core_env))}`, then run pc update again"
    )


def _effective_extras(
    installation: Installation,
    database: snapshots.DatabaseTarget,
    core_values: Mapping[str, str],
    core_definition: ServiceDefinition | None,
    platform: str,
) -> Installation:
    """Add the extras ``pc up`` installed or Core uses, which uv's receipt does not list.

    ``pc up`` installs seekdb and the knowledge-base dependencies with ``uv pip install``, which leaves the receipt
    alone, so ``uv tool install --force`` of the receipt's extras alone would remove them.
    """

    if installation.method is not InstallMethod.UV_TOOL:
        return installation
    extras = set(installation.extras)
    if (database.kind == "seekdb" and platform in components.SEEKDB_PLATFORMS) or components.extras_installed(
        components.SEEKDB_EXTRAS
    ):
        extras.update(components.SEEKDB_EXTRAS)
    configured = core_values.get(components.PLUGINS_DIR_ENV)
    plugins = Path(configured) if configured else paths.plugins_dir()
    if (
        components.extras_installed(components.KNOWLEDGE_BASE_EXTRAS)
        or (plugins / components.KNOWLEDGE_BASE / "plugin.py").is_file()
    ):
        extras.update(components.KNOWLEDGE_BASE_EXTRAS)
    observed = core_definition is not None and core_definition.observability_home is not None
    if observed and components.extras_installed(OBSERVABILITY_EXTRAS):
        extras.update(OBSERVABILITY_EXTRAS)
    if extras == set(installation.extras):
        return installation
    return dataclasses.replace(installation, extras=tuple(sorted(extras)))


def _version(value: str | None) -> Version | None:
    if value is None:
        return None
    try:
        return Version(value)
    except InvalidVersion:
        return None


def _choose_target(survey: Survey, options: Options, tools: Tools) -> None:
    if options.version is not None:
        if _RELEASE.fullmatch(options.version) is None:
            raise UpdateError(f"--version takes a release such as 1.7.0, not {options.version!r}")
        survey.explicit = True
        _require_published(survey, options.version, tools)
        survey.target = options.version
    else:
        try:
            survey.latest = tools.latest(pre=options.pre)
        except UpdateError as error:
            if survey.installation.method is InstallMethod.UV_TOOL:
                raise
            survey.notices.append(str(error))
            return
        survey.target = survey.latest
    if survey.target is not None and survey.update_needed:
        survey.manifest, survey.manifest_note = fetch_manifest(survey.target)


def _require_published(survey: Survey, release: str, tools: Tools) -> None:
    """An explicit ``--version`` must exist on the package index; a missing release manifest alone is not enough."""

    try:
        published = tools.published(release)
    except UpdateError:
        # No uv: only an install pc update does not manage gets this far, and it is never changed.
        if survey.installation.method is InstallMethod.UV_TOOL:
            raise
        return
    if not published:
        index = f" {journal.redact_url(tools.index_url)}" if tools.index_url else ""
        raise UpdateError(
            f"PowerContext {release} was not found on the package index{index} (or the index cannot be reached); "
            "check the version with `pc update --check`, or choose another index with `--index-url URL`",
            action="not_found",
        )


def _rollback_ids() -> list[str]:
    usable = {
        Status.COMPLETED.value,
        Status.MIGRATION_FAILED.value,
        Status.START_FAILED.value,
        Status.ROLLBACK_FAILED.value,
        Status.ROLLING_BACK.value,
    }
    return [record.update_id for record in journal.list_records() if record.status in usable]


def _judge(survey: Survey) -> None:
    target, current, manifest = survey.target, survey.core_version, survey.manifest
    if target is None:
        return
    if _version(current) is None:
        survey.blockers.append(f"{current} is not a release version; this looks like a development install")
    elif survey.explicit and survey.ahead_of_target:
        rollback = _rollback_ids()
        survey.blockers.append(
            f"{target} is older than the installed {current}; pc update never downgrades because an older Core "
            "cannot open a database a newer one migrated"
            + (f". To go back, use `pc update --rollback {rollback[-1]}`" if rollback else "")
        )
    if survey.gateway_needs_repair:
        survey.notices.append(
            f"the Gateway runs pc-gateway {survey.gateway_version} but Core is {current}; "
            f"pc update puts both on {target}"
        )
    if manifest is None:
        survey.migration = "unknown" if survey.database.has_data() else "not_required"
        return
    if manifest.min_updater_version is not None and _older(current, manifest.min_updater_version):
        survey.blockers.append(
            f"{target} needs pc {manifest.min_updater_version} or newer to update; update with the install script"
        )
    if manifest.existing_databases == "new_only" and survey.database.has_data():
        survey.blockers.append(
            f"release {target} is published for new databases only and has no tested upgrade path for the "
            "existing data; wait for the next release"
        )
    if not survey.database.has_data():
        survey.migration = "not_required"
    elif manifest.requires_migration_from is not None:
        survey.migration = "required" if current in manifest.requires_migration_from else "not_required"


def _older(current: str, minimum: str) -> bool:
    try:
        return Version(current) < Version(minimum)
    except InvalidVersion:
        return True


# Options and reports


@dataclass
class Options:
    check: bool = False
    version: str | None = None
    pre: bool = False
    yes: bool = False
    accept_db_migrate: bool = False
    rollback: str | None = None
    resume: bool = False
    prune: bool = False
    index_url: str | None = None
    snapshot_dir: Path | None = None
    json_output: bool = False
    interactive: bool = False


@dataclass
class Report:
    action: str
    code: ExitCode = ExitCode.OK
    update_id: str | None = None
    survey: Survey | None = None
    record: UpdateRecord | None = None
    message: str | None = None
    recovery: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    extra: dict[str, object] = field(default_factory=dict)

    def as_json(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema_version": SCHEMA_VERSION,
            "ok": self.code is ExitCode.OK,
            "action": self.action,
            "update_id": self.update_id,
            "message": self.message,
            "recovery": list(self.recovery),
            "notices": list(self.notices),
        }
        if self.survey is not None:
            payload.update(_survey_json(self.survey))
        if self.record is not None:
            payload["update"] = {
                "status": self.record.status,
                "phase": self.record.phase,
                "snapshot": self.record.snapshot_dir,
                "database": dataclasses.asdict(self.record.database),
            }
        payload.update(self.extra)
        return payload


def _survey_json(survey: Survey) -> dict[str, object]:
    manifest = survey.manifest
    return {
        "install": survey.installation.as_json(),
        "platform": survey.platform,
        "current": {"core": survey.core_version, "gateway": survey.gateway_version},
        "target": survey.target,
        "latest": survey.latest,
        "update_available": survey.update_needed,
        "gateway_repair": survey.gateway_needs_repair,
        "core_managed_by": survey.core.owner.value if survey.core is not None else None,
        "database": {
            "kind": survey.database.kind,
            "location": str(survey.database.location) if survey.database.location is not None else None,
        },
        "db_migrate": survey.migration,
        "manifest": {
            "found": manifest is not None,
            "note": survey.manifest_note,
            "existing_databases": manifest.existing_databases if manifest is not None else None,
        },
        "blockers": list(survey.blockers),
        "unfinished": [
            {"update_id": record.update_id, "status": record.status, "phase": record.phase}
            for record in journal.unfinished_records()
        ],
        "rollback_available": _rollback_ids(),
    }


# --check


def run_check(options: Options, redact: Redactor) -> Report:
    installation = journal.detect_installation()
    tools = Tools(installation, index_url=options.index_url)
    survey = _survey(options, tools, redact)
    notices = list(survey.notices)
    if installation.method is not InstallMethod.UV_TOOL:
        notices.insert(0, _unmanaged_notice(installation, survey.target))
    if survey.platform == "win32" and survey.update_needed:
        notices.append(_windows_notice(installation, survey.target))
    action = "update_available" if survey.update_needed else "up_to_date"
    code = ExitCode.USAGE if survey.blockers else ExitCode.OK
    return Report(action="blocked" if code is ExitCode.USAGE else action, code=code, survey=survey, notices=notices)


def _unmanaged_notice(installation: Installation, target: str | None) -> str:
    return (
        f"pc update does not manage this {installation.method.value} install; "
        f"upgrade with: {journal.upgrade_command(installation, target)}"
    )


def _windows_notice(installation: Installation, target: str | None) -> str:
    command = journal.uv_install_command(installation, target or "<version>")
    return (
        "on native Windows pc update only checks: there is no Gateway, and a running powercontext.exe cannot be "
        f"replaced in place. Stop Core (`powercontext service stop`), then run: {command}; "
        "then `powercontext service install` and `powercontext service start`"
    )


# The update


def run_update(options: Options, redact: Redactor) -> Report:
    installation = journal.detect_installation()
    tools = Tools(installation, index_url=options.index_url)
    if installation.method is not InstallMethod.UV_TOOL or _platform() == "win32":
        # Only explains another upgrade path; refused before any lock file is created.
        _refuse_unless_managed(_survey(options, tools, redact))
    with journal.update_lock():
        survey = _survey(options, tools, redact)
        _refuse_unless_managed(survey)
        # Before "already up to date": after a failed migration or start the new release is already installed.
        _refuse_unfinished()
        if survey.blockers:
            raise UpdateError("; ".join(survey.blockers))
        if not survey.update_needed:
            return Report("up_to_date", survey=survey, notices=survey.notices, message="already up to date")
        _refuse_unless_safe(survey)
        update_id = journal.new_update_id(survey.target or "")
        snapshot_dir = _snapshot_root(options, update_id)
        binary = _preflight(survey, tools, snapshot_dir)
        consent = _confirm(survey, options, update_id, snapshot_dir, redact)
        record = _new_record(survey, tools, update_id, snapshot_dir, binary, consent)
        context = _Context(record, tools, survey.manager, survey.registration, redact, list(survey.notices))
        context.core_definition = (
            survey.core.definition.as_dict() if survey.core is not None and survey.core.definition else None
        )
        report = _execute(context)
        report.survey = survey
        return report


def _refuse_unless_managed(survey: Survey) -> None:
    installation = survey.installation
    if installation.method is not InstallMethod.UV_TOOL:
        raise UpdateError(
            f"PowerContext here is a {installation.method.value} install ({installation.detail}), which pc update "
            f"does not change; upgrade it with: {journal.upgrade_command(installation, survey.target)}",
            action="manual",
        )
    if survey.platform == "win32":
        raise UpdateError(_windows_notice(installation, survey.target), action="manual")
    core = survey.core
    if core is not None and core.owner is CoreOwner.DESKTOP:
        raise UpdateError("Core is managed by PowerContext Desktop; update it from Desktop", action="manual")
    if core is not None and core.owner in {CoreOwner.EXTERNAL, CoreOwner.CONFLICT, CoreOwner.UNKNOWN}:
        raise UpdateError(
            "Core runs outside pc or its registration cannot be used safely; stop it and check `pc status` first"
        )


def _refuse_unfinished() -> None:
    """Refuse while an earlier update still has to be continued or undone."""

    unfinished = journal.unfinished_records()
    if not unfinished:
        return
    last = unfinished[-1]
    refusal = _going_back_refusal(last)
    if refusal is not None:
        raise refusal
    raise UpdateError(
        f"update {last.update_id} did not finish ({last.status}); continue it with `pc update --resume` or undo "
        f"it with `pc update --rollback {last.update_id}`",
        update_id=last.update_id,
    )


def _going_back_refusal(record: UpdateRecord) -> UpdateError | None:
    """Going back from ``record`` failed or was interrupted: only ``--rollback`` may continue it."""

    if record.status == Status.ROLLBACK_FAILED.value:
        problem = "failed earlier"
    elif record.status == Status.ROLLING_BACK.value:
        problem = f"was interrupted before {record.from_version} ran again"
    else:
        return None
    return UpdateError(
        f"going back from update {record.update_id} {problem}; run `pc update --rollback {record.update_id}`"
        + (" again" if record.status == Status.ROLLBACK_FAILED.value else " to finish it"),
        update_id=record.update_id,
    )


def _refuse_unless_safe(survey: Survey) -> None:
    if survey.blockers:
        raise UpdateError("; ".join(survey.blockers))
    registration = survey.registration
    if registration is not None and registration.state is gateway_service.RegistrationState.FOREIGN:
        raise UpdateError(f"the Gateway service file was not written by pc ({registration.detail}); move it away first")
    definition = survey.core.definition if survey.core is not None else None
    if definition is not None and survey.core_registered:
        executable = os.path.abspath(definition.python_executable)
        if not Path(executable).is_relative_to(os.path.abspath(sys.prefix)):
            raise UpdateError(
                f"Core's service runs {executable}, not this uv tool install; update that installation instead"
            )
    if survey.database.kind == "oceanbase":
        steps = snapshots.oceanbase_steps(
            str(survey.core_env) if survey.core_env else None,
            survey.core_version,
            survey.target or "<version>",
            journal.uv_install_command(survey.installation, survey.target or "<version>"),
        )
        raise UpdateError(steps[0], action="manual_migration", recovery=steps[1:])
    if survey.database.kind not in {"none", "sqlite", "seekdb"}:
        raise UpdateError(f"Core's database ({survey.database.kind}) cannot be inspected safely; check its settings")


def _preflight(survey: Survey, tools: Tools, snapshot_dir: Path) -> gateway_release.GatewayBinary | None:
    """Everything that can fail before a service stops: package install, Gateway download, disk space."""

    target = survey.target or ""
    probe = tools.isolated(target, "--version")
    if probe.code != 0 or probe.out.strip() != target:
        raise UpdateError(
            f"powercontext {target} could not be installed on this machine ({probe.reason()}); nothing was changed",
            ExitCode.FAILED,
        )
    gateway_due = survey.gateway_definition is not None and survey.gateway_version != target
    binary = _download_gateway(survey) if gateway_due else None
    _check_space(survey, snapshot_dir)
    return binary


@contextmanager
def _gateway_download_base(release: str) -> Iterator[None]:
    """Point the Gateway download at ``POWERCONTEXT_RELEASE_DOWNLOAD_URL`` when only that one is set."""

    release_base = os.environ.get(RELEASE_DOWNLOAD_URL_ENV)
    if os.environ.get(gateway_release.DOWNLOAD_URL_ENV) or not release_base:
        yield
        return
    os.environ[gateway_release.DOWNLOAD_URL_ENV] = release_base.replace("{version}", release)
    try:
        yield
    finally:
        os.environ.pop(gateway_release.DOWNLOAD_URL_ENV, None)


def _download_gateway(survey: Survey) -> gateway_release.GatewayBinary:
    target = survey.target or ""
    try:
        platform_target = gateway_release.platform_target()
        with _gateway_download_base(target):
            binary = gateway_release.download(target, platform_target)
    except (gateway_release.GatewayReleaseError, gateway_release.GatewayPlatformError) as error:
        raise UpdateError(f"{error}; nothing was changed", ExitCode.FAILED) from error
    expected = survey.manifest.gateway_binaries.get(platform_target) if survey.manifest is not None else None
    if expected is not None and expected != binary.sha256:
        raise UpdateError(
            f"the downloaded pc-gateway does not match the release manifest ({MANIFEST_NAME}); nothing was changed",
            ExitCode.FAILED,
        )
    if expected is None:
        survey.notices.append("the Gateway was checked against its own .sha256 and manifest only")
    return binary


def _check_space(survey: Survey, snapshot_dir: Path) -> None:
    database = survey.database
    if not database.local or survey.migration == "not_required" or database.location is None:
        return
    needed = int(database.size() * 1.2) + SPACE_MARGIN
    for place in {snapshot_dir, database.location.parent}:
        existing = place
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        free = shutil.disk_usage(existing).free
        if free < needed:
            raise UpdateError(
                f"{existing} has {_size(free)} free but the backup needs about {_size(needed)}; free some space "
                "or choose another place with `--snapshot-dir PATH`",
                ExitCode.FAILED,
            )


def _size(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if amount < 1024 or unit == "GB":
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} TB"  # pragma: no cover


# Confirmation


def _backup_text(survey: Survey) -> str:
    database = survey.database
    if database.kind == "sqlite":
        return (
            "db-migrate creates an SQLite recovery point (--backup auto) and pc update copies "
            f"{database.location}{snapshots.STATE_SUFFIX}"
        )
    if database.kind == "seekdb":
        return f"pc update copies the stopped seekdb directory {database.location} and its migration records"
    return "no database to back up"


def confirmation_text(survey: Survey, update_id: str, snapshot_dir: Path) -> str:
    gateway = (
        f"{survey.gateway_version} -> {survey.target}" if survey.gateway_version is not None else "not managed by pc"
    )
    migration = {
        "required": "REQUIRED: the database schema changes; it is backed up first",
        "not_required": "not needed",
        "unknown": "not known before the services stop (no release manifest); it is checked then, and a needed "
        "migration only runs when you accept it here",
    }[survey.migration]
    location = f"  {survey.database.location}" if survey.database.location is not None else ""
    lines = [
        f"PowerContext {survey.core_version} -> {survey.target} (Core and pc-gateway together)",
        f"core       {survey.core_version} -> {survey.target}  ({survey.installation.requirement(survey.target or '')})",
        f"gateway    {gateway}",
        f"database   {survey.database.kind}{location}",
        f"manifest   {survey.manifest_note}",
        f"db-migrate {migration}",
    ]
    if survey.migration != "not_required" and survey.database.local:
        lines.append(f"backup     {_backup_text(survey)}")
    lines += [
        f"snapshot   {snapshot_dir}",
        f"downtime   Gateway drain up to {GATEWAY_DRAIN_SECONDS}s, Core restart"
        + (", database copy and migration" if survey.migration != "not_required" else ""),
        f"rollback   pc update --rollback {update_id}",
    ]
    if survey.migration != "not_required":
        lines.append(
            "           once the migration starts, going back restores the snapshot; data written after the "
            "update is not kept"
        )
    lines.extend(f"note       {notice}" for notice in survey.notices)
    return "\n".join(lines)


def _confirm(survey: Survey, options: Options, update_id: str, snapshot_dir: Path, redact: Redactor) -> bool:
    """Ask once; return whether a database migration may run."""

    migration_possible = survey.migration != "not_required"
    if options.interactive:
        typer.echo(redact(confirmation_text(survey, update_id, snapshot_dir)))
        if not typer.confirm("Continue?", default=False):
            raise UpdateError("cancelled; nothing was changed", action="cancelled")
        return migration_possible
    if not options.yes:
        raise UpdateError(
            "pc update stops and replaces the services; run it in a terminal to confirm, or pass --yes"
            + (" --accept-db-migrate (this update may migrate the database)" if migration_possible else "")
        )
    if survey.migration == "required" and not options.accept_db_migrate:
        raise UpdateError(
            f"updating to {survey.target} migrates the database ({_backup_text(survey)}); "
            "pass --accept-db-migrate together with --yes to allow it. Nothing was stopped"
        )
    return migration_possible and options.accept_db_migrate


def _snapshot_root(options: Options, update_id: str) -> Path:
    if options.snapshot_dir is not None:
        return options.snapshot_dir.expanduser().resolve() / update_id
    return journal.updates_dir() / update_id


def _new_record(
    survey: Survey,
    tools: Tools,
    update_id: str,
    snapshot_dir: Path,
    binary: gateway_release.GatewayBinary | None,
    consent: bool,
) -> UpdateRecord:
    target = survey.target or ""
    core = survey.core
    definition = survey.gateway_definition
    url = None
    if definition is not None:
        url = endpoints.gateway_endpoint(endpoints.read_gateway_env(Path(definition.env_file.path))).url
    record = UpdateRecord(
        update_id=update_id,
        from_version=survey.core_version,
        to_version=target,
        python=survey.installation.python,
        tool_bin=str(tools.tool_bin()),
        extras=list(survey.installation.extras),
        snapshot_dir=str(snapshot_dir),
        index_url=journal.redact_url(tools.index_url),
        core_registered=survey.core_registered,
        core_was_running=bool(core is not None and core.running and survey.core_registered),
        core_env_file=str(survey.core_env) if survey.core_env is not None else None,
        core_endpoint=core.endpoint if core is not None else None,
        core_observability_home=(
            core.definition.observability_home if core is not None and core.definition is not None else None
        ),
        migration_consented=consent,
        database=journal.DatabaseRecord(
            kind=survey.database.kind,
            location=str(survey.database.location) if survey.database.location is not None else None,
            migration=survey.migration,
        ),
        gateway=journal.GatewayRecord(
            registered=definition is not None,
            was_running=bool(
                survey.registration is not None and survey.registration.manager is gateway_service.ManagerState.ACTIVE
            ),
            url=url,
            old_binary=definition.binary if definition is not None else None,
            old_sha256=definition.binary_sha256 if definition is not None else None,
            old_version=definition.version if definition is not None else None,
            new_binary=str(binary.path) if binary is not None else None,
            new_sha256=binary.sha256 if binary is not None else None,
            new_version=binary.version if binary is not None else None,
        ),
    )
    record.save()
    return record


# Execution


@dataclass
class _Context:
    record: UpdateRecord
    tools: Tools
    manager: gateway_service.GatewayService | None
    registration: gateway_service.Registration | None
    redact: Redactor
    notices: list[str]
    core_definition: dict[str, object] | None = None


def _execute(context: _Context) -> Report:
    record = context.record
    try:
        _stop_services(context)
        _final_check(context)
        _take_snapshot(context)
    except _Abort as error:
        restarted = _start_services(context)
        record.advance(record.phase, status=Status.ABORTED, error=str(error))
        note = "the old services run again" if restarted else "the old services could not all be started again"
        return Report(
            "aborted",
            ExitCode.FAILED,
            update_id=record.update_id,
            record=record,
            message=f"{error}; {note}",
            recovery=error.recovery,
            notices=context.notices,
        )
    return _forward(context)


def _forward(context: _Context) -> Report:
    """Run the steps after the snapshot, skipping the ones the journal already records."""

    record = context.record
    try:
        if not record.reached("swapped"):
            _swap(context)
        if not record.reached("database"):
            _database(context)
        if not record.reached("core_started"):
            _start_core(context)
    except _Undo as error:
        return _undo(context, str(error))
    except _MigrationFailed as error:
        record.advance(record.phase, status=Status.MIGRATION_FAILED, error=str(error))
        return Report(
            "migration_failed",
            ExitCode.FAILED,
            update_id=record.update_id,
            record=record,
            message=f"db-migrate apply did not finish ({error}); nothing was restored and nothing was started",
            recovery=_migration_recovery(record),
            notices=context.notices,
        )
    except _StartFailed as error:
        record.advance(record.phase, status=Status.START_FAILED, error=str(error))
        return Report(
            "start_failed",
            ExitCode.FAILED,
            update_id=record.update_id,
            record=record,
            message=f"the database is migrated but Core {record.to_version} did not start ({error})",
            recovery=[
                "check `powercontext service status` and its logs, then `pc update --resume`",
                f"or go back to {record.from_version}: pc update --rollback {record.update_id}",
            ],
            notices=context.notices,
        )
    return _finish(context)


def _env_file_args(record: UpdateRecord) -> list[str]:
    """``--env-file`` for Core's commands; a Core registered without a settings file gets none."""

    return ["--env-file", record.core_env_file] if record.core_env_file else []


def _env_file_flag(record: UpdateRecord) -> str:
    """The same option as text for a command shown to the user."""

    return f" --env-file {shlex.quote(record.core_env_file)}" if record.core_env_file else ""


def _migrate_cwd(record: UpdateRecord) -> Path | None:
    """Without ``--env-file``, ``db-migrate`` reads ``./.env``; run it where no unrelated one can be."""

    return record.directory if record.core_env_file is None else None


def _migration_recovery(record: UpdateRecord) -> list[str]:
    return [
        "retry forward (db-migrate reuses its first recovery point): pc update --resume  "
        f"(it runs `powercontext server db-migrate plan{_env_file_flag(record)} --manage-service` and `apply` "
        "again)",
        f"or go back to {record.from_version} and the data before the update: pc update --rollback {record.update_id}",
    ]


def _stop_services(context: _Context) -> None:
    record = context.record
    if record.gateway.registered and context.manager is not None:
        try:
            with context.manager.locked():
                context.manager.stop()
        except (gateway_service.GatewayServiceError, profiles.ProfileError, OSError) as error:
            raise _Abort(f"the Gateway could not be stopped ({error})") from error
    if record.core_registered:
        result = context.tools.powercontext("service", "stop")
        if result.code != 0:
            raise _Abort(f"Core could not be stopped ({context.redact(result.reason())})")
    record.advance("stopped")


def _final_check(context: _Context) -> None:
    """Layer 3: the new release's read-only ``db-migrate plan`` against the stopped database."""

    record = context.record
    database = record.database
    if not record.core_registered or database.kind not in {"sqlite", "seekdb"}:
        database.migration = "not_required"
        record.advance("checked")
        return
    payload = context.tools.isolated(
        record.to_version, "server", "db-migrate", "plan", *_env_file_args(record), cwd=_migrate_cwd(record)
    ).payload()
    state = payload.get("state")
    if state in {"ready", "uninitialized"}:
        database.migration = "not_required"
    elif state == "migration_required":
        if not record.migration_consented:
            raise _Abort(
                f"powercontext {record.to_version} needs to migrate the database, which was not confirmed",
                recovery=[
                    "review the backup in `pc update --check`, then run "
                    "`pc update --yes --accept-db-migrate` (or confirm the migration in a terminal)"
                ],
            )
        database.migration = "required"
        database.backup = "auto" if database.kind == "sqlite" else "manual"
    else:
        raise _Abort(
            f"db-migrate plan reports {context.redact(_migration_text(payload))}; the update stopped before any change",
            recovery=[
                f"powercontext server db-migrate status{_env_file_flag(record)}",
                "see docs/operate/database-migrations",
            ],
        )
    record.advance("checked")


def _take_snapshot(context: _Context) -> None:
    record = context.record
    registration = context.registration
    definition = registration.definition if registration is not None else None
    database = _database_target(record)
    request = snapshots.SnapshotRequest(
        core_env=Path(record.core_env_file) if record.core_env_file else None,
        gateway_env=Path(definition.env_file.path) if definition is not None else None,
        core_service=context.core_definition,
        gateway_service=registration.content if registration is not None and definition is not None else None,
        gateway_binary=Path(record.gateway.old_binary) if record.gateway.old_binary else None,
        database=database,
        copy_database=record.database.migration == "required",
    )
    directory = Path(record.snapshot_dir)
    try:
        snapshots.take(directory, request)
    except snapshots.SnapshotError as error:
        raise _Abort(
            str(error), recovery=["free some space or choose another place with `pc update --snapshot-dir PATH`"]
        ) from error
    if record.database.migration == "required" and database.kind == "seekdb" and database.location is not None:
        record.database.backup_ref = str(directory / snapshots.DATABASE_DIR / database.location.name)
    record.advance("snapshot")


def _database_target(record: UpdateRecord) -> snapshots.DatabaseTarget:
    location = record.database.location
    return snapshots.DatabaseTarget(record.database.kind, Path(location) if location else None)


def _preload() -> None:
    for name in _PRELOAD:
        with suppress(ImportError):
            importlib.import_module(name)


def _swap(context: _Context) -> None:
    record = context.record
    _preload()
    if context.tools.installed_version() != record.to_version:
        result = context.tools.install(record.to_version)
        if result.code != 0:
            raise _Undo(f"`uv tool install` of {record.to_version} failed ({context.redact(result.reason())})")
        installed = context.tools.installed_version()
        if installed != record.to_version:
            raise _Undo(f"uv installed powercontext {installed or 'unknown'} instead of {record.to_version}")
    gateway = record.gateway
    if gateway.registered and gateway.new_binary and gateway.new_sha256 and gateway.new_version:
        _register_gateway(context, gateway.new_binary, gateway.new_sha256, gateway.new_version, error=_Undo)
    record.advance("swapped")


def _register_gateway(context: _Context, binary: str, digest: str, release: str, *, error: type[Exception]) -> None:
    """Point the (stopped) Gateway service at ``binary``; the settings file is the one it already uses."""

    manager = context.manager
    if manager is None:
        return
    try:
        with manager.locked():
            current = _gateway_base(context, manager)
            identity = read_protected_file(Path(current.env_file.path)).identity
            definition = dataclasses.replace(
                current, binary=binary, binary_sha256=digest, version=release, env_file=identity
            )
            manager.restore(manager.adapter.render(definition), start=False)
    except (gateway_service.GatewayServiceError, profiles.ProfileError, ProtectedEnvironmentFileError, OSError) as exc:
        raise error(f"the Gateway service could not be switched to pc-gateway {release} ({exc})") from exc


def _gateway_base(context: _Context, manager: gateway_service.GatewayService) -> gateway_service.GatewayDefinition:
    current = manager.inspect().definition or (
        context.registration.definition if context.registration is not None else None
    )
    if current is None:
        raise gateway_service.GatewayServiceError("the Gateway service registration is missing")
    return current


def _database(context: _Context) -> None:
    record = context.record
    if record.database.migration == "required":
        _migrate(context)
    else:
        problems = _register_core(context)
        if problems:
            raise _Undo(problems[0])
    record.advance("database")


def _migrate(context: _Context) -> None:
    record = context.record
    database = record.database
    backup = database.backup or ("auto" if database.kind == "sqlite" else "manual")
    common = [*_env_file_args(record), "--manage-service", "--backup", backup]
    cwd = _migrate_cwd(record)
    plan = context.tools.powercontext("server", "db-migrate", "plan", *common, cwd=cwd).payload()
    state, plan_id = plan.get("state"), plan.get("plan_id")
    if state == "ready" and not database.migration_started:
        return
    # After an interrupted apply, `apply --manage-service` also finishes Core's maintenance record when the database
    # is already ready, so the service registration is switched instead of staying blocked.
    retry = database.migration_started and state in {"recovery_required", "ready"}
    if not isinstance(plan_id, str) or not (state == "migration_required" or retry):
        failure = _Undo if not database.migration_started else _MigrationFailed
        raise failure(f"db-migrate plan reports {context.redact(_migration_text(plan))}")
    if database.kind == "sqlite" and database.location is not None and database.pre_migration_digest is None:
        # Lets a rollback tell an apply that stopped before changing the database from one that lost its backup.
        try:
            database.pre_migration_digest = snapshots.sqlite_digest(Path(database.location))
        except snapshots.SnapshotError as error:
            raise _Undo(str(error)) from error
    database.migration_started = True
    record.save()
    arguments = ["server", "db-migrate", "apply", *common, "--plan-id", plan_id, "--maintenance-confirmed", "--yes"]
    if backup == "manual":
        arguments += ["--backup-confirmed", "--backup-ref", database.backup_ref or record.snapshot_dir]
    result = context.tools.powercontext(*arguments, timeout=None, cwd=cwd).payload()
    _remember_recovery_point(record)
    reference = result.get("backup_ref")
    if isinstance(reference, str) and database.kind == "sqlite":
        database.recovery_point = reference
    migrated = result.get("state") == "ready" and result.get("server_ready") is True
    # The database migrated and only the service switch failed: starting Core is what is left.
    if not migrated and result.get("database_state") != "ready":
        raise _MigrationFailed(context.redact(_migration_text(result)))
    record.save()


def _remember_recovery_point(record: UpdateRecord) -> None:
    if record.database.kind != "sqlite" or record.database.recovery_point:
        return
    point = snapshots.find_recovery_point(_database_target(record), since_ns=_created_ns(record))
    if point is not None:
        record.database.recovery_point = str(point)


def _created_ns(record: UpdateRecord) -> int:
    try:
        return int(datetime.fromisoformat(record.created_at).timestamp() * 1_000_000_000)
    except ValueError:
        return 0


def _start_core(context: _Context) -> None:
    record = context.record
    if record.core_registered and record.core_was_running and not _start_core_service(context):
        message = f"Core {record.to_version} did not become ready at {record.core_endpoint}"
        if record.database.migration_started:
            raise _StartFailed(message)
        raise _Undo(message)
    record.advance("core_started")


def _start_core_service(context: _Context) -> bool:
    result = context.tools.powercontext("service", "start")
    endpoint = context.record.core_endpoint or endpoints.DEFAULT_CORE_ENDPOINT
    return result.code == 0 and gateway_service.wait_for(lambda: _core_ready(endpoint), timeout=CORE_READY_TIMEOUT)


def _start_gateway(context: _Context) -> bool:
    gateway = context.record.gateway
    if not (gateway.registered and gateway.was_running) or context.manager is None:
        return True
    url = gateway.url or endpoints.gateway_endpoint({}).url
    try:
        with context.manager.locked():
            context.manager.adapter.start()
    except (gateway_service.GatewayServiceError, profiles.ProfileError, OSError):
        return False
    return gateway_service.wait_for(
        lambda: status.probe_gateway(url)[0] is GatewayState.RUNNING, timeout=GATEWAY_HEALTH_TIMEOUT
    )


def _start_services(context: _Context) -> bool:
    """Start whatever was running before the update, with the programs that are installed now."""

    record = context.record
    core_ok = not (record.core_registered and record.core_was_running) or _start_core_service(context)
    return _start_gateway(context) and core_ok


def _finish(context: _Context) -> Report:
    record = context.record
    gateway_ok = _start_gateway(context)
    if record.gateway.new_binary and record.gateway.new_sha256:
        _record_gateway(record.gateway.new_binary, record.gateway.new_sha256, record.gateway.new_version)
    record.advance("completed", status=Status.COMPLETED)
    removed = journal.prune()
    notices = list(context.notices)
    if removed:
        notices.append(f"removed {len(removed)} older update snapshot(s)")
    code, message = ExitCode.OK, f"PowerContext is now {record.to_version}"
    if not gateway_ok:
        code = ExitCode.FAILED
        message += "; Core is ready but the Gateway did not start"
        notices.extend(_gateway_hints(context))
    return Report(
        "updated",
        code,
        update_id=record.update_id,
        record=record,
        message=message,
        recovery=[f"to go back: pc update --rollback {record.update_id}", "to remove the snapshot: pc update --prune"],
        notices=notices,
    )


def _gateway_hints(context: _Context) -> list[str]:
    manager = context.manager
    location = None
    if manager is not None:
        registration = manager.inspect()
        location = registration.log_location
    tail = gateway_service.log_tail(location)
    prev = Path(context.record.snapshot_dir) / snapshots.GATEWAY_PREVIOUS
    hints = [f"Gateway logs: {location or 'see `pc status`'}", "check its settings with `pc gateway`, then `pc up`"]
    hints.append(
        f"stopgap only: the previous binary is {prev}; it may refuse model routes when its capability version "
        "does not match the new Core"
    )
    return hints + [context.redact(line) for line in tail]


def _record_gateway(binary: str, digest: str, release: str | None) -> None:
    def change(state: dict[str, object]) -> None:
        up = paths.as_dict(state.get("up"))
        gateway = paths.as_dict(up.get("gateway"))
        gateway.update({"binary": binary, "sha256": digest, "version": release, "source": "download"})
        up["gateway"] = gateway
        state["up"] = up

    with suppress(profiles.ProfileError, OSError):
        profiles.update_state(change)


def _undo(context: _Context, reason: str) -> Report:
    """Put the previous release back (the database was not touched) and start what ran before."""

    record = context.record
    _preload()
    # Recorded before the old programs go back: an interruption from here on must lead to --rollback, not --resume.
    record.advance(record.phase, status=Status.ROLLING_BACK, error=reason)
    problems = _restore_programs(context)
    started = not problems and _start_services(context)
    status_value = Status.ROLLED_BACK if not problems else Status.ROLLBACK_FAILED
    record.advance(record.phase, status=status_value, error=reason)
    if problems:
        message = f"{reason}; putting {record.from_version} back failed too: {'; '.join(problems)}"
        recovery = [
            journal.uv_install_command(_installation_of(record), record.from_version),
            _register_core_text(record),
            "powercontext service start",
        ]
    else:
        message = f"{reason}; {record.from_version} was put back" + (
            " and runs again" if started else ", but not everything started; run `pc status`"
        )
        recovery = []
    return Report(
        "rolled_back",
        ExitCode.FAILED,
        update_id=record.update_id,
        record=record,
        message=message,
        recovery=recovery,
        notices=context.notices,
    )


def _restore_programs(context: _Context, *, register_core: bool = True) -> list[str]:
    # The package on disk is about to be replaced; nothing may be imported from it afterwards.
    _preload()
    record = context.record
    problems: list[str] = []
    if context.tools.installed_version() != record.from_version:
        problems.extend(_reinstall(context.tools, record.from_version, context.redact))
    gateway = record.gateway
    if gateway.registered and gateway.old_binary and gateway.old_sha256 and gateway.old_version:
        try:
            _put_back_gateway_binary(record)
            _register_gateway(context, gateway.old_binary, gateway.old_sha256, gateway.old_version, error=_Undo)
        except (_Undo, snapshots.SnapshotError, OSError) as error:
            problems.append(str(error))
    if not problems and register_core:
        problems.extend(_register_core(context))
    if not problems and gateway.old_binary and gateway.old_sha256:
        _record_gateway(gateway.old_binary, gateway.old_sha256, gateway.old_version)
    return problems


def _register_core(context: _Context) -> list[str]:
    """Register Core with the installed release again, keeping its settings file and observability profile."""

    record = context.record
    if not record.core_registered:
        return []
    arguments = ["service", "install", *_env_file_args(record)]
    extra_env = None
    if record.core_observability_home is not None:
        # `service install --observability` takes the profile's directory from this variable.
        arguments.append("--observability")
        extra_env = {OBSERVABILITY_HOME_ENV: record.core_observability_home}
    result = context.tools.powercontext(*arguments, extra_env=extra_env)
    if result.code != 0:
        return [f"Core's service could not be re-registered ({context.redact(result.reason())})"]
    return []


def _register_core_text(record: UpdateRecord) -> str:
    command = f"powercontext service install{_env_file_flag(record)}"
    if record.core_observability_home is None:
        return command
    return f"{OBSERVABILITY_HOME_ENV}={shlex.quote(record.core_observability_home)} {command} --observability"


def _reinstall(tools: Tools, release: str, redact: Redactor) -> list[str]:
    """Install ``release`` again, from uv's cache first; return what went wrong."""

    result = tools.install(release, offline=True)
    if result.code != 0 or tools.installed_version() != release:
        result = tools.install(release)
    if result.code != 0:
        return [f"`uv tool install` of {release} failed ({redact(result.reason())})"]
    if tools.installed_version() != release:
        return [f"powercontext {release} is not what uv installed"]
    return []


def _put_back_gateway_binary(record: UpdateRecord) -> None:
    """Make sure the old ``pc-gateway`` is where its registration expects it; copy ``pc-gateway.prev`` if not."""

    gateway = record.gateway
    if not gateway.old_binary or not gateway.old_sha256:
        return
    target = Path(gateway.old_binary)
    if target.is_file() and gateway_release.sha256_file(target) == gateway.old_sha256:
        return
    previous = Path(record.snapshot_dir) / snapshots.GATEWAY_PREVIOUS
    if not previous.is_file() or gateway_release.sha256_file(previous) != gateway.old_sha256:
        raise snapshots.SnapshotError(f"the previous pc-gateway is missing from {previous}")
    target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    snapshots.restore(previous, target, record.update_id)


def _installation_of(record: UpdateRecord, index_url: str | None = None) -> Installation:
    return Installation(
        method=InstallMethod.UV_TOOL,
        python=record.python,
        tool_bin=Path(record.tool_bin),
        extras=tuple(record.extras),
        index_url=index_url or (record.index_url if record.index_url and "***" not in record.index_url else None),
        source="journal",
        detail=f"recorded by update {record.update_id}",
    )


def _context_of(record: UpdateRecord, options: Options, redact: Redactor) -> _Context:
    tools = Tools(_installation_of(record, options.index_url))
    manager = up_module.gateway_service_manager() if record.gateway.registered else None
    registration = manager.inspect() if manager is not None else None
    redact.add_environment(_read_values(Path(record.core_env_file) if record.core_env_file else None))
    if registration is not None and registration.definition is not None:
        redact.add_environment(_read_values(Path(registration.definition.env_file.path)))
    redact.add_url(tools.index_url)
    return _Context(record, tools, manager, registration, redact, [])


# --resume


def run_resume(options: Options, redact: Redactor) -> Report:
    with journal.update_lock():
        unfinished = journal.unfinished_records()
        if not unfinished:
            return Report("nothing_to_resume", message="no update is waiting to be finished")
        record = unfinished[-1]
        context = _context_of(record, options, redact)
        refusal = _going_back_refusal(record)
        if refusal is not None:
            raise refusal
        _confirm_resume(record, options)
        record.status = Status.IN_PROGRESS.value
        if not record.reached("snapshot"):
            return _resume_before_snapshot(context)
        return _forward(context)


def _confirm_resume(record: UpdateRecord, options: Options) -> None:
    migrating = record.database.migration == "required" and not record.reached("database")
    if migrating and not (record.migration_consented or options.accept_db_migrate):
        raise UpdateError("continuing this update migrates the database; pass --accept-db-migrate")
    if options.interactive:
        typer.echo(
            f"update {record.update_id}: {record.from_version} -> {record.to_version}, stopped after "
            f"{record.phase} ({record.status})"
        )
        if not typer.confirm("Continue it?", default=False):
            raise UpdateError("cancelled; nothing was changed", action="cancelled")
    elif not options.yes:
        raise UpdateError("pass --yes to continue the update without a terminal")
    record.migration_consented = record.migration_consented or options.accept_db_migrate


def _resume_before_snapshot(context: _Context) -> Report:
    """Nothing was replaced yet: start the old services again and close the update."""

    record = context.record
    started = _start_services(context)
    record.advance(record.phase, status=Status.ABORTED, error="interrupted before the snapshot")
    return Report(
        "aborted",
        ExitCode.OK if started else ExitCode.FAILED,
        update_id=record.update_id,
        record=record,
        message="the update was interrupted before anything was replaced; the old services were started again. "
        "Run `pc update` to try again",
    )


# --rollback


def run_rollback(options: Options, redact: Redactor) -> Report:
    with journal.update_lock():
        record = journal.load_record(options.rollback or "")
        if record.status in {Status.ROLLED_BACK.value, Status.ABORTED.value}:
            raise UpdateError(f"update {record.update_id} was already undone ({record.status})")
        if not record.reached("snapshot"):
            raise UpdateError(f"update {record.update_id} has no snapshot; use `pc update --resume`")
        newer = [
            later.update_id
            for later in journal.list_records()
            if later.created_at > record.created_at
            and later.status not in {Status.ABORTED.value, Status.ROLLED_BACK.value}
        ]
        if newer:
            raise UpdateError(f"update {newer[-1]} came after {record.update_id}; roll that one back first")
        context = _context_of(record, options, redact)
        plan = _rollback_plan(record)
        _confirm_rollback(record, plan, options)
        try:
            _roll_back(context, plan)
        except snapshots.SnapshotError as error:
            record.advance(record.phase, status=Status.ROLLBACK_FAILED, error=redact(str(error)))
            return Report(
                "rollback_failed",
                ExitCode.FAILED,
                update_id=record.update_id,
                record=record,
                message=f"going back failed: {redact(str(error))}; nothing was started",
                recovery=[f"fix the cause and run `pc update --rollback {record.update_id}` again"],
            )
        started = _start_services(context)
        record.advance(record.phase, status=Status.ROLLED_BACK)
        return Report(
            "rolled_back",
            ExitCode.OK if started else ExitCode.FAILED,
            update_id=record.update_id,
            record=record,
            message=f"PowerContext is back on {record.from_version}"
            + ("" if started else "; not everything started, run `pc status`"),
            notices=["data written after the update was not kept; the replaced files were kept beside the originals"]
            if plan.restore_database and not plan.database_untouched
            else [],
        )


def _roll_back(context: _Context, plan: _RollbackPlan) -> None:
    """Stop, restore the database, put the old programs back, check the old release accepts the data, re-register."""

    _preload()
    _stop_for_rollback(context)
    record = context.record
    if not record.database.restored:
        _restore_database(record, plan)
        if plan.restore_database:
            record.database.restored = True
            record.advance("database_restored")
    problems = _restore_programs(context, register_core=False)
    if not problems:
        _verify_old(context)
        problems = _reregister_old_core(context) if plan.restore_database else _register_core(context)
    if problems:
        raise snapshots.SnapshotError("; ".join(problems))


def _reregister_old_core(context: _Context) -> list[str]:
    """Switch Core's registration back through the old release's ``db-migrate --manage-service``.

    A migrated update leaves Core's maintenance record behind (``stopped`` after a failed apply, ``database_ready``
    after a successful one), and ``service install`` refuses while it exists. ``apply --manage-service`` on the
    restored, already ready database runs no migration but completes that maintenance and points the registration at
    the old executable; ``service start`` then accepts it.
    """

    record = context.record
    if not record.core_registered:
        return []
    database = record.database
    backup = "auto" if database.kind == "sqlite" else "manual"
    common = [*_env_file_args(record), "--manage-service", "--backup", backup]
    cwd = _migrate_cwd(record)
    plan = context.tools.powercontext("server", "db-migrate", "plan", *common, cwd=cwd).payload()
    plan_id = plan.get("plan_id")
    if plan.get("state") != "ready" or not isinstance(plan_id, str):
        return [f"db-migrate plan of {record.from_version} reports {context.redact(_migration_text(plan))}"]
    arguments = ["server", "db-migrate", "apply", *common, "--plan-id", plan_id, "--maintenance-confirmed", "--yes"]
    if backup == "manual":
        reference = database.backup_ref or str(Path(record.snapshot_dir) / snapshots.DATABASE_DIR)
        arguments += ["--backup-confirmed", "--backup-ref", reference]
    result = context.tools.powercontext(*arguments, cwd=cwd).payload()
    if result.get("state") != "ready" or result.get("server_ready") is not True:
        return [
            f"Core's service could not be switched back to {record.from_version} "
            f"({context.redact(_migration_text(result))})"
        ]
    return []


@dataclass(frozen=True)
class _RollbackPlan:
    restore_database: bool
    database: snapshots.DatabaseTarget
    saved_database: Path | None
    saved_state: Path | None
    recovery_point: Path | None
    # ``db-migrate apply`` stopped before it changed the SQLite database: only its migration records go back.
    database_untouched: bool = False


def _rollback_plan(record: UpdateRecord) -> _RollbackPlan:
    """Check the snapshot is complete and readable before anything is stopped or moved."""

    directory = Path(record.snapshot_dir)
    try:
        items = snapshots.verify(directory)
    except snapshots.SnapshotError as error:
        raise UpdateError(f"{error}; nothing was changed") from error
    _check_core_env_file(record)
    database = _database_target(record)
    restore = record.database.migration_started and database.local and database.location is not None
    saved_database = saved_state = recovery = None
    untouched = False
    if restore and database.location is not None and database.state_dir is not None:
        name = f"{snapshots.DATABASE_DIR}/{database.location.name}"
        state_name = f"{snapshots.DATABASE_DIR}/{database.state_dir.name}"
        saved_state = directory / state_name if state_name in items else None
        if database.kind == "seekdb":
            if name not in items:
                raise UpdateError(f"the snapshot of update {record.update_id} has no copy of {database.location}")
            saved_database = directory / name
        else:
            point = record.database.recovery_point
            recovery = Path(point) if point else snapshots.find_recovery_point(database, since_ns=_created_ns(record))
            untouched = recovery is None and _sqlite_untouched(record, database)
            if not untouched and (recovery is None or not snapshots.recovery_point_intact(recovery)):
                raise UpdateError(
                    f"the SQLite recovery point of update {record.update_id} is missing or no longer matches its "
                    "recorded checksum; nothing was changed"
                )
    return _RollbackPlan(restore, database, saved_database, saved_state, recovery, untouched)


def _sqlite_untouched(record: UpdateRecord, database: snapshots.DatabaseTarget) -> bool:
    """Whether ``db-migrate apply`` failed before it backed up, and so before it changed, the SQLite database.

    All three must hold: no recovery point was ever recorded, the migration records show at most a backup that never
    started, and the database files are byte for byte what they were just before ``apply`` ran.
    """

    expected = record.database.pre_migration_digest
    if expected is None or record.database.recovery_point is not None or database.location is None:
        return False
    if database.state_dir is not None:
        evidence = database.state_dir / "maintenance.json"
        if evidence.exists() or evidence.is_symlink():
            try:
                maintenance = json.loads(evidence.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError):
                return False
            if not (
                isinstance(maintenance, dict)
                and maintenance.get("state") == "preparing"
                and maintenance.get("backup_state") == "pending"
                and maintenance.get("backup") is None
            ):
                return False
    try:
        return snapshots.sqlite_digest(database.location) == expected
    except snapshots.SnapshotError:
        return False


def _check_core_env_file(record: UpdateRecord) -> None:
    """Refuse a rollback whose Core settings file cannot be used again, before anything is stopped.

    Without a migration, ``service install --env-file`` registers Core afresh, so the file only has to be readable.
    After one, ``db-migrate --manage-service`` requires the very file Core is registered with (path, inode, mtime):
    a copy put back in its place is refused as well.
    """

    if not record.core_registered or not record.core_env_file:
        return
    path = Path(record.core_env_file)
    try:
        identity = read_protected_file(path).identity
        if record.database.migration_started:
            core = up_module.core_control().inspect()
            usable = core.definition is not None and core.definition.env_file == identity
        else:
            usable = True
    except (OSError, ProtectedEnvironmentFileError, up_module.UpError):
        usable = False
    if not usable:
        raise UpdateError(
            f"Core's settings file {path} is missing or is not the file Core is registered with; "
            "move the original file back and run this again; nothing was changed"
        )


def _confirm_rollback(record: UpdateRecord, plan: _RollbackPlan, options: Options) -> None:
    if options.interactive:
        typer.echo(
            f"Go back from update {record.update_id}: PowerContext {record.to_version} -> {record.from_version}\n"
            + (
                f"database   {plan.database.kind} {plan.database.location} is restored from the snapshot; "
                "data written after the update is not kept (the current files are renamed, not deleted)\n"
                if plan.restore_database and not plan.database_untouched
                else "database   not touched (it was not migrated)\n"
            )
            + f"snapshot   {record.snapshot_dir}"
        )
        if not typer.confirm("Continue?", default=False):
            raise UpdateError("cancelled; nothing was changed", action="cancelled")
    elif not options.yes:
        raise UpdateError("pass --yes to roll back without a terminal")


def _stop_for_rollback(context: _Context) -> None:
    manager = context.manager
    if manager is not None:
        try:
            with manager.locked():
                manager.stop()
        except (gateway_service.GatewayServiceError, profiles.ProfileError, OSError) as error:
            raise snapshots.SnapshotError(f"the Gateway could not be stopped ({error})") from error
    if context.record.core_registered:
        result = context.tools.powercontext("service", "stop")
        if result.code != 0:
            raise snapshots.SnapshotError(f"Core could not be stopped ({context.redact(result.reason())})")


def _restore_database(record: UpdateRecord, plan: _RollbackPlan) -> None:
    database = plan.database
    if not plan.restore_database or database.location is None or database.state_dir is None:
        return
    try:
        if plan.saved_database is not None:
            snapshots.restore(plan.saved_database, database.location, record.update_id)
        elif plan.recovery_point is not None:
            snapshots.restore_sqlite(plan.recovery_point, database.location, record.update_id)
        if plan.saved_state is not None:
            snapshots.restore(plan.saved_state, database.state_dir, record.update_id)
        else:
            snapshots.set_aside(database.state_dir, record.update_id)
    except (OSError, shutil.Error) as error:
        raise snapshots.SnapshotError(f"restoring {database.location} failed ({type(error).__name__})") from error


def _verify_old(context: _Context) -> None:
    record = context.record
    if not record.core_registered or record.database.kind not in {"sqlite", "seekdb"}:
        return
    payload = context.tools.powercontext(
        "server", "db-migrate", "verify", *_env_file_args(record), cwd=_migrate_cwd(record)
    ).payload()
    if payload.get("server_ready") is not True:
        raise snapshots.SnapshotError(
            f"powercontext {record.from_version} does not accept the restored database "
            f"({context.redact(_migration_text(payload))})"
        )


# --prune


def run_prune() -> Report:
    with journal.update_lock():
        removed = journal.prune()
    return Report("pruned", message=f"removed {len(removed)} update snapshot(s)", extra={"removed": removed})


# Output


def render_text(report: Report) -> str:
    lines: list[str] = []
    survey = report.survey
    if survey is not None and report.action in {"update_available", "up_to_date", "blocked"}:
        if survey.installation.method is not InstallMethod.UV_TOOL:
            # Said first: nothing below is something pc update will do for this install.
            lines.append(f"{'manual':<10} {_unmanaged_notice(survey.installation, survey.target)}")
        lines += _check_lines(survey)
        notices = [notice for notice in report.notices if notice not in survey.notices]
        notices = [notice for notice in notices if notice != _unmanaged_notice(survey.installation, survey.target)]
    else:
        notices = report.notices
    if report.message:
        lines.append(f"{'result' if report.code is ExitCode.OK else 'error':<10} {report.message}")
    if report.update_id:
        lines.append(f"update     {report.update_id}")
    if report.record is not None:
        lines.append(f"snapshot   {report.record.snapshot_dir}")
    lines.extend(f"note       {notice}" for notice in notices)
    lines.extend(f"next       {step}" for step in report.recovery)
    return "\n".join(lines)


def _check_lines(survey: Survey) -> list[str]:
    gateway = survey.gateway_version or "not managed by pc"
    lines = [
        f"install    {survey.installation.method.value} ({survey.installation.detail})",
        f"core       {survey.core_version}",
        f"gateway    {gateway}" + ("  (needs repair: not the Core release)" if survey.gateway_needs_repair else ""),
        f"target     {survey.target or 'unknown'}"
        + ("  (latest)" if survey.target and survey.target == survey.latest else ""),
        f"database   {survey.database.kind}",
        f"db-migrate {survey.migration.replace('_', ' ')}",
        f"manifest   {survey.manifest_note}",
        f"status     {_status_text(survey)}",
    ]
    lines.extend(f"blocked    {blocker}" for blocker in survey.blockers)
    lines.extend(f"note       {notice}" for notice in survey.notices)
    return lines


def _status_text(survey: Survey) -> str:
    if survey.blockers:
        return "blocked"
    if survey.update_needed:
        return "update available"
    if survey.ahead_of_target and not survey.explicit:
        return "up to date (newer than latest release)"
    return "up to date"


def _emit(report: Report, *, json_output: bool, redact: Redactor) -> NoReturn:
    if json_output:
        # Redact the values, not the serialized text: escaping would hide a key, and a key such as `true` would break it.
        typer.echo(json.dumps(redact_values(report.as_json(), redact), indent=2))
    else:
        typer.echo(redact(render_text(report)), err=report.code is not ExitCode.OK and report.survey is None)
    raise typer.Exit(int(report.code))


def _modes(options: Options) -> str:
    chosen = [
        name
        for name, on in (
            ("--check", options.check),
            ("--rollback", options.rollback is not None),
            ("--resume", options.resume),
            ("--prune", options.prune),
        )
        if on
    ]
    if len(chosen) > 1:
        raise UpdateError(f"{' and '.join(chosen)} cannot be combined")
    return chosen[0] if chosen else "update"


def run(options: Options, redact: Redactor) -> Report:
    mode = _modes(options)
    if mode == "--check":
        return run_check(options, redact)
    if mode == "--rollback":
        return run_rollback(options, redact)
    if mode == "--resume":
        return run_resume(options, redact)
    if mode == "--prune":
        return run_prune()
    return run_update(options, redact)


def update(
    check: Annotated[bool, typer.Option("--check", help="Only report installed and available versions.")] = False,
    release: Annotated[
        str | None, typer.Option("--version", metavar="X", help="Update to this release (default: newest stable).")
    ] = None,
    pre: Annotated[bool, typer.Option("--pre", help="Allow pre-releases when picking the newest release.")] = False,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Confirm without asking (needed without a terminal).")
    ] = False,
    accept_db_migrate: Annotated[
        bool, typer.Option("--accept-db-migrate", help="Allow the database migration this update needs.")
    ] = False,
    rollback: Annotated[
        str | None, typer.Option("--rollback", metavar="ID", help="Go back to the state before update ID.")
    ] = None,
    resume: Annotated[bool, typer.Option("--resume", help="Continue an interrupted or failed update.")] = False,
    prune: Annotated[bool, typer.Option("--prune", help="Remove snapshots of finished updates.")] = False,
    index_url: Annotated[
        str | None, typer.Option("--index-url", metavar="URL", help="Python package index to install from.")
    ] = None,
    snapshot_dir: Annotated[
        Path | None, typer.Option("--snapshot-dir", metavar="PATH", help="Where to keep the update snapshot.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print a stable JSON result.")] = False,
) -> None:
    """Update Core and the Gateway together to one PowerContext release.

    Exit codes: 0=done or nothing to do, 1=something failed (see the message), 2=nothing was changed.
    """

    redact = Redactor()
    redact.add_url(index_url)
    options = Options(
        check=check,
        version=release,
        pre=pre,
        yes=yes,
        accept_db_migrate=accept_db_migrate,
        rollback=rollback,
        resume=resume,
        prune=prune,
        index_url=index_url,
        snapshot_dir=snapshot_dir,
        json_output=json_output,
        interactive=_interactive() and not json_output and not yes,
    )
    try:
        report = run(options, redact)
    except UpdateError as error:
        report = Report(
            error.action, error.code, update_id=error.update_id, message=str(error), recovery=error.recovery
        )
    except (profiles.LockBusyError, journal.JournalError) as error:
        report = Report("refused", ExitCode.USAGE, message=str(error))
    except (typer.Exit, click.exceptions.Exit, click.ClickException, click.exceptions.Abort):
        raise
    except Exception as error:  # Never let a traceback (and its local variables) show a key.
        report = Report("failed", ExitCode.FAILED, message=f"pc update failed: {type(error).__name__}")
    _emit(report, json_output=json_output, redact=redact)


def register(app: typer.Typer) -> None:
    app.command("update")(update)


__all__ = [
    "GITHUB_RELEASE_URL",
    "MANIFEST_NAME",
    "RELEASE_DOWNLOAD_URL_ENV",
    "SCHEMA_VERSION",
    "ExitCode",
    "Manifest",
    "Options",
    "Redactor",
    "Report",
    "Survey",
    "Tools",
    "UpdateError",
    "confirmation_text",
    "fetch_manifest",
    "register",
    "render_text",
    "run",
    "update",
]
