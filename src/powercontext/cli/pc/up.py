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

"""``pc up``: run Core and the Gateway on this machine, and keep them running.

Order: check the platform, take ``pc-up.lock``, decide everything (Core owner, database, components, Gateway binary
and port) without changing anything, prepare files, then Core (install, switch configuration with automatic
rollback, or start; always up to ``/health/ready``), the default Scope, and finally the Gateway (up to ``/healthz``,
then up to 30 seconds for ``model_ready``).

* Core registered by PowerContext Desktop is only read: its endpoint feeds the Gateway; its settings, database and
  Python packages are never touched.
* A Gateway that fails to start never takes Core down: a new Gateway is stopped and kept from starting at login, an
  updated one gets its previous service file, binary and settings back.
* Running ``pc up`` again with nothing to change starts, stops and restarts nothing.

Exit codes: ``0`` when everything runs, ``1`` when something could not be started (what did start keeps running),
``2`` when nothing was changed because the request cannot be carried out as given.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NoReturn, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import click
import typer

from powercontext.cli.pc import components, endpoints, gateway_release, gateway_service, paths, profiles, status
from powercontext.cli.pc.components import Database
from powercontext.cli.pc.redaction import redact_values
from powercontext.cli.pc.status import CoreOwner, GatewayState
from powercontext.env_file import parse_environment
from powercontext.paths import POWERCONTEXT_HOME_ENV
from powercontext.service.environment import read_protected_file
from powercontext.transport import is_loopback_host

if TYPE_CHECKING:
    from powercontext.service.model import ServiceDefinition

SCHEMA_VERSION = 1
ACCESS_KEY_ENV = "PC_GATEWAY_API_KEY"
CORE_TOKEN_ENV = "PC_GATEWAY_CORE_TOKEN"  # noqa: S105 - a variable name, not a value.
DEFAULT_SCOPE_ENV = "PC_GATEWAY_DEFAULT_SCOPE"
INJECTION_ENV = "PC_GATEWAY_INJECTION"
# Inject memory per conversation; needs a Gateway that accepts this value (module:gateway PR "conversations").
INJECTION_VALUE = "conversations"
UPSTREAM_ENVS = ("PC_GATEWAY_UPSTREAM_URL_CHAT", "PC_GATEWAY_UPSTREAM_URL_RESPONSES")
CORE_AUTH_TOKEN_ENV = "POWERCONTEXT_SERVER_AUTH_TOKEN"  # noqa: S105 - a variable name, not a value.
DASHBOARD_ENV = "POWERCONTEXT_SERVER_DASHBOARD_ENABLED"
OPENAI_BASE_URL_ENV = "OPENAI_BASE_URL"
# Core's own model endpoints; pointing them at the Gateway would loop back into Core.
CORE_MODEL_URL_ENVS = (
    "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL",
    "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BASE_URL",
)
# Gateway settings whose values are secrets, kept out of every message (including Gateway log lines).
_SECRET_NAME = re.compile(r"(API_KEY|TOKEN|HEADERS)")
HEALTH_TIMEOUT = 15.0
MODEL_READY_TIMEOUT = 30.0
CORE_READY_TIMEOUT = 30.0
SCOPE_TIMEOUT = 5.0
_DEFAULT_SCOPE_KEY = "pc-up-default-scope"
_WINDOWS = (
    "the Gateway runs on Linux and macOS only, so `pc up` cannot run Core and the Gateway on native Windows; "
    "run it inside WSL2 with systemd enabled, or manage Core alone with `pc up --without gateway` "
    "(or `powercontext service install`)"
)


class ExitCode(IntEnum):
    OK = 0
    FAILED = 1
    USAGE = 2


class Switch(StrEnum):
    ON = "on"
    OFF = "off"


class UpError(Exception):
    """``pc up`` stops here; ``code`` says whether anything had been changed (1) or not (2)."""

    def __init__(self, message: str, code: ExitCode = ExitCode.USAGE) -> None:
        super().__init__(message)
        self.code = code


class CoreActionError(Exception):
    """Core could not be installed, switched or started; ``restored`` tells whether the old settings run again."""

    def __init__(self, message: str, *, restored: bool | None = None) -> None:
        super().__init__(message)
        self.restored = restored


class Action(StrEnum):
    INSTALLED = "installed"
    CONFIGURED = "configured"
    STARTED = "started"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    NOT_RUNNING = "not_running"
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"
    SKIPPED = "skipped"


# Core


@dataclass(frozen=True)
class CoreSnapshot:
    owner: CoreOwner
    running: bool
    ready: bool
    endpoint: str
    definition: ServiceDefinition | None = None
    recovery: str | None = None
    detail: str | None = None


class CoreControl(Protocol):
    """What ``pc`` needs from Core's service; the real one is :class:`ServiceCore`, tests use a fake."""

    def inspect(self) -> CoreSnapshot: ...

    def mutation(self) -> AbstractContextManager[None]: ...

    def install(self, env_file: Path) -> None: ...

    def configure(self, env_file: Path, *, start_on_login: bool, running: bool) -> None: ...

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def ready(self, endpoint: str) -> bool: ...


