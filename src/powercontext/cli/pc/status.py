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

"""Read-only ``pc status``: what runs where.

The command takes no locks and changes nothing, so it is safe to run while ``pc``, ``powercontext service`` or
PowerContext Desktop is in the middle of an operation. It reads only addresses and setting names from the
configuration files; secret values are never read into the report.

Exit codes: ``0`` when every component that is present works (including a machine where nothing is set up yet),
``1`` when a configured component is stopped or not ready, and ``2`` when another program holds a PowerContext port
or the Core service registration cannot be trusted.
"""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import IntEnum, StrEnum
from http.client import HTTPException
from importlib.metadata import PackageNotFoundError, requires, version
from pathlib import Path
from typing import TYPE_CHECKING, Annotated
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import typer
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from powercontext.cli.pc import endpoints, gateway_service, paths
from powercontext.env_file import EnvironmentFileError

if TYPE_CHECKING:
    from powercontext.service.model import ProbeResult, ServiceDefinition, ServiceStatus

SCHEMA_VERSION = 1
TARGET_BINDING_ENV = "PC_GATEWAY_TARGET_BINDING"
_TARGET_BINDING_VALUES = frozenset({"compatible", "required"})
# PowerContext Desktop installs its managed Server runtime below this directory (see ops/installer.py).
_DESKTOP_PROGRAMS = ("PowerContextManaged", "programs")
_PROBE_TIMEOUT = 2.0
# A real /healthz answer is a few dozen bytes; anything larger is not pc-gateway.
_HEALTH_BODY_LIMIT = 64 * 1024
_CLIENT_ONLY_NOTICE = (
    "client-only install: Core service management is not available here; "
    "install `powercontext[cli,server]` to run Core on this machine"
)
_CLIENT_ONLY_RECOVERY = "install `powercontext[cli,server]` to manage the Core service from this machine"
# `pc up` installs, starts and reconnects both components; advice never sends `pc` users to the lower-level commands.
_INSTALL_RECOVERY = "run `pc up` to install and start Core and the Gateway"
_START_RECOVERY = "Core is stopped; run `pc up` to start it"
_DESKTOP_RECOVERY = "Core is managed by PowerContext Desktop; start it or change it in Desktop"
_DESKTOP_CONFLICT_RECOVERY = (
    "Core is managed by PowerContext Desktop and its registration looks inconsistent; resolve it in Desktop"
)

ProbeFunction = Callable[[str], "ProbeResult"]


class ExitCode(IntEnum):
    OK = 0
    UNHEALTHY = 1
    CONFLICT = 2


class CoreOwner(StrEnum):
    """Who controls the Core process on this machine."""

    NOT_INSTALLED = "not_installed"
    CLI = "cli"
    DESKTOP = "desktop"
    EXTERNAL = "external"
    CONFLICT = "conflict"
    # The service manager could not be queried at all; the report says why.
    UNKNOWN = "unknown"


class CoreState(StrEnum):
    RUNNING = "running"
    STOPPED = "stopped"
    CONFLICT = "conflict"
    UNKNOWN = "unknown"


class Readiness(StrEnum):
    READY = "ready"
    DEGRADED = "degraded"
    NOT_READY = "not_ready"
    UNKNOWN = "unknown"


class GatewayState(StrEnum):
    RUNNING = "running"
    NOT_RUNNING = "not_running"
    NOT_CONFIGURED = "not_configured"
    CONFLICT = "conflict"


# Keys of ``ServiceStatus.as_json()``; the Core report keeps them so it reads like ``powercontext service status``.
_SERVICE_FIELDS = (
    "support",
    "registration",
    "definition",
    "manager_ownership",
    "manager",
    "server_liveness",
    "log_location",
)


