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

"""``pc down``: stop the Gateway, then Core, and keep both from starting at login until the next ``pc up``.

The Gateway goes first and gets its full drain (up to 35 seconds). Core registered by PowerContext Desktop keeps
running unless ``--all`` is given. Registrations and settings stay in place, so ``pc up`` brings both back as they
were.

Exit codes: ``0`` when everything that ``pc`` manages is stopped, ``1`` when something could not be stopped,
``2`` when the request could not be started (another ``pc up``/``pc down`` is running).
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Annotated

import typer

from powercontext.cli.pc import gateway_service, paths, profiles
from powercontext.cli.pc import up as up_module
from powercontext.cli.pc.status import CoreOwner

SCHEMA_VERSION = 1


class Stop(StrEnum):
    STOPPED = "stopped"
    LEFT_RUNNING = "left_running"
    NOT_INSTALLED = "not_installed"
    FAILED = "failed"


@dataclass
class DownResult:
    gateway: Stop
    core: Stop
    core_owner: CoreOwner | None
    notices: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return 1 if Stop.FAILED in {self.gateway, self.core} else 0

    def as_json(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": self.exit_code == 0,
            "gateway": self.gateway.value,
            "core": self.core.value,
            "core_managed_by": self.core_owner.value if self.core_owner is not None else None,
            "notices": list(self.notices),
        }


def _stop_gateway(manager: gateway_service.GatewayService, notices: list[str]) -> Stop:
    try:
        registration = manager.inspect()
    except (gateway_service.GatewayServiceError, OSError) as error:
        notices.append(f"the Gateway service could not be inspected: {error}")
        return Stop.FAILED
    if registration.state in {
        gateway_service.RegistrationState.NOT_INSTALLED,
        gateway_service.RegistrationState.UNSUPPORTED,
    }:
        return Stop.NOT_INSTALLED
    if registration.state is gateway_service.RegistrationState.FOREIGN:
        notices.append(f"the Gateway service file was not written by pc and was left alone: {registration.detail}")
        return Stop.FAILED
    try:
        with manager.locked():
            manager.stop()
    except (gateway_service.GatewayServiceError, profiles.ProfileError, OSError) as error:
        notices.append(f"the Gateway could not be stopped: {error}")
        return Stop.FAILED
    return Stop.STOPPED


def _stop_core(core: up_module.CoreControl, owner: CoreOwner, *, everything: bool, notices: list[str]) -> Stop:
    if owner is CoreOwner.NOT_INSTALLED:
        return Stop.NOT_INSTALLED
    if owner is CoreOwner.EXTERNAL:
        notices.append("Core runs outside pc (for example `powercontext server run`); stop it where it was started")
        return Stop.LEFT_RUNNING
    if owner is CoreOwner.DESKTOP and not everything:
        notices.append("Core is managed by PowerContext Desktop and keeps running; add --all to stop it too")
        return Stop.LEFT_RUNNING
    if owner in {CoreOwner.CONFLICT, CoreOwner.UNKNOWN}:
        notices.append("Core's service registration cannot be used safely and was left alone; run `pc status`")
        return Stop.FAILED
    try:
        core.stop()
    except up_module.CoreActionError as error:
        notices.append(f"Core could not be stopped: {error}")
        return Stop.FAILED
    return Stop.STOPPED


def run(*, everything: bool) -> DownResult:
    notices: list[str] = []
    with profiles.exclusive_lock(
        paths.orchestration_lock_path(), timeout=0, busy="another `pc up` or `pc down` is running; wait for it"
    ):
        try:
            core: up_module.CoreControl | None = up_module.core_control()
        except up_module.UpError as error:
            core = None
            notices.append(str(error))
        owner = core.inspect().owner if core is not None else None
        stops_core = core is not None and (owner is CoreOwner.CLI or (owner is CoreOwner.DESKTOP and everything))
        # Fixed order: pc-up.lock, then Core's service lock, then the Gateway's; the Gateway stops first.
        try:
            with core.mutation() if stops_core and core is not None else nullcontext():
                gateway = _stop_gateway(up_module.gateway_service_manager(), notices)
                if core is None or owner is None:
                    core_stop = Stop.NOT_INSTALLED
                else:
                    core_stop = _stop_core(core, owner, everything=everything, notices=notices)
        except up_module.CoreActionError as error:
            # Core's service lock is busy (Desktop or `powercontext service` is working); nothing was stopped.
            notices.append(f"Core's service is busy, so nothing was stopped: {error}")
            return DownResult(gateway=Stop.FAILED, core=Stop.FAILED, core_owner=owner, notices=notices)
    return DownResult(gateway=gateway, core=core_stop, core_owner=owner, notices=notices)


def render_text(result: DownResult) -> str:
    lines = [
        f"gateway   {result.gateway.value.replace('_', ' ')}",
        f"core      {result.core.value.replace('_', ' ')}"
        + (f"  managed-by: {result.core_owner.value.replace('_', '-')}" if result.core_owner is not None else ""),
    ]
    lines.extend(f"note      {notice}" for notice in result.notices)
    if result.exit_code == 0 and Stop.STOPPED in {result.gateway, result.core}:
        lines.append("next      pc up  (start again)")
    return "\n".join(lines)


def down(
    everything: Annotated[
        bool, typer.Option("--all", help="Also stop a Core that PowerContext Desktop manages.")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Print a stable JSON result.")] = False,
) -> None:
    """Stop the Gateway, then Core.

    Exit codes: 0=stopped, 1=something could not be stopped, 2=another pc up/down is running.
    """

    try:
        result = run(everything=everything)
    except profiles.LockBusyError as error:
        if json_output:
            typer.echo(json.dumps({"schema_version": SCHEMA_VERSION, "ok": False, "error": str(error)}, indent=2))
        else:
            typer.echo(f"error: {error}", err=True)
        raise typer.Exit(2) from error
    typer.echo(json.dumps(result.as_json(), indent=2) if json_output else render_text(result))
    raise typer.Exit(result.exit_code)


def register(app: typer.Typer) -> None:
    app.command("down")(down)


__all__ = ["SCHEMA_VERSION", "DownResult", "Stop", "down", "register", "render_text", "run"]