class ServiceCore:
    """Core through the unchanged ``powercontext.service`` controller, the same one Desktop uses."""

    def __init__(self) -> None:
        from powercontext.service.controller import ServiceController

        self._controller = ServiceController()

    def inspect(self) -> CoreSnapshot:
        report, _available, definition = status.inspect_core()
        return CoreSnapshot(
            owner=report.managed_by,
            running=report.state is status.CoreState.RUNNING,
            ready=report.readiness in {status.Readiness.READY, status.Readiness.DEGRADED},
            endpoint=report.endpoint.url,
            definition=definition,
            recovery=report.recovery_action,
            detail=report.detail,
        )

    @contextmanager
    def mutation(self) -> Iterator[None]:
        # Desktop or `powercontext service` may hold Core's lock; that surfaces as a CoreActionError.
        with self._errors(), self._controller.mutation():
            yield

    def install(self, env_file: Path) -> None:
        with self._errors():
            self._controller.install(env_file=env_file, require_ready=True)

    def configure(self, env_file: Path, *, start_on_login: bool, running: bool) -> None:
        with self._errors():
            self._controller.configure(
                env_file=env_file, start_on_login=start_on_login, restart=running, rollback_on_start_failure=True
            )

    def start(self) -> None:
        with self._errors():
            self._controller.start()

    def stop(self) -> None:
        with self._errors():
            self._controller.stop()

    def ready(self, endpoint: str) -> bool:
        from powercontext.service.model import ProbeState
        from powercontext.service.probe import probe_readiness

        return probe_readiness(endpoint).state is ProbeState.LIVE

    @staticmethod
    @contextmanager
    def _errors() -> Iterator[None]:
        from powercontext.service.controller import ServiceRollbackError
        from powercontext.service.model import ServiceError

        try:
            yield
        except ServiceRollbackError as error:
            raise CoreActionError(str(error), restored=error.restored) from error
        except ServiceError as error:
            raise CoreActionError(str(error)) from error


def core_control() -> CoreControl:
    """Return the Core service handle; a client-only install cannot manage Core."""

    try:
        return ServiceCore()
    except ImportError as error:
        raise UpError(
            "this install has no Core service support; install `powercontext[cli,server]` to run Core here"
        ) from error


def gateway_service_manager() -> gateway_service.GatewayService:
    return gateway_service.GatewayService()


def _platform() -> str:
    return sys.platform


def _interactive() -> bool:
    return sys.stdin.isatty()


# Options and results


@dataclass
class Options:
    add: frozenset[str]
    without: frozenset[str]
    gateway_binary: Path | None
    gateway_port: int | None
    plugin_source: Path | None
    switch_database: Database | None
    dashboard: bool | None
    yes: bool
    json_output: bool
    interactive: bool

    @property
    def gateway(self) -> bool:
        return "gateway" not in self.without


@dataclass
class CoreOutcome:
    owner: CoreOwner
    action: Action
    endpoint: str
    env_file: Path | None = None
    database: str | None = None
    detail: str | None = None

    def as_json(self) -> dict[str, object]:
        return {
            "managed_by": self.owner.value,
            "action": self.action.value,
            "endpoint": self.endpoint,
            "mcp_url": endpoints.mcp_url(self.endpoint),
            "env_file": str(self.env_file) if self.env_file is not None else None,
            "database": self.database,
            "detail": self.detail,
        }


@dataclass
class GatewayOutcome:
    action: Action
    endpoint: str | None = None
    model_ready: bool | None = None
    version: str | None = None
    binary: Path | None = None
    env_file: Path | None = None
    log_location: str | None = None
    detail: str | None = None

    def as_json(self) -> dict[str, object]:
        return {
            "action": self.action.value,
            "endpoint": self.endpoint,
            "model_url": endpoints.gateway_model_url(self.endpoint) if self.endpoint else None,
            "model_ready": self.model_ready,
            "version": self.version,
            "binary": str(self.binary) if self.binary is not None else None,
            "env_file": str(self.env_file) if self.env_file is not None else None,
            "log_location": self.log_location,
            "detail": self.detail,
        }


_FAILED_ACTIONS = frozenset({Action.FAILED, Action.ROLLED_BACK, Action.NOT_RUNNING})


@dataclass
class UpResult:
    core: CoreOutcome
    gateway: GatewayOutcome
    components: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> ExitCode:
        failed = self.core.action in _FAILED_ACTIONS or self.gateway.action in _FAILED_ACTIONS
        return ExitCode.FAILED if failed else ExitCode.OK

    @property
    def changed(self) -> bool:
        return self.core.action is not Action.UNCHANGED or self.gateway.action not in {Action.UNCHANGED, Action.SKIPPED}

    def as_json(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": self.exit_code is ExitCode.OK,
            "changed": self.changed,
            "core": self.core.as_json(),
            "gateway": self.gateway.as_json(),
            "components": list(self.components),
            "notices": list(self.notices),
        }


class _Redactor:
    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def add(self, value: str | None) -> None:
        if value:
            self._secrets.add(value)

    def __call__(self, text: str) -> str:
        for value in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(value, "***")
        return text


# Planning: decide everything before changing anything.


@dataclass
class CorePlan:
    content: str | None = None
    publish: bool = False
    registered: Path | None = None
    database: components.DatabasePlan = field(default_factory=lambda: components.DatabasePlan(None))
    database_state: components.DatabaseState | None = None
    extras: list[tuple[str, ...]] = field(default_factory=list)
    plugin: components.PluginPlan | None = None
    token: str | None = None
    # The active Core profile this plan was based on; committing fails when another `pc` changed it since.
    version: str | None = None
    # Settings of the current database that a confirmed switch removes, because the new one does not accept them.
    removed: list[str] = field(default_factory=list)


@dataclass
class GatewayPlan:
    target: str
    url: str
    registration: gateway_service.Registration
    listen: str | None


def _reject_self_loop(value: str | None, gateway_url: str, where: str, *, name: str = OPENAI_BASE_URL_ENV) -> None:
    if value and endpoints.same_origin(value, gateway_url):
        raise UpError(
            f"{name} in {where} points at the local Gateway ({gateway_url}). Core's own model calls "
            "would go through the Gateway, which calls Core again, in a loop. Remove it from your shell profile "
            "(or the Core settings) and set it only in the agent's own configuration; `pc link` prints it."
        )