@dataclass(frozen=True)
class CoreReport:
    managed_by: CoreOwner
    state: CoreState
    readiness: Readiness
    endpoint: endpoints.Endpoint
    service: Mapping[str, str | None] | None = None
    recovery_action: str | None = None
    detail: str | None = None

    @property
    def problem(self) -> ExitCode:
        if self.managed_by is CoreOwner.CONFLICT:
            return ExitCode.CONFLICT
        if self.managed_by is CoreOwner.UNKNOWN:
            return ExitCode.UNHEALTHY
        if self.managed_by in {CoreOwner.CLI, CoreOwner.DESKTOP, CoreOwner.EXTERNAL} and (
            self.state is not CoreState.RUNNING or self.readiness is Readiness.NOT_READY
        ):
            return ExitCode.UNHEALTHY
        return ExitCode.OK

    def as_json(self) -> dict[str, object]:
        service = self.service or {}
        return {
            "managed_by": self.managed_by.value,
            "state": self.state.value,
            "readiness": self.readiness.value,
            "endpoint": self.endpoint.url,
            "endpoint_source": self.endpoint.source.value,
            "mcp_url": endpoints.mcp_url(self.endpoint.url),
            **{name: service.get(name) for name in _SERVICE_FIELDS},
            "recovery_action": self.recovery_action,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class GatewayReport:
    state: GatewayState
    configured: bool
    endpoint: endpoints.Endpoint
    model_ready: bool | None = None
    core_base: str | None = None
    target_binding: Mapping[str, str] | None = None
    recovery_action: str | None = None
    detail: str | None = None
    # The registration made by `pc up`, read without touching the service manager beyond a status query.
    service: Mapping[str, object] | None = None

    @property
    def problem(self) -> ExitCode:
        if self.state is GatewayState.CONFLICT:
            return ExitCode.CONFLICT
        if self.state is GatewayState.NOT_RUNNING or (self.state is GatewayState.RUNNING and not self.model_ready):
            return ExitCode.UNHEALTHY
        return ExitCode.OK

    def as_json(self) -> dict[str, object]:
        return {
            "state": self.state.value,
            "configured": self.configured,
            "endpoint": self.endpoint.url,
            "endpoint_source": self.endpoint.source.value,
            "model_url": endpoints.gateway_model_url(self.endpoint.url),
            "model_ready": self.model_ready,
            "core_base": self.core_base,
            "target_binding": dict(self.target_binding) if self.target_binding is not None else None,
            "service": dict(self.service) if self.service is not None else None,
            "recovery_action": self.recovery_action,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class StatusReport:
    client_only: bool
    core: CoreReport
    gateway: GatewayReport
    notices: tuple[str, ...]
    # Set when state.json is damaged or names a revision that is gone: settings were lost, not never written.
    state_recovery: str | None = None
    # What `pc up` last set up: the database and the optional components it enabled.
    components: Mapping[str, object] | None = None

    @property
    def exit_code(self) -> ExitCode:
        state = ExitCode.UNHEALTHY if self.state_recovery is not None else ExitCode.OK
        return max(self.core.problem, self.gateway.problem, state)

    def as_json(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": self.exit_code is ExitCode.OK,
            "install": "client-only" if self.client_only else "full",
            "core": self.core.as_json(),
            "gateway": self.gateway.as_json(),
            "components": dict(self.components) if self.components is not None else None,
            "paths": {
                "config_dir": str(paths.config_dir()),
                "core_env": str(paths.core_env_path()),
                "gateway_env": str(paths.gateway_env_path()),
                "data_dir": str(paths.data_dir()),
            },
            "notices": list(self.notices),
        }


def collect_status(environ: Mapping[str, str] | None = None) -> StatusReport:
    """Inspect Core and the Gateway without changing either."""

    environment = os.environ if environ is None else environ
    notices: list[str] = []
    core, controller_available = _inspect_core()
    client_only = not controller_available or not _server_role_installed()
    if client_only:
        notices.append(_CLIENT_ONLY_NOTICE)
        if core.recovery_action is not None and "powercontext service" in core.recovery_action:
            # `powercontext service` is not part of this install, so its advice would point nowhere.
            core = replace(core, recovery_action=_CLIENT_ONLY_RECOVERY)
    elif (core.service or {}).get("support") == "unsupported":
        notices.append("this platform has no supported service manager; Core can only run in the foreground here")
    elif core.managed_by is CoreOwner.NOT_INSTALLED and core.state is not CoreState.CONFLICT:
        core = replace(core, recovery_action=_INSTALL_RECOVERY)
    elif (
        core.managed_by is CoreOwner.CLI
        and core.state is CoreState.STOPPED
        and core.recovery_action is not None
        and "powercontext service start" in core.recovery_action
    ):
        core = replace(core, recovery_action=_START_RECOVERY)
    gateway = _inspect_gateway(paths.gateway_env_path(), environment, notices)
    if (
        gateway.core_base is not None
        and core.managed_by in {CoreOwner.CLI, CoreOwner.DESKTOP, CoreOwner.EXTERNAL}
        and not endpoints.same_origin(gateway.core_base, core.endpoint.url)
    ):
        notices.append(
            f"the Gateway connects to Core at {gateway.core_base}, but Core is at {core.endpoint.url}; "
            "run `pc up` to reconnect it"
        )
    state_recovery = None
    problems = paths.state_problems()
    if problems:
        notices.extend(f"{problem}; the settings shown are fallbacks" for problem in problems)
        backup = paths.newest_backup("gateway")
        state_recovery = "run `pc gateway --base-url URL --api-key -` again to rebuild the settings" + (
            f" (the newest backup on disk is {backup})" if backup is not None else ""
        )
    return StatusReport(
        client_only=client_only,
        core=core,
        gateway=gateway,
        notices=tuple(notices),
        state_recovery=state_recovery,
        components=_components(),
    )


def _components() -> Mapping[str, object] | None:
    recorded = paths.read_state().get("up")
    if not isinstance(recorded, dict):
        return None
    database = recorded.get("database")
    enabled = recorded.get("components")
    gateway = recorded.get("gateway")
    return {
        "database": database if isinstance(database, str) else None,
        "enabled": sorted(item for item in enabled if isinstance(item, str)) if isinstance(enabled, list) else [],
        "gateway": isinstance(gateway, dict) and gateway.get("enabled") is True,
    }


def _gateway_service() -> Mapping[str, object] | None:
    try:
        registration = gateway_service.GatewayService().inspect()
    except Exception:  # Status reports what it can; a broken service manager must not hide the rest.
        return None
    if registration.state is gateway_service.RegistrationState.UNSUPPORTED:
        return None
    return registration.as_json()


def _server_role_installed() -> bool:
    """Whether the `server` extra is installed, judged the same way the `powercontext` root enables its commands."""

    try:
        requirements = [Requirement(value) for value in requires("powercontext") or ()]
    except PackageNotFoundError:
        return False
    for requirement in requirements:
        if requirement.marker is None or not requirement.marker.evaluate({"extra": "server"}):
            continue
        if canonicalize_name(requirement.name) == "powercontext":
            # Nested roles such as `builtin` ship with every install that has `pc`.
            continue
        try:
            installed = version(requirement.name)
        except PackageNotFoundError:
            return False
        if not requirement.specifier.contains(installed, prereleases=True):
            return False
    return True


def _inspect_core() -> tuple[CoreReport, bool]:
    report, available, _definition = inspect_core()
    return report, available


def inspect_core() -> tuple[CoreReport, bool, ServiceDefinition | None]:
    """Classify Core, report whether the service controller could be imported, and return its registration.

    A registration made by another install or by Desktop is still read when this install only has the client role.
    """

    try:
        from powercontext.service import probe
    except ImportError:
        return _core_without_probes(), False, None
    probe_server = _tolerant(probe.probe_server)
    probe_readiness = _tolerant(probe.probe_readiness)
    try:
        from powercontext.service.adapters import native_service_adapter
        from powercontext.service.controller import ServiceController
    except ImportError:
        return _unmanaged_core(probe_server, probe_readiness, service=None, recovery=None), False, None

    observed: list[ProbeResult] = []

    def recording_probe(endpoint: str) -> ProbeResult:
        result = probe_server(endpoint)
        observed.append(result)
        return result

    try:
        adapter = native_service_adapter()
        controller = ServiceController(adapter, probe=recording_probe, readiness_probe=probe_readiness)
        service_status = controller.status()
        # Only the registered definition tells Desktop's isolated runtime apart from a CLI install.
        definition = adapter.inspect().definition if service_status.endpoint is not None else None
    except Exception as error:  # Status must report a broken service manager, not crash on it.
        return (
            CoreReport(
                managed_by=CoreOwner.UNKNOWN,
                state=CoreState.UNKNOWN,
                readiness=Readiness.UNKNOWN,
                endpoint=endpoints.core_endpoint(None),
                recovery_action="run `powercontext service status` for details",
                detail=f"cannot inspect the Core service: {type(error).__name__}",
            ),
            True,
            None,
        )
    return (
        _classify_core(
            service_status,
            definition,
            observed[-1] if observed else None,
            probe_server=probe_server,
            probe_readiness=probe_readiness,
        ),
        True,
        definition,
    )


def _tolerant(probe: ProbeFunction) -> ProbeFunction:
    """Treat a listener that does not speak HTTP as a conflict instead of letting `http.client` errors escape."""

    from powercontext.service.model import ProbeResult, ProbeState

    def guarded(endpoint: str) -> ProbeResult:
        try:
            return probe(endpoint)
        except HTTPException:
            return ProbeResult(ProbeState.CONFLICT, "listener did not answer like PowerContext")

    return guarded


def _classify_core(
    status: ServiceStatus,
    definition: ServiceDefinition | None,
    probe: ProbeResult | None,
    *,
    probe_server: ProbeFunction,
    probe_readiness: ProbeFunction,
) -> CoreReport:
    from powercontext.service.model import (
        LivenessState,
        ManagerOwnershipState,
        ProbeState,
        RegistrationState,
        SupportState,
    )

    service = status.as_json()
    if status.support is SupportState.UNSUPPORTED or status.registration is RegistrationState.NOT_INSTALLED:
        return _unmanaged_core(probe_server, probe_readiness, service=service, recovery=status.recovery_action)

    endpoint = endpoints.core_endpoint(status.endpoint)
    if status.registration is not RegistrationState.INSTALLED or definition is None:
        return CoreReport(
            managed_by=CoreOwner.CONFLICT,
            state=CoreState.UNKNOWN,
            readiness=Readiness.UNKNOWN,
            endpoint=endpoint,
            service=service,
            recovery_action=status.recovery_action,
            detail=status.detail,
        )

    desktop = desktop_managed(definition)
    conflicting_listener = probe is not None and probe.state is ProbeState.CONFLICT
    if (
        status.manager_ownership in {ManagerOwnershipState.FOREIGN, ManagerOwnershipState.UNKNOWN}
        or conflicting_listener
    ):
        owner = CoreOwner.CONFLICT
    elif desktop:
        owner = CoreOwner.DESKTOP
    else:
        owner = CoreOwner.CLI

    if status.server_liveness is LivenessState.LIVE:
        state = CoreState.RUNNING
    elif conflicting_listener:
        state = CoreState.CONFLICT
    else:
        state = CoreState.STOPPED
    readiness = _readiness(probe_readiness, endpoint.url) if state is CoreState.RUNNING else Readiness.UNKNOWN

    recovery = status.recovery_action
    if desktop:
        # The CLI's advice for a Desktop registration is always `powercontext service install`, because its Python
        # differs from this one. Following it would re-register Core here and take it away from Desktop.
        if owner is CoreOwner.CONFLICT:
            recovery = _DESKTOP_CONFLICT_RECOVERY
        elif state is CoreState.RUNNING and readiness is not Readiness.NOT_READY:
            recovery = None
        else:
            recovery = _DESKTOP_RECOVERY
    return CoreReport(
        managed_by=owner,
        state=state,
        readiness=readiness,
        endpoint=endpoint,
        service=service,
        recovery_action=recovery,
        detail=status.detail,
    )


def _unmanaged_core(
    probe_server: ProbeFunction,
    probe_readiness: ProbeFunction,
    *,
    service: Mapping[str, str | None] | None,
    recovery: str | None,
) -> CoreReport:
    """Classify a Core that no service registration describes by what answers on the default address."""

    from powercontext.service.model import ProbeState

    endpoint = endpoints.core_endpoint(None)
    probe = probe_server(endpoint.url)
    if probe.state is ProbeState.LIVE:
        return CoreReport(
            managed_by=CoreOwner.EXTERNAL,
            state=CoreState.RUNNING,
            readiness=_readiness(probe_readiness, endpoint.url),
            endpoint=endpoint,
            service=service,
            detail="Core is running but is not registered as a service on this machine",
        )
    if probe.state is ProbeState.CONFLICT:
        return CoreReport(
            managed_by=CoreOwner.CONFLICT,
            state=CoreState.CONFLICT,
            readiness=Readiness.UNKNOWN,
            endpoint=endpoint,
            service=service,
            recovery_action=f"another program is using {endpoint.url}; stop it before starting Core",
            detail=probe.detail,
        )
    return CoreReport(
        managed_by=CoreOwner.NOT_INSTALLED,
        state=CoreState.STOPPED,
        readiness=Readiness.UNKNOWN,
        endpoint=endpoint,
        service=service,
        recovery_action=recovery,
    )


def _core_without_probes() -> CoreReport:
    return CoreReport(
        managed_by=CoreOwner.NOT_INSTALLED,
        state=CoreState.UNKNOWN,
        readiness=Readiness.UNKNOWN,
        endpoint=endpoints.core_endpoint(None),
        detail="Core health probes are not available in this install",
    )


def desktop_managed(definition: ServiceDefinition) -> bool:
    """Whether PowerContext Desktop installed this Core registration (its isolated runtime or its programs folder)."""

    if definition.isolated_runtime:
        return True
    parts = Path(definition.python_executable).parts
    return any(parts[index : index + len(_DESKTOP_PROGRAMS)] == _DESKTOP_PROGRAMS for index in range(len(parts)))


def _readiness(probe_readiness: ProbeFunction, endpoint: str) -> Readiness:
    from powercontext.service.model import ProbeState

    result = probe_readiness(endpoint)
    if result.state is not ProbeState.LIVE:
        return Readiness.NOT_READY
    if result.detail.endswith(f"readiness={Readiness.DEGRADED.value}"):
        return Readiness.DEGRADED
    return Readiness.READY


def _inspect_gateway(env_path: Path, environ: Mapping[str, str], notices: list[str]) -> GatewayReport:
    configured = env_path.is_file()
    try:
        gateway_env = endpoints.read_gateway_env(env_path)
    except EnvironmentFileError as error:
        # Only the location is kept: the parser may quote part of the offending line.
        notices.append(f"{str(error).split(': ', 1)[0]}; settings in {env_path} were ignored")
        gateway_env = {}
    endpoint, core_base = _gateway_addresses(gateway_env, env_path, notices)
    binding = _target_binding(environ, gateway_env)

    state, model_ready, detail = probe_gateway(endpoint.url)
    recovery = None
    if state is GatewayState.NOT_RUNNING and not configured:
        state = GatewayState.NOT_CONFIGURED
    elif state is GatewayState.NOT_RUNNING:
        recovery = "the Gateway is configured but not running; run `pc up`"
    elif state is GatewayState.CONFLICT:
        recovery = f"another program is using {endpoint.url}; stop it or move the Gateway to another port"
    elif not model_ready:
        recovery = "the Gateway is waiting for Core; model routing starts once Core is ready"
    service = _gateway_service()
    if service is not None and service["registration"] == gateway_service.RegistrationState.FOREIGN.value:
        notices.append(f"the Gateway service file was not written by pc: {service['detail']}")
    elif (
        service is not None
        and service["registration"] == gateway_service.RegistrationState.INSTALLED.value
        and state is GatewayState.NOT_RUNNING
    ):
        recovery = "the Gateway service is stopped; run `pc up` to start it"
    if (
        service is not None
        and service["registration"] == gateway_service.RegistrationState.INSTALLED.value
        and isinstance(service.get("env_file"), str)
        and Path(str(service["env_file"])) != Path(os.path.abspath(env_path))
    ):
        # `pc gateway` changed the settings after `pc up` registered the service; the service still runs the old ones.
        recovery = (
            "the Gateway settings were updated but the running Gateway service still uses the previous ones; "
            + ("run `pc up` to apply them")
        )
    return GatewayReport(
        state=state,
        configured=configured,
        endpoint=endpoint,
        model_ready=model_ready,
        core_base=core_base,
        target_binding=binding,
        recovery_action=recovery,
        detail=detail,
        service=service,
    )


def _gateway_addresses(
    gateway_env: Mapping[str, str], env_path: Path, notices: list[str]
) -> tuple[endpoints.Endpoint, str | None]:
    """The Gateway's own address and the Core address it connects to, noting settings that cannot be used."""

    endpoint = endpoints.gateway_endpoint(gateway_env)
    listen = gateway_env.get(endpoints.GATEWAY_LISTEN_ENV)
    if listen is not None and endpoint.source is endpoints.EndpointSource.DEFAULT:
        notices.append(
            f"{endpoints.GATEWAY_LISTEN_ENV} in {env_path} is not an IP address:port; checked the default address"
        )
    core_base_setting = gateway_env.get(endpoints.GATEWAY_CORE_BASE_ENV)
    core_base = endpoints.display_url(core_base_setting) if core_base_setting else None
    if core_base_setting and core_base is None:
        notices.append(
            f"{endpoints.GATEWAY_CORE_BASE_ENV} in {env_path} is not an http(s) URL; "
            "the Gateway's Core address was not checked"
        )
    return endpoint, core_base


def _target_binding(environ: Mapping[str, str], gateway_env: Mapping[str, str]) -> Mapping[str, str] | None:
    """Report the binding mode only when someone set it; ``pc`` itself leaves the Gateway default alone."""

    for source, settings in (("env", environ), ("gateway.env", gateway_env)):
        value = settings.get(TARGET_BINDING_ENV)
        if value is not None:
            return {"value": value if value in _TARGET_BINDING_VALUES else "invalid", "source": source}
    return None


def probe_gateway(url: str) -> tuple[GatewayState, bool | None, str | None]:
    """Tell pc-gateway apart from nothing or another program on ``url``; also reports ``model_ready``."""

    parsed = urlsplit(url)
    host, port = parsed.hostname, parsed.port
    if host is None or port is None:
        return GatewayState.CONFLICT, None, "the Gateway address is not a valid HTTP endpoint"
    try:
        with socket.create_connection((host, port), timeout=min(_PROBE_TIMEOUT, 0.5)):
            pass
    except OSError:
        return GatewayState.NOT_RUNNING, None, f"nothing is listening on {url}"

    request = Request(  # noqa: S310 - the URL is built from an IP address and port, always http.
        f"{url}/healthz", headers={"Accept": "application/json", "User-Agent": "powercontext-pc"}
    )
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=_PROBE_TIMEOUT) as response:
            body = response.read(_HEALTH_BODY_LIMIT + 1)
    except HTTPError as error:
        error.close()
        return GatewayState.CONFLICT, None, f"{url}/healthz returned HTTP {error.code}; this is not pc-gateway"
    except (OSError, URLError, HTTPException):
        # HTTPException covers listeners that do not speak HTTP at all, such as an SSH server.
        return GatewayState.CONFLICT, None, f"{url} did not answer /healthz like pc-gateway"
    try:
        payload = json.loads(body) if len(body) <= _HEALTH_BODY_LIMIT else None
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or payload.get("service") != "pc-gateway" or payload.get("status") != "ok":
        return GatewayState.CONFLICT, None, f"{url} is served by a program that is not pc-gateway"
    return GatewayState.RUNNING, payload.get("model_ready") is True, None


def render_text(report: StatusReport) -> str:
    """Render the report for a terminal: one block per component, then notes and next steps."""

    core, gateway = report.core, report.gateway
    lines = [_core_line(core)]
    if core.state is CoreState.RUNNING:
        lines.append(f"          mcp      {endpoints.mcp_url(core.endpoint.url)}")
    log_location = (core.service or {}).get("log_location")
    if log_location:
        lines.append(f"          logs     {log_location}")
    lines.append(_gateway_line(gateway))
    if gateway.state is GatewayState.RUNNING:
        lines.append(f"          models   {endpoints.gateway_model_url(gateway.endpoint.url)}")
    if gateway.core_base is not None:
        lines.append(f"          core     {gateway.core_base}")
    if gateway.target_binding is not None:
        value, source = gateway.target_binding["value"], gateway.target_binding["source"]
        origin = f"environment variable {TARGET_BINDING_ENV}" if source == "env" else str(paths.gateway_env_path())
        lines.append(f"          binding  {value} (from {origin})")
    service = gateway.service
    if service is not None and service["registration"] != gateway_service.RegistrationState.NOT_INSTALLED.value:
        version = f"  pc-gateway {service['version']}" if service.get("version") else ""
        lines.append(f"          service  {service['registration']}  {service['manager']}{version}")
        if service.get("log_location"):
            lines.append(f"          logs     {service['log_location']}")
    components = report.components
    if components is not None:
        listed = components.get("enabled")
        enabled = ", ".join(str(item) for item in listed) if isinstance(listed, list) and listed else "-"
        lines.append(f"parts     database: {components.get('database') or 'unknown'}  optional: {enabled}")
    lines.append(f"config    {paths.config_dir()}")
    lines.append(f"data      {paths.data_dir()}")
    lines.extend(f"note      {notice}" for notice in report.notices)
    actions = [action for action in (core.recovery_action, gateway.recovery_action, report.state_recovery) if action]
    lines.extend(f"action    {action}" for action in actions)
    if not actions:
        lines.append("action    -")
    return "\n".join(lines)


def _core_line(core: CoreReport) -> str:
    owner = {
        CoreOwner.NOT_INSTALLED: "not installed",
        CoreOwner.CLI: "managed-by: cli",
        CoreOwner.DESKTOP: "managed-by: desktop",
        CoreOwner.EXTERNAL: "managed-by: external",
        CoreOwner.CONFLICT: "conflict",
        CoreOwner.UNKNOWN: "unknown",
    }[core.managed_by]
    state = core.state.value
    if core.state is CoreState.RUNNING:
        state = f"{state}  {core.readiness.value.replace('_', '-')}"
    return f"core      {state}  {core.endpoint.url}  {owner}"


def _gateway_line(gateway: GatewayReport) -> str:
    state = gateway.state.value.replace("_", "-")
    if gateway.state is GatewayState.RUNNING:
        state = f"{state}  {'model-ready' if gateway.model_ready else 'model-not-ready'}"
    return f"gateway   {state}  {gateway.endpoint.url}"


def status(
    json_output: Annotated[bool, typer.Option("--json", help="Print a stable JSON report.")] = False,
) -> None:
    """Show what is running and where.

    Exit codes: 0=ok, 1=unhealthy, 2=conflict.
    """

    report = collect_status()
    if json_output:
        typer.echo(json.dumps(report.as_json(), indent=2))
    else:
        typer.echo(render_text(report))
    raise typer.Exit(int(report.exit_code))


def register(app: typer.Typer) -> None:
    app.command("status")(status)


__all__ = [
    "SCHEMA_VERSION",
    "CoreOwner",
    "CoreReport",
    "CoreState",
    "ExitCode",
    "GatewayReport",
    "GatewayState",
    "Readiness",
    "StatusReport",
    "collect_status",
    "desktop_managed",
    "inspect_core",
    "probe_gateway",
    "register",
    "render_text",
    "status",
]
