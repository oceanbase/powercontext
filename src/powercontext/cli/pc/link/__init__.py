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

"""``pc link``: print the standard settings that connect an agent to PowerContext.

The command only prints. It writes no file, runs no agent CLI, and installs no hook or plugin; its only request is a
liveness check of Core on loopback. Addresses come from :mod:`powercontext.cli.pc.endpoints`, so they follow a Core
port changed by Desktop and a Gateway port set in ``gateway.env``. The Gateway access key is printed only by the
explicit ``pc link --print-key``; every other output fetches it with that command instead of spelling it out.
"""

from __future__ import annotations

import json
import shutil
from enum import StrEnum
from importlib.resources import files
from string import Template
from typing import Annotated, NoReturn

import typer

from powercontext.cli.pc import endpoints, paths
from powercontext.cli.pc.link import antigravity, claude_code, codex, generic
from powercontext.cli.pc.link.generic import (
    GATEWAY_API_KEY_ENV,
    GATEWAY_PROTOCOLS,
    PRINT_KEY_COMMAND,
    Addresses,
    AgentLink,
)
from powercontext.env_file import EnvironmentFileError

SCHEMA_VERSION = 1
NOT_SET_UP = "# Not set up yet: run 'pc gateway', then 'pc up'; the settings below will work after that."
PROMPT_TEMPLATE = "connect-prompt.md"
SKILL_TEMPLATE = "SKILL.md"


class Agent(StrEnum):
    CODEX = "codex"
    CLAUDE_CODE = "claude-code"
    ANTIGRAVITY = "antigravity"
    GENERIC = "generic"


LINKS: dict[Agent, AgentLink] = {
    Agent.CODEX: codex.LINK,
    Agent.CLAUDE_CODE: claude_code.LINK,
    Agent.ANTIGRAVITY: antigravity.LINK,
    Agent.GENERIC: generic.LINK,
}


def collect_addresses(notices: list[str]) -> Addresses:
    """Work out where agents reach Core and the Gateway, adding a notice for each fallback worth knowing."""

    core = endpoints.core_endpoint(_registered_core_endpoint())
    core_running = _core_running(core.url)
    if core.source is endpoints.EndpointSource.DEFAULT and not core_running:
        notices.append(f"Core is not running at its default address {core.url}")

    env_path = paths.gateway_env_path()
    configured = env_path.is_file()
    try:
        gateway_env = endpoints.read_gateway_env(env_path)
    except EnvironmentFileError as error:
        notices.append(f"{_error_location(error)}; settings in {env_path} were ignored")
        gateway_env = {}
    gateway = endpoints.gateway_endpoint(gateway_env)
    if not configured:
        notices.append(f"the Gateway is not configured yet ({env_path} not found); using its default address")
    elif endpoints.GATEWAY_LISTEN_ENV in gateway_env and gateway.source is endpoints.EndpointSource.DEFAULT:
        notices.append(f"{endpoints.GATEWAY_LISTEN_ENV} in {env_path} is not an IP address:port; using the default")
    return Addresses(
        core=core,
        core_running=core_running,
        gateway=gateway,
        gateway_env=env_path,
        gateway_configured=configured,
        # Only presence is checked; the key itself is never kept or shown.
        gateway_key_required=bool(gateway_env.get(GATEWAY_API_KEY_ENV, "").strip()),
    )


def _error_location(error: EnvironmentFileError) -> str:
    """Keep only where an env file is broken: the parser may quote part of the offending line."""

    return str(error).split(": ", 1)[0]


def _core_running(url: str) -> bool:
    """Whether a PowerContext Core answers on ``url``; anything else, including an error, counts as not running."""

    try:
        from powercontext.service.model import ProbeState
        from powercontext.service.probe import probe_server
    except ImportError:
        return False
    try:
        return probe_server(url).state is ProbeState.LIVE
    except Exception:  # A listener that does not speak HTTP is simply not Core.
        return False


def print_access_key() -> NoReturn:
    """Print ``PC_GATEWAY_API_KEY`` from ``gateway.env`` and nothing else; exit ``1`` when there is none."""

    env_path = paths.gateway_env_path()
    try:
        key = endpoints.read_gateway_env(env_path).get(GATEWAY_API_KEY_ENV, "")
    except EnvironmentFileError as error:
        _fail(f"{_error_location(error)}; cannot read the Gateway access key")
    if not key.strip():
        where = str(env_path) if env_path.is_file() else f"{env_path} (not found)"
        _fail(
            f"the Gateway has no access key: {GATEWAY_API_KEY_ENV} is not set in {where}; "
            "agents can use any non-empty key such as `local`"
        )
    typer.echo(key)
    raise typer.Exit(0)


def _registered_core_endpoint() -> str | None:
    """Read Core's registered endpoint without touching the service; ``None`` when it cannot be known."""

    try:
        from powercontext.service.adapters import native_service_adapter
        from powercontext.service.model import RegistrationState
    except ImportError:
        return None
    try:
        registration = native_service_adapter().inspect()
    except Exception:  # A broken service manager only means the default address is used.
        return None
    if registration.state is not RegistrationState.INSTALLED or registration.definition is None:
        return None
    return registration.definition.endpoint or None


def render_agent(link: AgentLink, addresses: Addresses, model: str | None) -> str:
    return "\n".join(link.render(addresses, model, link.legacy_plugin()))


def render_overview(addresses: Addresses) -> str:
    lines = [
        "# PowerContext on this machine",
        f"#   models  {addresses.model_url}  (OpenAI Chat Completions and Responses, through the Gateway)",
        f"#   mcp     {addresses.mcp_url}",
        "#",
        "# Agents; run `pc link AGENT` for exact settings:",
    ]
    for agent, link in LINKS.items():
        if link.executable is None:
            continue
        found = "found" if shutil.which(link.executable) else "not found"
        lines.append(f"#   {agent.value:<12} {found:<10} {link.summary}")
    lines.extend(["#", "# Other agents (pc link generic):", render_agent(generic.LINK, addresses, None)])
    return "\n".join(lines)