def _plan_gateway(options: Options, manager: gateway_service.GatewayService, notices: list[str]) -> GatewayPlan:
    try:
        target = gateway_release.platform_target()
    except gateway_release.GatewayPlatformError as error:
        raise UpError(str(error)) from error
    supported, detail = manager.adapter.support()
    if not supported:
        raise UpError(f"the Gateway service cannot be registered: {detail}; or run `pc up --without gateway`")
    registration = manager.inspect()
    if registration.state is gateway_service.RegistrationState.FOREIGN:
        raise UpError(
            f"{manager.adapter.artifact_path} exists but pc did not write it ({registration.detail}); "
            "move it away and run `pc up` again"
        )
    try:
        gateway_values = profiles.load_profile("gateway").values
    except profiles.ProfileError as error:
        raise UpError(str(error)) from error
    listen = gateway_values.get(endpoints.GATEWAY_LISTEN_ENV)
    if options.gateway_port is not None:
        listen = _gateway_port_listen(listen, options.gateway_port, notices)
    url = endpoints.gateway_endpoint({endpoints.GATEWAY_LISTEN_ENV: listen} if listen else {}).url
    _reject_self_loop(os.environ.get(OPENAI_BASE_URL_ENV), url, "your environment")
    # Only the registered service already listening on ``url`` may be answering there; anything else holds the port.
    ours = (
        registration.state is gateway_service.RegistrationState.INSTALLED
        and registration.manager is gateway_service.ManagerState.ACTIVE
        and registration.definition is not None
        and endpoints.same_origin(_registered_gateway_url(registration.definition), url)
    )
    state, _ready, detail = status.probe_gateway(url)
    if state is not GatewayState.NOT_RUNNING and not ours:
        raise UpError(
            f"{url} is already in use ({detail or 'by a pc-gateway that pc does not manage'}); stop that program "
            "or choose another port with `--gateway-port PORT`"
        )
    return GatewayPlan(target=target, url=url, registration=registration, listen=listen)


def _registered_gateway_url(definition: gateway_service.GatewayDefinition) -> str:
    """The address the registered service listens on, from the settings file it starts with, not the active one."""

    try:
        values = endpoints.read_gateway_env(Path(definition.env_file.path))
    except (OSError, ValueError):  # EnvironmentFileError is a ValueError.
        values = {}
    return endpoints.gateway_endpoint(values).url


def _gateway_port_listen(saved: str | None, port: int, notices: list[str]) -> str:
    """Turn ``--gateway-port`` into a loopback listen address without silently replacing a deliberate one."""

    listen = f"127.0.0.1:{port}"
    host = urlsplit(f"//{saved.strip()}").hostname if saved else None
    if saved and endpoints.listen_url(saved) is not None and not is_loopback_host(host or ""):
        raise UpError(
            f"the Gateway is set to listen on {saved}, beyond this machine; --gateway-port only sets a port on "
            "127.0.0.1, so change the address with `pc gateway --listen ADDR` instead"
        )
    if saved and saved.strip() != listen:
        notices.append(f"the Gateway moves from {saved.strip()} to {listen}")
    return listen


@contextmanager
def _refusals() -> Iterator[None]:
    """Turn a refused component or profile into a usage error: nothing was changed yet."""

    try:
        yield
    except (components.ComponentError, profiles.ProfileError) as error:
        raise UpError(str(error)) from error


def _plan_core(snapshot: CoreSnapshot, options: Options, gateway_url: str | None) -> CorePlan:
    owner = snapshot.owner
    if owner in {CoreOwner.DESKTOP, CoreOwner.EXTERNAL}:
        if options.switch_database is not None or "knowledge-base" in options.add or options.dashboard is not None:
            raise UpError(
                "PowerContext Desktop manages this Core; change its database, plugins and Dashboard in Desktop"
                if owner is CoreOwner.DESKTOP
                else "Core is running outside pc (for example `powercontext server run`); pc cannot change it"
            )
        return CorePlan()

    registered = None
    if snapshot.definition is not None and snapshot.definition.env_file is not None:
        registered = Path(snapshot.definition.env_file.path)
    # Read before the profile, so a change made by another pc in between is refused at commit.
    version = profiles.current_version("core")
    # The active revision wins: `pc gateway` may have published one that Core has not switched to yet.
    source = paths.active_revision("core") or registered
    with _refusals():
        base = profiles.load_profile("core", source)
        if gateway_url is not None:
            for name in (OPENAI_BASE_URL_ENV, *CORE_MODEL_URL_ENVS):
                _reject_self_loop(base.values.get(name), gateway_url, "the Core settings", name=name)
        data_dir = _core_data_dir(snapshot, base)
        state = components.database_state(
            # A first install is judged by Core's registration, not by whether `pc gateway` already wrote settings.
            base.values,
            profile_exists=owner is CoreOwner.CLI,
            data_dir=data_dir,
        )
        database = components.plan_database(
            state, without_seekdb="seekdb" in options.without, switch_to=options.switch_database
        )
        plan = CorePlan(registered=registered, database=database, database_state=state, version=version)
        updates = _core_updates(base, plan, options, fresh=owner is CoreOwner.NOT_INSTALLED)
        content = base.content
        if updates:
            metadata = {**profiles.managed_metadata(base.content), "pc-config-version": profiles.CONFIG_VERSION}
            content = profiles.update_document(base.content, updates, metadata)
        plan.publish = (
            bool(updates) or (source is not None and source != registered) or owner is CoreOwner.NOT_INSTALLED
        )
        if plan.publish:
            _check_core_settings(content, data_dir)
    plan.content = content if plan.publish else None
    plan.token = base.values.get(CORE_AUTH_TOKEN_ENV)
    return plan


def _core_data_dir(snapshot: CoreSnapshot, base: profiles.Profile) -> Path:
    """The directory Core keeps its data in: its registration's, else the one its settings name, else this shell's."""

    if snapshot.definition is not None:
        return Path(snapshot.definition.data_dir)
    configured = base.values.get(POWERCONTEXT_HOME_ENV)
    if not configured:
        return paths.data_dir()
    directory = Path(configured).expanduser()
    if not directory.is_absolute():
        # The service starts in another working directory, so a relative path would name another directory there.
        raise components.ComponentError(
            f"{POWERCONTEXT_HOME_ENV} in the Core settings must be an absolute path, not {configured}"
        )
    return directory.resolve()


