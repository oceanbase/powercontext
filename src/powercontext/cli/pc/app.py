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

"""Root of the ``pc`` command.

Commands are registered statically from this package. Unlike ``powercontext``, the root never loads the
``powercontext.cli`` entry-point group, so installed plugins cannot add commands to ``pc --help``.
"""

from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from typing import Annotated, cast

import typer

PROG_NAME = "pc"
HELP_OPTION_NAMES = ("-h", "--help")

# Modules in this package that expose ``register(app: typer.Typer) -> None``, one per line in ``pc --help`` order.
# Adding a command means adding its module and one line here.
COMMAND_MODULES = ("up", "down", "status", "gateway", "update", "dashboard")


def version_text() -> str:
    """Describe this ``pc`` and where it comes from, so a future native launcher can report differently.

    The Python ``pc`` ships inside the ``powercontext`` package and always shares its version.
    """

    try:
        package_version = version("powercontext")
    except PackageNotFoundError:
        package_version = "unknown"
    return f"{PROG_NAME} {package_version} (python; powercontext {package_version})"


def _show_version(value: bool) -> None:
    if value:
        typer.echo(version_text())
        raise typer.Exit()


app = typer.Typer(
    name=PROG_NAME,
    help="PowerContext on this machine: Core and Gateway in one place.",
    epilog="Advanced: powercontext --help",
    context_settings={"help_option_names": HELP_OPTION_NAMES},
    no_args_is_help=True,
    add_completion=False,
    # Tracebacks with local variables could print settings read from the configuration files.
    pretty_exceptions_enable=False,
)


@app.callback()
def root(
    _version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_show_version,
            is_eager=True,
            help="Show the pc version and where it comes from, then exit.",
        ),
    ] = False,
) -> None:
    """PowerContext on this machine: Core and Gateway in one place."""


for _name in COMMAND_MODULES:
    _register = cast(Callable[[typer.Typer], None], import_module(f"powercontext.cli.pc.{_name}").register)
    _register(app)


def main() -> None:
    app(prog_name=PROG_NAME)


__all__ = ["COMMAND_MODULES", "app", "main", "version_text"]