def render_prompt(addresses: Addresses, agent: Agent | None) -> str:
    link = LINKS[agent or Agent.GENERIC]
    return _template(PROMPT_TEMPLATE).substitute(
        model_url=addresses.model_url,
        mcp_url=addresses.mcp_url,
        api_key=addresses.shell_api_key(),
        api_key_hint=addresses.api_key_hint(),
        agent_note=link.prompt_note(addresses),
    )


def render_skill(addresses: Addresses) -> str:
    return _template(SKILL_TEMPLATE).substitute(model_url=addresses.model_url, mcp_url=addresses.mcp_url)


def _template(name: str) -> Template:
    return Template(files("powercontext.cli.pc").joinpath("assets", name).read_text(encoding="utf-8"))


def link_report(addresses: Addresses, agent: Agent | None, model: str | None, notices: list[str]) -> dict[str, object]:
    """A stable description of every target, for scripts and PowerContext Desktop."""

    agents: dict[str, object] = {}
    for name, link in LINKS.items():
        legacy = link.legacy_plugin()
        agents[name.value] = {
            "cli": link.executable,
            "installed": None if link.executable is None else shutil.which(link.executable) is not None,
            "model_traffic": link.model_traffic,
            "mcp_command": link.mcp_command(addresses),
            "legacy_plugin": None if legacy is None else str(legacy),
            **link.describe(addresses, model, legacy),
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "agent": None if agent is None else agent.value,
        "gateway": {
            "configured": addresses.gateway_configured,
            "endpoint": addresses.gateway.url,
            "endpoint_source": addresses.gateway.source.value,
            "base_url": addresses.model_url,
            "protocols": list(GATEWAY_PROTOCOLS),
            "api_key_required": addresses.gateway_key_required,
            # ``None`` with a key set: run ``api_key_command`` to get it, so this report never contains it.
            "api_key": addresses.api_key,
            "api_key_command": list(PRINT_KEY_COMMAND) if addresses.gateway_key_required else None,
        },
        "mcp": {
            "name": generic.MCP_SERVER_NAME,
            "url": addresses.mcp_url,
            "transport": "http",
            "core_endpoint": addresses.core.url,
            "endpoint_source": addresses.core.source.value,
        },
        "agents": agents,
        "notices": notices,
    }


def _fail(message: str, code: int = 1) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code)


def _usage_error(message: str) -> NoReturn:
    _fail(message, 2)


def _check_arguments(
    agent: Agent | None, *, prompt: bool, skill: bool, json_output: bool, model: str | None, print_key: bool
) -> None:
    """Reject combinations whose meaning would be ambiguous or whose options would be silently ignored."""

    if print_key and (agent is not None or prompt or skill or json_output or model is not None):
        _usage_error("--print-key takes no other arguments")
    if sum((prompt, skill, json_output)) > 1:
        _usage_error("use only one of --prompt, --skill and --json")
    if skill and agent is not None:
        _usage_error("--skill is the same for every agent; leave out AGENT")
    if model is None:
        return
    if not model.strip():
        _usage_error("--model needs a model name")
    # The model only fills the Codex profile, which the JSON report also carries for every agent.
    if prompt or skill or agent not in {Agent.CODEX, None} or (agent is None and not json_output):
        _usage_error("--model only applies to `pc link codex` and `pc link --json`")


def link(
    agent: Annotated[
        Agent | None,
        typer.Argument(help="Agent to connect; without one, list detected agents and the generic settings."),
    ] = None,
    prompt: Annotated[
        bool, typer.Option("--prompt", help="Print instructions an agent can follow to connect itself.")
    ] = False,
    skill: Annotated[
        bool, typer.Option("--skill", help="Print a reusable SKILL.md (powercontext-connect) for any agent.")
    ] = False,
    model: Annotated[
        str | None, typer.Option("--model", help="Model name for the Codex profile.", show_default=False)
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print a stable JSON description.")] = False,
    print_key: Annotated[
        bool,
        typer.Option(
            "--print-key",
            help='Print only the Gateway access key, for use as "$(pc link --print-key)" in a launch command.',
        ),
    ] = False,
) -> None:
    """Connect an agent: print the standard settings. Nothing is written."""

    _check_arguments(agent, prompt=prompt, skill=skill, json_output=json_output, model=model, print_key=print_key)
    if print_key:
        print_access_key()

    notices: list[str] = []
    addresses = collect_addresses(notices)
    if json_output:
        typer.echo(json.dumps(link_report(addresses, agent, model, notices), indent=2))
        return
    if skill:
        typer.echo(render_skill(addresses), nl=False)
        return
    if prompt:
        typer.echo(render_prompt(addresses, agent), nl=False)
        return
    text = render_overview(addresses) if agent is None else render_agent(LINKS[agent], addresses, model)
    if not addresses.gateway_configured and not addresses.core_running:
        # Put first what a reader on an empty machine must do before any of the settings can work.
        typer.echo(NOT_SET_UP)
    typer.echo(text)
    if notices:
        typer.echo("")
        typer.echo("\n".join(f"# note: {notice}" for notice in notices))


def register(app: typer.Typer) -> None:
    app.command("link", help="Connect an agent (prints settings; nothing is written).")(link)


__all__ = [
    "LINKS",
    "SCHEMA_VERSION",
    "Agent",
    "collect_addresses",
    "link",
    "link_report",
    "print_access_key",
    "register",
    "render_agent",
    "render_overview",
    "render_prompt",
    "render_skill",
]