def _check_core_settings(content: str, data_dir: Path) -> None:
    """Refuse Core settings that Core itself would not load, before anything is written or installed."""

    try:
        from pydantic import ValidationError

        from powercontext.server.configuration import ServerConfigurationError, server_settings_context
    except ImportError:
        return
    try:
        with server_settings_context(environment=parse_environment(content, source="core profile"), data_dir=data_dir):
            pass
    except (ServerConfigurationError, ValueError) as error:
        cause = getattr(error, "cause", None)
        problem = str(error)
        if isinstance(cause, ValidationError):
            # Name the fields only: the values may hold keys that are not known to the redactor yet.
            problem = "; ".join(
                f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
                for item in cause.errors(include_input=False, include_url=False)
            )
        raise components.ComponentError(f"the new Core settings would not load: {problem}") from error


def _core_updates(base: profiles.Profile, plan: CorePlan, options: Options, *, fresh: bool) -> dict[str, str | None]:
    """Settings this run adds to Core, and the extras and plugin they need (recorded on ``plan``)."""

    updates = _storage_updates(base, plan, fresh=fresh)
    if options.dashboard is not None:
        wanted = "true" if options.dashboard else "false"
        if base.values.get(DASHBOARD_ENV) != wanted:
            updates[DASHBOARD_ENV] = wanted
    elif fresh and DASHBOARD_ENV not in base.values:
        # A first install on a personal machine gets the Dashboard, as Desktop does.
        updates[DASHBOARD_ENV] = "true"
    if plan.database.install_extras:
        plan.extras.append(components.SEEKDB_EXTRAS)
    if "knowledge-base" in options.add:
        configured = base.values.get(components.PLUGINS_DIR_ENV)
        plugins_root = Path(configured) if configured else paths.plugins_dir()
        plan.plugin = components.plan_knowledge_base(options.plugin_source, plugins_root)
        if not configured:
            updates[components.PLUGINS_DIR_ENV] = str(plugins_root)
        if not components.extras_installed(components.KNOWLEDGE_BASE_EXTRAS):
            plan.extras.append(components.KNOWLEDGE_BASE_EXTRAS)
    return updates


def _storage_updates(base: profiles.Profile, plan: CorePlan, *, fresh: bool) -> dict[str, str | None]:
    """The database Core uses and the directory it keeps its data in (removals recorded on ``plan``)."""

    updates: dict[str, str | None] = {}
    database, state = plan.database, plan.database_state
    # seekdb data found on a first install must be named: Core's own default is SQLite.
    found_seekdb = (
        fresh and database.kind is components.Database.SEEKDB and components.DATABASE_KIND_ENV not in base.values
    )
    if database.kind is not None and state is not None and (state.kind is None or database.switching or found_seekdb):
        updates[components.DATABASE_KIND_ENV] = database.kind.value
    if database.kind is not None and database.switching:
        plan.removed = components.switch_removals(base.values, database.kind)
        updates.update(dict.fromkeys(plan.removed))
    if fresh and POWERCONTEXT_HOME_ENV not in base.values and os.environ.get(POWERCONTEXT_HOME_ENV):
        # The service drops this shell's POWERCONTEXT_HOME, so Core keeps using this directory only from its settings.
        updates[POWERCONTEXT_HOME_ENV] = str(paths.data_dir())
    return updates


def _confirm_switch(plan: CorePlan, options: Options) -> None:
    wanted = plan.database.kind
    if not plan.database.switching or wanted is None or plan.database_state is None:
        return
    warning = components.switch_warning(plan.database_state, wanted, plan.removed)
    if options.yes:
        return
    if not options.interactive:
        raise UpError(f"{warning} Add `--yes` to confirm without a terminal.")
    typer.echo(warning)
    if typer.prompt("Type `switch` to switch the database", default="", show_default=False).strip() != "switch":
        raise UpError("the database was not switched")


# Applying


def _prepare(plan: CorePlan, notices: list[str]) -> None:
    for extras in plan.extras:
        try:
            components.install_extras(extras)
        except components.ComponentError as error:
            raise UpError(str(error), ExitCode.FAILED) from error
        notices.append(f"installed the {'/'.join(extras)} dependencies")
    if plan.plugin is not None:
        try:
            components.install_plugin(plan.plugin)
        except (components.ComponentError, OSError) as error:
            raise UpError(f"cannot install the knowledge-base plugin: {error}", ExitCode.FAILED) from error
        if plan.plugin.changed:
            notices.append(f"installed the knowledge-base plugin in {plan.plugin.target}")


def _gateway_binary(options: Options, target: str, notices: list[str]) -> gateway_release.GatewayBinary:
    try:
        if options.gateway_binary is not None:
            notice = gateway_release.quarantine_notice(options.gateway_binary)
            if notice is not None:
                notices.append(notice)
            return gateway_release.use_local_binary(options.gateway_binary, target)
        recorded = _recorded_gateway()
        path, digest, version, source = (
            recorded.get("binary"),
            recorded.get("sha256"),
            recorded.get("version"),
            recorded.get("source"),
        )
        if isinstance(path, str) and isinstance(digest, str) and isinstance(version, str):
            wanted = version if source == "local" else gateway_release.release_version()
            if version == wanted:
                reused = gateway_release.reuse_installed(Path(path), digest, version)
                if reused is not None:
                    return gateway_release.GatewayBinary(reused.path, digest, version, str(source or "download"))
        return gateway_release.download(gateway_release.release_version(), target)
    except gateway_release.GatewayReleaseError as error:
        raise UpError(f"{error}; no service was changed", ExitCode.FAILED) from error


def _recorded() -> dict[str, object]:
    return paths.as_dict(paths.read_state().get("up"))


