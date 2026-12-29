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

"""User-facing lifecycle commands for the personal PowerContext Server service."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated

import typer

from powercontext.server import cli as _server_role_dependency
from powercontext.server.configuration import ServerConfigurationError, server_settings_context
from powercontext.server.inference_notice import write_inference_capability_notice
from powercontext.service.controller import ServiceController
from powercontext.service.model import ManagerState, ServiceError, ServiceStatus

del _server_role_dependency

HELP_OPTION_NAMES = ("-h", "--help")

app = typer.Typer(
    name="service",
    context_settings={"help_option_names": HELP_OPTION_NAMES},
    help="Manage the current user's persistent PowerContext Server.",
    no_args_is_help=True,
)


@app.callback()
def main() -> None:
    """Manage one native current-user PowerContext Server registration."""


@app.command()
def install(
    env_file: Annotated[
        Path | None,
        typer.Option(help="Load persistent Server and provider settings from this protected environment file."),
    ] = None,
    observability: Annotated[
        bool, typer.Option(help="Persist the installed observability profile for service restarts.")
    ] = False,
    start_on_login: Annotated[
        bool | None,
        typer.Option(
            "--start-on-login/--no-start-on-login",
            help="Start the Server automatically when the current user logs in (Windows).",
        ),
    ] = None,
) -> None:
    """Install or update the personal Server service, preserving an explicit stop."""

    if start_on_login is None:
        start_on_login = (
            typer.confirm("Enable automatic Server startup when you log in?", default=False)
            if sys.platform == "win32"
            else True
        )
    if not start_on_login and sys.platform != "win32":
        typer.echo("--no-start-on-login is currently supported only on Windows.", err=True)
        raise typer.Exit(code=2)
    expanded_env_file = env_file.expanduser() if env_file is not None else None
    try:
        with server_settings_context(env_file=expanded_env_file, observability=observability) as settings:
            generation_model = settings.inference.generation_model
            embedding_model = settings.inference.embedding_model
        controller = _controller()
        status = (
            controller.install(env_file=expanded_env_file, start_on_login=start_on_login, observability=True)
            if observability
            else controller.install(env_file=expanded_env_file, start_on_login=start_on_login)
        )
    except (OSError, ServerConfigurationError, ServiceError) as error:
        typer.echo(f"PowerContext personal service installation failed: {error}", err=True)
        if isinstance(error, ServiceError) and error.status is not None:
            _write_status(error.status, json_output=False)
        if isinstance(error, ServiceError):
            exit_code = error.exit_code
        elif isinstance(error, ServerConfigurationError):
            exit_code = 2
        else:
            exit_code = 1
        raise typer.Exit(code=exit_code) from error
    if status.manager in {ManagerState.INACTIVE, ManagerState.FAILED}:
        message = (
            "PowerContext personal service registration updated "
            f"{'with login auto-start configured' if start_on_login else 'without login auto-start'}. "
            "The service remains stopped with automatic activation suppressed. "
            "Run `powercontext service start` when ready."
        )
    else:
        message = (
            "PowerContext personal service installed with login auto-start."
            if start_on_login
            else "PowerContext personal service installed without login auto-start."
        )
    typer.echo(message)
    _write_environment_guidance(expanded_env_file)
    write_inference_capability_notice(
        generation_model=generation_model,
        embedding_model=embedding_model,
    )
    _write_status(status, json_output=False)


@app.command()
def status(
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Write the service state as JSON."),
    ] = False,
) -> None:
    """Inspect registration, manager state, liveness, and logs."""

    try:
        service_status = _controller().status()
    except (OSError, ServiceError) as error:
        typer.echo(f"PowerContext personal service status failed: {error}", err=True)
        raise typer.Exit(code=error.exit_code if isinstance(error, ServiceError) else 1) from error
    _write_status(service_status, json_output=json_output)
    if not service_status.ok:
        raise typer.Exit(code=1)


@app.command()
def start() -> None:
    """Start the registered Server, apply required migrations and check readiness."""

    _run_lifecycle("start")


@app.command()
def stop() -> None:
    """Stop the owned Server and suppress automatic activation, retaining configuration."""

    _run_lifecycle("stop")


@app.command()
def restart() -> None:
    """Stop then start the registered Server, including any required migrations."""

    _run_lifecycle("restart")


def _report_startup_wait() -> None:
    typer.echo(
        "Waiting for managed service startup. "
        "If progress is unknown, inspect the manager logs. "
        "Check powercontext service status or run powercontext server db-migrate status "
        "with the same database configuration in another terminal.",
        err=True,
    )


def _run_lifecycle(operation: str) -> None:
    controller = _controller()
    try:
        if operation in {"start", "restart"}:
            service_status = getattr(controller, operation)(
                on_wait=_report_startup_wait, on_progress=lambda message: typer.echo(message, err=True)
            )
        else:
            service_status = controller.stop()
    except (OSError, ServiceError) as error:
        typer.echo(f"PowerContext personal service {operation} failed: {error}", err=True)
        for note in getattr(error, "__notes__", ()):
            typer.echo(note, err=True)
        if isinstance(error, ServiceError) and error.status is not None:
            _write_status(error.status, json_output=False)
        raise typer.Exit(code=error.exit_code if isinstance(error, ServiceError) else 1) from error
    except KeyboardInterrupt as error:
        for note in getattr(error, "__notes__", ()):
            typer.echo(note, err=True)
        raise
    typer.echo(f"PowerContext personal service {operation} completed.")
    _write_status(service_status, json_output=False)


@app.command()
def uninstall() -> None:
    """Stop and remove the PowerContext-owned personal service registration."""

    try:
        status = _controller().uninstall()
    except (OSError, ServiceError) as error:
        typer.echo(f"PowerContext personal service uninstall failed: {error}", err=True)
        if isinstance(error, ServiceError) and error.status is not None:
            _write_status(error.status, json_output=False)
        raise typer.Exit(code=error.exit_code if isinstance(error, ServiceError) else 1) from error
    typer.echo("PowerContext personal service uninstalled.")
    _write_status(status, json_output=False)


def _controller() -> ServiceController:
    return ServiceController()


def _write_status(status: ServiceStatus, *, json_output: bool) -> None:
    if json_output:
        typer.echo(json.dumps(status.as_json(), indent=2))
        return
    typer.echo(f"support: {status.support.value}")
    typer.echo(f"registration: {status.registration.value}")
    typer.echo(f"definition: {status.definition.value}")
    typer.echo(f"manager ownership: {status.manager_ownership.value}")
    typer.echo(f"manager: {status.manager.value}")
    liveness = status.server_liveness.value
    if status.endpoint is not None:
        liveness = f"{liveness} ({status.endpoint})"
    typer.echo(f"server liveness: {liveness}")
    if startup := status.startup:
        summary = (
            f"startup: {startup['phase']} committed={startup['committed_revision'] or 'unknown'} "
            f"updated={startup['updated']:.0f}"
        )
        if startup["applying"]:
            summary += f" applying={startup['applying']}"
        if startup["error_code"]:
            summary += f" error={startup['error_code']}"
        typer.echo(summary)
    typer.echo(f"logs: {status.log_location or 'unavailable'}")
    if status.detail:
        typer.echo(f"detail: {status.detail}")
    if status.recovery_action:
        typer.echo(f"action: {status.recovery_action}")


def _write_environment_guidance(env_file: Path | None) -> None:
    """Tell operators where persistent settings and optional credentials are stored."""

    if env_file is None:
        typer.echo("environment file: not configured (the service uses its process environment)")
        typer.echo(
            "token location: POWERCONTEXT_SERVER_AUTH_TOKEN in the service environment when authentication is enabled;"
            " the value is never printed"
        )
        return
    typer.echo(f"environment file: {env_file.expanduser().resolve()} (mode 0600)")
    typer.echo(
        "token location: POWERCONTEXT_SERVER_AUTH_TOKEN in this file when authentication is enabled;"
        " the value is never printed"
    )


__all__ = ["app"]
