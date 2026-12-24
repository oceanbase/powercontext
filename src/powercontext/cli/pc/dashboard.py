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

"""``pc dashboard``: open PowerContext Desktop when it is installed, otherwise Core's web Dashboard.

``--web`` always opens ``<core>/dashboard/``. The Dashboard is optional in Core; when it is turned off, the command
says how to turn it on and exits with ``1`` instead of opening a page that does not exist.
"""

from __future__ import annotations

import subprocess
import sys
import webbrowser
from email.message import Message
from pathlib import Path
from typing import IO, Annotated
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import typer
from typing_extensions import override

from powercontext.cli.pc import profiles
from powercontext.cli.pc import up as up_module
from powercontext.cli.pc.status import CoreOwner

DESKTOP_APP = "PowerContext Desktop.app"
DASHBOARD_PATH = "/dashboard/"
PROBE_TIMEOUT = 3.0


class _NoRedirect(HTTPRedirectHandler):
    """A redirect (for example to a sign-in page) already shows that the Dashboard exists."""

    @override
    def redirect_request(
        self, req: Request, fp: IO[bytes], code: int, msg: str, headers: Message, newurl: str
    ) -> Request | None:
        return None


def desktop_app() -> Path | None:
    """Return the installed PowerContext Desktop app bundle (macOS), if any."""

    if sys.platform != "darwin":
        return None
    for root in (Path("/Applications"), Path.home() / "Applications"):
        candidate = root / DESKTOP_APP
        if candidate.is_dir():
            return candidate
    return None


def open_desktop(app: Path) -> bool:
    try:
        return subprocess.run(["open", str(app)], check=False, timeout=15).returncode == 0  # noqa: S603, S607
    except (OSError, subprocess.SubprocessError):
        return False


def open_url(url: str) -> bool:
    return webbrowser.open(url)


def dashboard_answers(core_url: str) -> bool | None:
    """Whether ``/dashboard/`` exists on Core: ``False`` for 404, ``None`` when Core cannot be asked."""

    request = Request(  # noqa: S310 - Core's loopback endpoint from its registration.
        f"{core_url.rstrip('/')}{DASHBOARD_PATH}", headers={"User-Agent": "powercontext-pc"}, method="GET"
    )
    try:
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=PROBE_TIMEOUT):
            return True
    except HTTPError as error:
        error.close()
        return error.code != 404
    except (OSError, URLError):
        return None


def _configured_off(owner: CoreOwner) -> bool:
    """Whether the Core settings that ``pc`` manages turn the Dashboard off explicitly."""

    if owner not in {CoreOwner.CLI, CoreOwner.NOT_INSTALLED}:
        return False
    try:
        value = profiles.load_profile("core").values.get(up_module.DASHBOARD_ENV)
    except profiles.ProfileError:
        return False
    return value is not None and value.strip().lower() in {"false", "0", "no", "off"}


def _disabled_guidance(owner: CoreOwner) -> str:
    if owner is CoreOwner.DESKTOP:
        return "the Dashboard is turned off in this Core; turn it on in PowerContext Desktop's settings"
    if owner is CoreOwner.EXTERNAL:
        return (
            "the Dashboard is turned off in this Core, which pc did not start; "
            f"set {up_module.DASHBOARD_ENV}=true where you start it (for example before `powercontext server run`)"
        )
    return "the Dashboard is turned off in this Core; turn it on with `pc up --dashboard on`"


def dashboard(
    web: Annotated[bool, typer.Option("--web", help="Open the web Dashboard even when Desktop is installed.")] = False,
) -> None:
    """Open PowerContext Desktop, or the web Dashboard.

    Exit codes: 0=opened, 1=Core is not running or the Dashboard is turned off.
    """

    if not web and (app := desktop_app()) is not None and open_desktop(app):
        typer.echo(f"opened {app}")
        raise typer.Exit(0)
    try:
        snapshot = up_module.core_control().inspect()
    except up_module.UpError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from error
    if snapshot.owner in {CoreOwner.CONFLICT, CoreOwner.UNKNOWN} or not snapshot.running:
        where = "start it from PowerContext Desktop" if snapshot.owner is CoreOwner.DESKTOP else "start it with `pc up`"
        typer.echo(f"error: Core is not running; {where}", err=True)
        raise typer.Exit(1)
    url = f"{snapshot.endpoint.rstrip('/')}{DASHBOARD_PATH}"
    if _configured_off(snapshot.owner) or dashboard_answers(snapshot.endpoint) is False:
        typer.echo(f"error: {_disabled_guidance(snapshot.owner)}", err=True)
        raise typer.Exit(1)
    typer.echo(url)
    if not open_url(url):
        typer.echo("could not open a browser; open the address above yourself", err=True)
    raise typer.Exit(0)


def register(app: typer.Typer) -> None:
    app.command("dashboard")(dashboard)


__all__ = ["dashboard", "dashboard_answers", "desktop_app", "open_desktop", "open_url", "register"]