def _recorded_gateway() -> dict[str, object]:
    return paths.as_dict(_recorded().get("gateway"))


def _apply_core(core: CoreControl, snapshot: CoreSnapshot, plan: CorePlan) -> CoreOutcome:
    owner = snapshot.owner
    database = plan.database.kind.value if plan.database.kind is not None else None
    outcome = CoreOutcome(owner, Action.UNCHANGED, snapshot.endpoint, env_file=plan.registered, database=database)
    if owner is CoreOwner.DESKTOP:
        outcome.detail = "Core is managed by PowerContext Desktop; change its settings in Desktop"
        if not snapshot.running:
            outcome.action = Action.NOT_RUNNING
            outcome.detail = "Core is managed by PowerContext Desktop and is not running; start it from Desktop"
        return outcome
    if owner is CoreOwner.EXTERNAL:
        outcome.detail = "Core runs outside pc; pc uses it but does not manage it"
        return outcome

    previous = paths.active_revision("core")
    revision = None
    if plan.publish and plan.content is not None:
        # Publish, activate and prune in one step under `.state.lock`, the same lock `pc gateway` commits under,
        # so neither command can prune a revision the other has just published.
        revision = profiles.commit("core", plan.content, keep=(plan.registered, previous), expected=plan.version)
    target = revision or plan.registered
    try:
        outcome.action = _change_core(
            core, snapshot, target, changed=revision is not None and revision != plan.registered
        )
    except CoreActionError as error:
        outcome.action = Action.ROLLED_BACK if error.restored else Action.FAILED
        outcome.detail = (
            f"Core did not start with the new settings and runs with its previous ones again: {error}"
            if error.restored
            else f"Core could not be started: {error}"
        )
        if revision is not None and owner in {CoreOwner.CLI, CoreOwner.NOT_INSTALLED}:
            # The active revision must again be the one Core runs with, or the one before a failed first install.
            registered = (
                plan.registered if plan.registered and plan.registered.parent == paths.revisions_dir() else None
            )
            profiles.activate("core", registered or (previous if previous != revision else None))
        return outcome
    outcome.env_file = target
    outcome.endpoint = core.inspect().endpoint if owner is CoreOwner.NOT_INSTALLED else snapshot.endpoint
    return outcome


def _change_core(core: CoreControl, snapshot: CoreSnapshot, target: Path | None, *, changed: bool) -> Action:
    """Install, switch, start or just check Core; a switch rolls back by itself when the new settings fail."""

    if snapshot.owner is CoreOwner.NOT_INSTALLED:
        if target is None:  # pragma: no cover - a first install always publishes a revision
            raise CoreActionError("no Core settings to install")
        core.install(target)
        return Action.INSTALLED
    if changed and target is not None:
        definition = snapshot.definition
        start_on_login = definition.start_on_login if definition is not None else True
        core.configure(target, start_on_login=start_on_login, running=snapshot.running)
        if not snapshot.running:
            core.start()
        return Action.CONFIGURED
    if not snapshot.running:
        core.start()
        return Action.STARTED
    if not gateway_service.wait_for(lambda: core.ready(snapshot.endpoint), timeout=CORE_READY_TIMEOUT):
        raise CoreActionError("Core is running but did not become ready; run `pc status` and check its logs")
    return Action.UNCHANGED


def default_scope(core_url: str, token: str | None, *, create: bool = True) -> tuple[str | None, str | None]:
    """Return Core's default Scope, creating and selecting one when Core has none; or a notice why not.

    ``create=False`` only reads: a Core that Desktop manages or that runs outside pc is never written to.
    """

    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "powercontext-pc"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    opener = build_opener(ProxyHandler({}))

    def call(method: str, path: str, body: object | None = None) -> tuple[int, object]:
        request = Request(  # noqa: S310 - Core's loopback endpoint from its registration.
            f"{core_url.rstrip('/')}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers,
            method=method,
        )
        try:
            with opener.open(request, timeout=SCOPE_TIMEOUT) as response:
                return response.status, json.loads(response.read(1024 * 1024) or b"null")
        except HTTPError as error:
            error.close()
            return error.code, None

    try:
        code, payload = call("GET", "/v1/scopes/default")
        if code == 404 and not create:
            return None, "Core has no default Scope and pc does not create one in a Core it does not manage; " + (
                "the Gateway uses its own default"
            )
        if code == 404:
            code, payload = call(
                "POST",
                "/v1/scopes",
                {"title": "Default", "summary": "Default context", "idempotency_key": _DEFAULT_SCOPE_KEY},
            )
            created = paths.as_dict(payload).get("scope_id")
            if code in {200, 201} and isinstance(created, str):
                code, payload = call("PUT", "/v1/scopes/default", {"scope_id": created})
    except (OSError, URLError, ValueError) as error:
        return None, f"could not read Core's default Scope ({type(error).__name__}); the Gateway uses its own default"
    scope = paths.as_dict(payload).get("scope_id")
    if code == 200 and isinstance(scope, str):
        return scope, None
    return None, f"Core answered HTTP {code} for its default Scope; the Gateway uses its own default"


def _gateway_profile(
    manager: gateway_service.GatewayService,
    core_url: str,
    plan: CorePlan,
    scope: str | None,
    listen: str | None,
    redact: _Redactor,
) -> tuple[Path, Path | None]:
    """Commit the Gateway profile this run needs; return it and the revision that was active before."""

    # Read before the profile, so a change made by another pc in between is refused at commit.
    version = profiles.current_version("gateway")
    base = profiles.load_profile("gateway")
    values = base.values
    updates: dict[str, str | None] = {endpoints.GATEWAY_CORE_BASE_ENV: core_url}
    if INJECTION_ENV not in values:
        updates[INJECTION_ENV] = INJECTION_VALUE
    if plan.token and values.get(CORE_TOKEN_ENV) != plan.token:
        updates[CORE_TOKEN_ENV] = plan.token
    access_key = values.get(ACCESS_KEY_ENV)
    if not access_key or access_key == (plan.token or values.get(CORE_TOKEN_ENV)):
        # The Gateway warns when its client key equals the Core token; they guard different doors.
        access_key = secrets.token_urlsafe(32)
        updates[ACCESS_KEY_ENV] = access_key
    redact.add(access_key)
    for name, value in values.items():
        if _SECRET_NAME.search(name):
            _add_secret(redact, value)
    if scope is not None and values.get(DEFAULT_SCOPE_ENV) != scope:
        updates[DEFAULT_SCOPE_ENV] = scope
    if listen is not None and values.get(endpoints.GATEWAY_LISTEN_ENV) != listen:
        updates[endpoints.GATEWAY_LISTEN_ENV] = listen
    updates = {name: value for name, value in updates.items() if values.get(name) != value}
    content = base.content
    if updates:
        metadata = {**profiles.managed_metadata(base.content), "pc-config-version": profiles.CONFIG_VERSION}
        content = profiles.update_document(base.content, updates, metadata)
    previous = paths.active_revision("gateway")
    if previous is not None and base.source == previous and not updates:
        return previous, previous
    # The revision the registered service runs with is kept for its rollback; see `_apply_gateway`.
    revision = profiles.commit(
        "gateway", content, keep=(previous, gateway_service.registered_env_file(manager.adapter)), expected=version
    )
    return revision, previous


def _add_secret(redact: _Redactor, value: str) -> None:
    """Hide a secret setting; for a JSON header map also each header value and its bearer token."""

    redact.add(value)
    try:
        headers = json.loads(value)
    except ValueError:
        return
    if isinstance(headers, dict):
        for item in headers.values():
            if isinstance(item, str):
                redact.add(item)
                redact.add(item.removeprefix("Bearer ").strip() if item.startswith("Bearer ") else None)


def _apply_gateway(
    manager: gateway_service.GatewayService,
    plan: GatewayPlan,
    binary: gateway_release.GatewayBinary,
    revision: Path,
    previous_revision: Path | None,
    *,
    core_running: bool,
) -> GatewayOutcome:
    """Run the Gateway with the committed ``revision``; on failure make ``previous_revision`` active again."""

    registration = plan.registration
    identity = read_protected_file(revision).identity
    definition = gateway_service.GatewayDefinition(
        python_executable=os.path.abspath(sys.executable),
        binary=str(binary.path),
        binary_sha256=binary.sha256,
        version=binary.version,
        env_file=identity,
        log_dir=str(paths.logs_dir()),
    )
    outcome = GatewayOutcome(
        Action.UNCHANGED,
        endpoint=plan.url,
        version=binary.version,
        binary=binary.path,
        env_file=revision,
        log_location=manager.adapter.log_location(definition),
    )

    def healthy() -> bool:
        # The service itself must still run: another pc-gateway answering plan.url does not count.
        return (
            manager.adapter.state() is gateway_service.ManagerState.ACTIVE
            and status.probe_gateway(plan.url)[0] is GatewayState.RUNNING
        )

    content = manager.adapter.render(definition)
    if (
        registration.content == content
        and registration.manager is gateway_service.ManagerState.ACTIVE
        and status.probe_gateway(plan.url)[0] is GatewayState.RUNNING
    ):
        outcome.model_ready = _wait_model_ready(plan.url)
        return outcome

    was_running = registration.manager is gateway_service.ManagerState.ACTIVE
    started = False
    try:
        manager.install(definition)
        started = gateway_service.wait_for(healthy, timeout=HEALTH_TIMEOUT)
    except gateway_service.GatewayServiceError as error:
        outcome.detail = str(error)
    finally:
        if not started:
            _roll_back_gateway(manager, registration, previous_revision, was_running, outcome)
    if not started:
        # A failed new install keeps the new settings active (and the access key generated for them) for the
        # next attempt; a failed update was pointed back at the previous revision by the rollback.
        tail = gateway_service.log_tail(outcome.log_location)
        detail = outcome.detail or f"pc-gateway did not answer {plan.url}/healthz within {HEALTH_TIMEOUT:.0f}s"
        prefix = "Core is ready; the Gateway failed to start" if core_running else "the Gateway failed to start"
        outcome.detail = f"{prefix}: {detail}" + ("\n" + "\n".join(tail) if tail else "")
        return outcome
    outcome.action = Action.INSTALLED if registration.content is None else Action.UPDATED
    outcome.model_ready = _wait_model_ready(plan.url)
    return outcome


def _roll_back_gateway(
    manager: gateway_service.GatewayService,
    registration: gateway_service.Registration,
    previous_revision: Path | None,
    was_running: bool,
    outcome: GatewayOutcome,
) -> None:
    """Undo a failed Gateway change: stop a new one, or bring back the previous service file and settings."""

    try:
        if registration.content is None:
            manager.stop()
            outcome.action = Action.FAILED
            note = "the new Gateway was stopped and will not start at login"
        else:
            manager.restore(registration.content, start=was_running)
            if previous_revision is not None:
                profiles.activate("gateway", previous_revision)
            outcome.action = Action.ROLLED_BACK
            note = "the previous Gateway binary and settings were put back" + (" and restarted" if was_running else "")
    except (gateway_service.GatewayServiceError, profiles.ProfileError, OSError) as error:
        outcome.action = Action.FAILED
        note = f"undoing the Gateway change failed too ({error}); run `pc status`"
    outcome.detail = f"{outcome.detail}; {note}" if outcome.detail else note


def _wait_model_ready(url: str) -> bool:
    return gateway_service.wait_for(lambda: status.probe_gateway(url)[1] is True, timeout=MODEL_READY_TIMEOUT)


def _record(
    snapshot: CoreSnapshot, plan: CorePlan, options: Options, binary: gateway_release.GatewayBinary | None
) -> list[str]:
    enabled: list[str] = []

    def change(state: dict[str, object]) -> None:
        up = paths.as_dict(state.get("up"))
        existing = up.get("components")
        names = {item for item in existing if isinstance(item, str)} if isinstance(existing, list) else set()
        if plan.plugin is not None:
            names.add(components.KNOWLEDGE_BASE)
        enabled.extend(sorted(names))
        up["components"] = sorted(names)
        if plan.database.kind is not None:
            up["database"] = plan.database.kind.value
        up["core_owner"] = snapshot.owner.value
        gateway: dict[str, object] = {"enabled": options.gateway}
        if binary is not None:
            gateway.update({
                "binary": str(binary.path),
                "sha256": binary.sha256,
                "version": binary.version,
                "source": "local" if binary.source == "local" else "download",
            })
        elif not options.gateway:
            gateway = {**paths.as_dict(up.get("gateway")), "enabled": False}
        up["gateway"] = gateway
        state["up"] = up

    profiles.update_state(change)
    return enabled


def run(options: Options, redact: _Redactor) -> UpResult:
    notices: list[str] = []
    if _platform() == "win32" and options.gateway:
        raise UpError(_WINDOWS)
    if options.plugin_source is not None and "knowledge-base" not in options.add:
        raise UpError("--plugin-source needs --add knowledge-base")

    with profiles.exclusive_lock(
        paths.orchestration_lock_path(), timeout=0, busy="another `pc up` or `pc down` is running; wait for it"
    ):
        manager = gateway_service_manager() if options.gateway else None
        gateway_plan = _plan_gateway(options, manager, notices) if manager is not None else None
        core = core_control()
        snapshot = core.inspect()
        if snapshot.owner in {CoreOwner.CONFLICT, CoreOwner.UNKNOWN}:
            raise UpError(
                "Core's service registration or address cannot be used safely"
                + (f" ({snapshot.detail})" if snapshot.detail else "")
                + (f"; {snapshot.recovery}" if snapshot.recovery else "")
            )
        if snapshot.owner is CoreOwner.DESKTOP and "seekdb" in options.without:
            notices.append("--without seekdb only applies to a first install; Desktop manages this Core's database")
        plan = _plan_core(snapshot, options, gateway_plan.url if gateway_plan is not None else None)
        _confirm_switch(plan, options)
        if plan.removed and plan.database.kind is not None:
            notices.append(
                f"removed {', '.join(plan.removed)} from the Core settings: {plan.database.kind.value} does not use them"
            )
        if plan.database.notice is not None:
            notices.append(plan.database.notice)
        redact.add(plan.token)

        _prepare(plan, notices)
        binary = _gateway_binary(options, gateway_plan.target, notices) if gateway_plan is not None else None

        # Fixed order: pc-up.lock, then Core's service lock, then the Gateway's.
        lock_core = snapshot.owner in {CoreOwner.NOT_INSTALLED, CoreOwner.CLI}
        try:
            with core.mutation() if lock_core else nullcontext():
                core_outcome = _apply_core(core, snapshot, plan)
                gateway_outcome = GatewayOutcome(Action.SKIPPED)
                if core_outcome.action in {Action.FAILED, Action.ROLLED_BACK}:
                    gateway_outcome.detail = "the Gateway was not changed because Core is not running"
                elif manager is not None and gateway_plan is not None and binary is not None:
                    gateway_outcome = _gateway_phase(manager, gateway_plan, binary, core_outcome, plan, notices, redact)
            core_failed = core_outcome.action in {Action.FAILED, Action.ROLLED_BACK}
            enabled = [] if core_failed else _record(snapshot, plan, options, binary)
        except profiles.LockBusyError as error:
            # Core may already have changed by now, so this is not "nothing changed" (exit code 2).
            raise UpError(f"{error}; run `pc status` and then `pc up` again", ExitCode.FAILED) from error
    return UpResult(core=core_outcome, gateway=gateway_outcome, components=enabled, notices=notices)


def _gateway_phase(
    manager: gateway_service.GatewayService,
    gateway_plan: GatewayPlan,
    binary: gateway_release.GatewayBinary,
    core_outcome: CoreOutcome,
    plan: CorePlan,
    notices: list[str],
    redact: _Redactor,
) -> GatewayOutcome:
    scope, notice = (
        (None, None)
        if core_outcome.action is Action.NOT_RUNNING
        else default_scope(
            core_outcome.endpoint,
            plan.token,
            create=core_outcome.owner in {CoreOwner.NOT_INSTALLED, CoreOwner.CLI},
        )
    )
    if notice is not None:
        notices.append(notice)
    try:
        revision, previous_revision = _gateway_profile(
            manager, core_outcome.endpoint, plan, scope, gateway_plan.listen, redact
        )
    except profiles.ProfileConflictError as error:
        raise UpError(
            "the Gateway settings were changed by another pc command while `pc up` ran, so the Gateway was not "
            "changed; Core was already set up; run `pc up` again",
            ExitCode.FAILED,
        ) from error
    with manager.locked():
        outcome = _apply_gateway(
            manager,
            gateway_plan,
            binary,
            revision,
            previous_revision,
            core_running=core_outcome.action is not Action.NOT_RUNNING,
        )
    keep = {binary.path}
    if gateway_plan.registration.definition is not None:
        keep.add(Path(gateway_plan.registration.definition.binary))
    gateway_release.prune(keep)
    if not profiles.load_profile("gateway").values.keys() & set(UPSTREAM_ENVS):
        notices.append("no AI API is configured for the Gateway yet; run `pc gateway --base-url URL`")
    if outcome.model_ready is False and outcome.action not in _FAILED_ACTIONS:
        notices.append(
            "model routing is not ready yet; the Gateway keeps checking Core in the background (see `pc status`)"
        )
    return outcome


# Output


def render_text(result: UpResult) -> str:
    core, gateway = result.core, result.gateway
    owner = core.owner.value.replace("_", "-")
    database = f"  db: {core.database}" if core.database else ""
    lines = [f"core      {core.action.value.replace('_', ' ')}  {core.endpoint}  managed-by: {owner}{database}"]
    if core.action not in _FAILED_ACTIONS:
        lines.append(f"          mcp      {endpoints.mcp_url(core.endpoint)}")
    if gateway.action is Action.SKIPPED:
        lines.append("gateway   skipped")
    else:
        ready = (
            "  model-ready" if gateway.model_ready else ("  model-not-ready" if gateway.model_ready is False else "")
        )
        version = f"  pc-gateway {gateway.version}" if gateway.version else ""
        lines.append(f"gateway   {gateway.action.value.replace('_', ' ')}  {gateway.endpoint}{ready}{version}")
        if gateway.endpoint and gateway.action not in _FAILED_ACTIONS:
            lines.append(f"          models   {endpoints.gateway_model_url(gateway.endpoint)}")
        if gateway.log_location:
            lines.append(f"          logs     {gateway.log_location}")
    if result.components:
        lines.append(f"parts     {', '.join(result.components)}")
    lines.extend(f"note      {notice}" for notice in result.notices)
    for detail in (core.detail, gateway.detail):
        if detail:
            label = "action" if result.exit_code is not ExitCode.OK else "note"
            first, *rest = detail.splitlines()
            lines.append(f"{label:<10}{first}")
            lines.extend(f"          {line}" for line in rest)
    if result.exit_code is ExitCode.OK:
        lines.append(
            "next      pc link  (connect an agent)" if result.changed else "next      already running, nothing changed"
        )
    return "\n".join(lines)


def _fail(message: str, code: ExitCode, *, json_output: bool, redact: _Redactor) -> NoReturn:
    message = redact(message)
    if json_output:
        typer.echo(json.dumps({"schema_version": SCHEMA_VERSION, "ok": False, "error": message}, indent=2))
    else:
        typer.echo(f"error: {message}", err=True)
    raise typer.Exit(int(code))


def _choices(values: list[str] | None, allowed: frozenset[str], option: str) -> frozenset[str]:
    chosen = frozenset(value.strip().lower() for value in values or ())
    unknown = sorted(chosen - allowed)
    if unknown:
        raise UpError(f"{option} accepts {', '.join(sorted(allowed))}; not {', '.join(unknown)}")
    return chosen


def up(
    add: Annotated[
        list[str] | None, typer.Option("--add", metavar="COMPONENT", help="Also set up: knowledge-base.")
    ] = None,
    without: Annotated[
        list[str] | None,
        typer.Option("--without", metavar="PART", help="Leave out: seekdb (use SQLite on a first install), gateway."),
    ] = None,
    gateway_binary: Annotated[
        Path | None,
        typer.Option("--gateway-binary", metavar="PATH", help="Use this pc-gateway instead of downloading."),
    ] = None,
    gateway_port: Annotated[
        int | None,
        typer.Option("--gateway-port", metavar="PORT", min=1, max=65535, help="Gateway port on 127.0.0.1 (8787)."),
    ] = None,
    plugin_source: Annotated[
        Path | None,
        typer.Option("--plugin-source", metavar="PATH", help="Knowledge-base plugin folder for --add knowledge-base."),
    ] = None,
    switch_database: Annotated[
        Database | None,
        typer.Option("--switch-database", help="Move Core to another database; existing data is not migrated."),
    ] = None,
    dashboard: Annotated[
        Switch | None,
        typer.Option("--dashboard", help="Turn Core's web Dashboard on or off (first installs default to on)."),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Confirm a database switch without asking.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Print a stable JSON result.")] = False,
) -> None:
    """Start Core and the Gateway on this machine (installs them on first run).

    Exit codes: 0=running, 1=something failed to start, 2=nothing changed (see the message).
    """

    redact = _Redactor()
    try:
        options = Options(
            add=_choices(add, frozenset({"knowledge-base"}), "--add"),
            without=_choices(without, frozenset({"seekdb", "gateway"}), "--without"),
            gateway_binary=gateway_binary,
            gateway_port=gateway_port,
            plugin_source=plugin_source,
            switch_database=switch_database,
            dashboard=None if dashboard is None else dashboard is Switch.ON,
            yes=yes,
            json_output=json_output,
            interactive=_interactive() and not json_output,
        )
        result = run(options, redact)
    except UpError as error:
        _fail(str(error), error.code, json_output=json_output, redact=redact)
    except profiles.LockBusyError as error:
        _fail(str(error), ExitCode.USAGE, json_output=json_output, redact=redact)
    except CoreActionError as error:
        _fail(str(error), ExitCode.FAILED, json_output=json_output, redact=redact)
    except profiles.ProfileError as error:
        _fail(str(error), ExitCode.FAILED, json_output=json_output, redact=redact)
    except (typer.Exit, click.exceptions.Exit, click.ClickException, click.exceptions.Abort):
        raise
    except Exception as error:  # Never let a traceback (and its local variables) show a key.
        _fail(f"pc up failed: {type(error).__name__}", ExitCode.FAILED, json_output=json_output, redact=redact)
    if json_output:
        # Redact the values, not the serialized text: a key such as `1` or one with quotes must not break the JSON.
        typer.echo(json.dumps(redact_values(result.as_json(), redact), indent=2))
    else:
        typer.echo(redact(render_text(result)))
    raise typer.Exit(int(result.exit_code))


def register(app: typer.Typer) -> None:
    app.command("up")(up)


__all__ = [
    "SCHEMA_VERSION",
    "Action",
    "CoreActionError",
    "CoreControl",
    "CoreSnapshot",
    "ExitCode",
    "ServiceCore",
    "UpError",
    "core_control",
    "default_scope",
    "gateway_service_manager",
    "register",
    "render_text",
    "run",
    "up",
]
