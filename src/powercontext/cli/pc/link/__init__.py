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

"""``pc link`` and ``pc unlink``: connect an agent to PowerContext with its standard settings, and undo exactly that.

By default ``pc link`` only prints. It writes no file, runs no agent CLI, and installs no hook or plugin; its only
request is a liveness check of Core on loopback. Addresses come from :mod:`powercontext.cli.pc.endpoints`, so they
follow a Core port changed by Desktop and a Gateway port set in ``gateway.env``. The Gateway access key is printed
only by the explicit ``pc link --print-key``; every other output fetches it with that command instead of spelling it
out.

``pc link AGENT --write`` and ``pc link --skill --output DIR`` apply the same settings, but only in ways that can be
undone: a file of pc's own, or the agent's own ``mcp add`` command. Nothing is copied into plugin or hook directories
and no existing agent file is edited. Each change is recorded in ``links.json`` (see :mod:`.ledger`), and
``pc unlink`` reverses recorded changes that are still the way pc left them.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from importlib.resources import files
from pathlib import Path
from string import Template
from typing import Annotated, NoReturn

import typer

from powercontext.cli.pc import endpoints, paths
from powercontext.cli.pc.link import antigravity, claude_code, codex, generic, ledger
from powercontext.cli.pc.link.generic import (
    GATEWAY_API_KEY_ENV,
    GATEWAY_PROTOCOLS,
    MCP_SERVER_NAME,
    PRINT_KEY_COMMAND,
    Addresses,
    AgentLink,
)
from powercontext.cli.pc.link.ledger import LinkError, LinkRecord, McpCli
from powercontext.env_file import EnvironmentFileError, read_environment_file

SCHEMA_VERSION = 1
NOT_SET_UP = "# Not set up yet: run 'pc gateway', then 'pc up'; the settings below will work after that."
PROMPT_TEMPLATE = "connect-prompt.md"
SKILL_TEMPLATE = "SKILL.md"
# `pc link --skill --output DIR` writes DIR/powercontext-connect/SKILL.md, recorded under this ledger agent name.
SKILL_AGENT = "skill"
SKILL_DIRECTORY = "powercontext-connect"
# The variable Codex reads the Core token from when Core requires one and --bearer-token-env is not given.
DEFAULT_TOKEN_ENV = "POWERCONTEXT_CLIENT_API_TOKEN"  # noqa: S105 - a variable name, not a token
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# The first line of every file pc writes for an agent starts like this.
PC_HEADER_PREFIX = b"# Written by `pc "
_PROFILE_MODE = 0o600
_SKILL_MODE = 0o644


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


class WritableAgent(StrEnum):
    CODEX = "codex"
    CLAUDE_CODE = "claude-code"
    ANTIGRAVITY = "antigravity"


MCP_CLIS: dict[str, McpCli] = {
    WritableAgent.CODEX: codex.MCP_CLI,
    WritableAgent.CLAUDE_CODE: claude_code.MCP_CLI,
    WritableAgent.ANTIGRAVITY: antigravity.MCP_CLI,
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


def _mcp_label(name: str | None, cli: str | None, config_root: str | None) -> str:
    return f"MCP server `{name}` ({cli}" + (f" in {config_root})" if config_root else ")")


@dataclass(frozen=True)
class Change:
    """One thing ``pc link --write`` or ``pc unlink`` did, or declined to do, and why."""

    kind: str
    target: str
    result: str
    detail: str = ""
    cli: str | None = None
    config_root: str | None = None

    @property
    def label(self) -> str:
        return self.target if self.kind == ledger.FILE else _mcp_label(self.target, self.cli, self.config_root)

    def as_dict(self) -> dict[str, str | None]:
        return {
            "kind": self.kind,
            "target": self.target,
            "cli": self.cli,
            "config_root": self.config_root,
            "result": self.result,
            "detail": self.detail,
        }


# Results that leave the request unfinished and make the command exit with 1.
_FAILURES = frozenset({"refused", "failed"})


@dataclass
class Outcome:
    action: str
    agent: str
    changes: list[Change] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    launch_command: str | None = None

    @property
    def ok(self) -> bool:
        return not self.errors and not any(change.result in _FAILURES for change in self.changes)

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "action": self.action,
            "agent": self.agent,
            "ok": self.ok,
            "ledger": str(paths.links_ledger_path()),
            "changes": [change.as_dict() for change in self.changes],
            "launch_command": self.launch_command,
            "errors": self.errors,
            "notices": self.notices,
        }


@dataclass(frozen=True)
class _FileWrite:
    agent: str
    path: Path
    content: bytes
    mode: int
    # "create" a new file, "replace" one pc wrote, or "adopt" a file that already holds exactly pc's content.
    action: str


def _without_pc_header(content: bytes) -> bytes:
    """Compare files the way a reader would: without pc's leading comment and trailing blank lines."""

    first, newline, rest = content.partition(b"\n")
    if newline and first.startswith(PC_HEADER_PREFIX):
        content = rest
    return content.rstrip(b"\r\n")


def _plan_file(
    agent: str, path: Path, content: bytes, mode: int, records: list[LinkRecord], rerun: str
) -> _FileWrite | None:
    """Decide how to write a file of pc's own; ``None`` when it is already in place, LinkError when it is not ours.

    A file the user saved by hand from ``pc link``'s printed settings, identical apart from pc's header comment, is
    adopted as pc's own instead of being refused.
    """

    current = ledger.file_sha256(path)
    if current is None:
        return _FileWrite(agent, path, content, mode, "create")
    record = ledger.find(records, agent=agent, kind=ledger.FILE, path=str(path))
    if record is None or record.sha256 != current:
        existing = ledger.read_file(path, max(len(content) * 2, 4096))
        if existing is not None and _without_pc_header(existing) == _without_pc_header(content):
            return _FileWrite(agent, path, existing, mode, "adopt")
        backup = shlex.quote(f"{path}.bak")
        raise LinkError(  # noqa: TRY003
            "already exists with other content and was not written by pc, or was changed after pc wrote it; "
            f"left as is. To let pc write it, keep a backup and rerun: mv {shlex.quote(str(path))} {backup} && {rerun}"
        )
    if current == ledger.sha256(content):
        return None
    return _FileWrite(agent, path, content, mode, "replace")


def _apply_file(plan: _FileWrite, ledger_path: Path) -> Change:
    if plan.action != "adopt":
        ledger.write_file(plan.path, plan.content, mode=plan.mode, replace=plan.action == "replace")
    ledger.remember(
        ledger_path,
        LinkRecord(
            agent=plan.agent,
            kind=ledger.FILE,
            created_at=ledger.now(),
            path=str(plan.path),
            sha256=ledger.sha256(plan.content),
        ),
    )
    if plan.action == "adopt":
        return Change(
            ledger.FILE,
            str(plan.path),
            "unchanged",
            "already holds exactly these settings; recorded so `pc unlink` can remove it",
        )
    return Change(ledger.FILE, str(plan.path), "updated" if plan.action == "replace" else "created")


def _core_requires_token() -> bool:
    """Whether pc's ``core.env`` turns on Core's access control. Only these two switches are looked at."""

    try:
        values = read_environment_file(paths.core_env_path())
    except (OSError, EnvironmentFileError):
        return False
    mode = values.get("POWERCONTEXT_SERVER_ACCESS_MODE", "").strip().lower()
    legacy = values.get("POWERCONTEXT_SERVER_AUTH_ENABLED", "").strip().lower()
    return mode == "enforced" or legacy in {"1", "true", "yes", "on"}


def _display(cli: McpCli, arguments: list[str]) -> str:
    # Double quotes keep a `$VARIABLE` reference expandable when the line is pasted into a shell.
    return " ".join([cli.executable, *(f'"{argument}"' if " " in argument else argument for argument in arguments)])


def _plan_mcp(
    agent: WritableAgent,
    executable: str,
    url: str,
    token_env: str | None,
    records: list[LinkRecord],
) -> tuple[list[str] | None, Change | None]:
    """Return the ``mcp add`` arguments to run, or the reason nothing is added."""

    cli = MCP_CLIS[agent]
    root = cli.config_root()

    def outcome(result: str, detail: str) -> tuple[None, Change]:
        return None, Change(ledger.MCP_CLI, MCP_SERVER_NAME, result, detail, cli.executable, root)

    legacy = LINKS[Agent(agent.value)].legacy_plugin()
    if legacy is not None:
        return outcome(
            "skipped",
            f"the PowerContext {agent.value} plugin ({legacy}) already registers it; "
            "remove the plugin first to use the standard setup instead",
        )
    if token_env is not None and cli.token_in_header:
        manual = _display(cli, cli.add_arguments(MCP_SERVER_NAME, url, token_env))
        return outcome(
            "refused",
            f"Core requires a token, and {cli.executable} can only keep it as a plain-text header in its own "
            f"settings, so pc does not write it. To accept that, run yourself: {manual}",
        )
    try:
        registered = cli.lookup(executable, MCP_SERVER_NAME, root)
    except LinkError as error:
        return outcome("refused", f"cannot tell whether it is already registered: {error}")
    record = ledger.find(
        records, agent=agent.value, kind=ledger.MCP_CLI, name=MCP_SERVER_NAME, cli=cli.executable, config_root=root
    )
    if registered is None:
        return cli.add_arguments(MCP_SERVER_NAME, url, token_env), None
    if record is not None and ledger.same_url(registered.url, record.url):
        if ledger.same_url(record.url, url):
            # The CLIs do not all show how the token is passed, so a changed token setting is left to a fresh link.
            again = f"; to change how it gets the token, run `pc unlink {agent.value}` and then this command again"
            return outcome("unchanged", "already added by pc" + (again if token_env is not None else ""))
        return outcome(
            "skipped",
            f"pc added it for {record.url}; run `pc unlink {agent.value}` and then this command again to use {url}",
        )
    return outcome(
        "skipped", f"{cli.executable} already has an MCP server with this name that pc did not add; left as is"
    )


def _plan_profile(addresses: Addresses, model: str, records: list[LinkRecord], result: Outcome) -> _FileWrite | None:
    path = codex.profile_path().absolute()
    result.launch_command = codex.launch_command(addresses, codex.legacy_plugin())
    try:
        rerun = f"pc link codex --write --model {shlex.quote(model)}"
        content = codex.profile_file(addresses, model)
        plan = _plan_file(WritableAgent.CODEX.value, path, content, _PROFILE_MODE, records, rerun)
    except LinkError as error:
        result.changes.append(Change(ledger.FILE, str(path), "refused", str(error)))
        return None
    if plan is None:
        result.changes.append(Change(ledger.FILE, str(path), "unchanged", "already written by pc"))
    return plan


def _add_mcp(agent: WritableAgent, executable: str, arguments: list[str], url: str, ledger_path: Path) -> Change:
    cli = MCP_CLIS[agent]
    root = cli.config_root()
    command = _display(cli, arguments)
    completed = ledger.run([executable, *arguments], env=cli.environment(root))
    if completed.returncode != 0:
        raise ledger.failure(command, completed)
    ledger.remember(
        ledger_path,
        LinkRecord(
            agent=agent.value,
            kind=ledger.MCP_CLI,
            created_at=ledger.now(),
            name=MCP_SERVER_NAME,
            cli=cli.executable,
            url=url,
            config_root=root,
        ),
    )
    return Change(ledger.MCP_CLI, MCP_SERVER_NAME, "added", f"ran `{command}`", cli.executable, root)


def write_link(agent: WritableAgent, addresses: Addresses, model: str | None, token_env: str | None) -> Outcome:
    """Apply ``pc link AGENT``: check everything first, change nothing if any part is refused, record each change."""

    result = Outcome("link", agent.value)
    cli = MCP_CLIS[agent]
    ledger_path = paths.links_ledger_path()
    executable = cli.resolve()
    if executable is None:
        result.errors.append(
            f"`{cli.executable}` was not found on PATH; install it first, or run `pc link {agent.value}` "
            "to print the settings instead"
        )
        return result
    try:
        records = ledger.load(ledger_path)
    except LinkError as error:
        result.errors.append(str(error))
        return result
    token_env = _token_env(token_env, result)

    file_plan = None
    if agent is WritableAgent.CODEX and model is not None:
        file_plan = _plan_profile(addresses, model, records, result)
    add_arguments, skipped = _plan_mcp(agent, executable, addresses.mcp_url, token_env, records)
    if not result.ok or (skipped is not None and skipped.result in _FAILURES):
        result.changes.extend([] if skipped is None else [skipped])
        result.notices.append("Nothing was changed.")
        return result

    try:
        if file_plan is not None or add_arguments is not None:
            ledger.ensure_writable(ledger_path)
        if file_plan is not None:
            result.changes.append(_apply_file(file_plan, ledger_path))
        if skipped is not None:
            result.changes.append(skipped)
        if add_arguments is not None:
            result.changes.append(_add_mcp(agent, executable, add_arguments, addresses.mcp_url, ledger_path))
    except LinkError as error:
        result.errors.append(str(error))
    return result


def _token_env(given: str | None, result: Outcome) -> str | None:
    """The variable that holds the Core token, when Core requires one. Only presence is checked, never the value."""

    token_env = given
    if token_env is None and _core_requires_token():
        token_env = DEFAULT_TOKEN_ENV
        result.notices.append(
            f"Core requires a token (access control is enforced in {paths.core_env_path()}); "
            f"the agent reads it from ${token_env}"
        )
    if token_env is not None and token_env not in os.environ:
        result.notices.append(
            f"{token_env} is not set in this shell; set it to the Core token before starting the agent"
        )
    return token_env


def write_skill(addresses: Addresses, output: Path) -> Outcome:
    """Write ``SKILL.md`` into ``OUTPUT/powercontext-connect/`` and record it."""

    result = Outcome("link", SKILL_AGENT)
    ledger_path = paths.links_ledger_path()
    path = (output.expanduser().absolute() / SKILL_DIRECTORY / SKILL_TEMPLATE).absolute()
    try:
        records = ledger.load(ledger_path)
        rerun = f"pc link --skill --output {shlex.quote(str(output))}"
        plan = _plan_file(SKILL_AGENT, path, render_skill(addresses).encode("utf-8"), _SKILL_MODE, records, rerun)
    except LinkError as error:
        result.changes.append(Change(ledger.FILE, str(path), "refused", str(error)))
        result.notices.append("Nothing was changed.")
        return result
    if plan is None:
        result.changes.append(Change(ledger.FILE, str(path), "unchanged", "already written by pc"))
        return result
    try:
        ledger.ensure_writable(ledger_path)
        result.changes.append(_apply_file(plan, ledger_path))
    except LinkError as error:
        result.errors.append(str(error))
    return result


def _undo_file(record: LinkRecord, ledger_path: Path) -> Change:
    path = Path(record.path or "")
    try:
        current = ledger.file_sha256(path)
    except LinkError:
        ledger.forget(ledger_path, record)
        return Change(ledger.FILE, str(path), "kept", "no longer the file pc wrote; left as is")
    if current is None:
        ledger.forget(ledger_path, record)
        return Change(ledger.FILE, str(path), "gone", "already removed")
    if current != record.sha256:
        ledger.forget(ledger_path, record)
        return Change(ledger.FILE, str(path), "kept", "changed after pc wrote it; left as is")
    ledger.remove_file(path)
    if path.parent.name == SKILL_DIRECTORY:
        # Only the directory pc created for the skill, and only when nothing else was put in it.
        with suppress(OSError):
            path.parent.rmdir()
    ledger.forget(ledger_path, record)
    return Change(ledger.FILE, str(path), "removed")


def _undo_mcp(record: LinkRecord, ledger_path: Path) -> Change:
    name = record.name or MCP_SERVER_NAME
    cli = next((cli for cli in MCP_CLIS.values() if cli.agent == record.agent and cli.executable == record.cli), None)
    if cli is None:
        return Change(ledger.MCP_CLI, name, "failed", "recorded by a pc that knew another agent CLI", record.cli)

    def change(result: str, detail: str = "") -> Change:
        return Change(ledger.MCP_CLI, name, result, detail, cli.executable, record.config_root)

    executable = cli.resolve()
    if executable is None:
        command = _display(cli, cli.remove_arguments(name))
        return change("failed", f"`{cli.executable}` was not found on PATH; rerun pc unlink, or run `{command}`")
    # A record without config_root predates it, so the agent is run wherever this shell points it.
    registered = cli.lookup(executable, name, record.config_root)
    if registered is None:
        ledger.forget(ledger_path, record)
        return change("gone", "already removed")
    if not ledger.same_url(registered.url, record.url):
        ledger.forget(ledger_path, record)
        where = registered.url or "a server without a URL"
        return change("kept", f"now points to {where}, not the address pc added; left as is")
    arguments = cli.remove_arguments(name)
    command = _display(cli, arguments)
    completed = ledger.run([executable, *arguments], env=cli.environment(record.config_root))
    if completed.returncode != 0:
        raise ledger.failure(command, completed)
    ledger.forget(ledger_path, record)
    return change("removed", f"ran `{command}`")


def unlink_agent(agent: str) -> Outcome:
    """Undo what the ledger records for ``agent``; anything pc did not write, or that changed since, is left alone."""

    result = Outcome("unlink", agent)
    ledger_path = paths.links_ledger_path()
    try:
        records = [record for record in ledger.load(ledger_path) if record.agent == agent]
    except LinkError as error:
        result.errors.append(str(error))
        return result
    if not records:
        result.notices.append(f"pc has not written anything for {agent}; nothing to undo")
        return result
    try:
        ledger.ensure_writable(ledger_path)
    except LinkError as error:
        result.errors.append(str(error))
        return result
    for record in records:
        try:
            change = _undo_file(record, ledger_path) if record.kind == ledger.FILE else _undo_mcp(record, ledger_path)
        except LinkError as error:
            target = (record.path if record.kind == ledger.FILE else record.name) or ""
            change = Change(
                record.kind, target, "failed", f"{error}; kept in the ledger", record.cli, record.config_root
            )
        result.changes.append(change)
    return result


def render_outcome(outcome: Outcome, command: str) -> str:
    lines = [f"# {command}"]
    lines.extend(
        f"# {change.result:<9} {change.label}" + (f": {change.detail}" if change.detail else "")
        for change in outcome.changes
    )
    lines.extend(f"# error: {error}" for error in outcome.errors)
    if outcome.ok and outcome.launch_command is not None:
        lines.extend(["", "# Start Codex with the profile:", outcome.launch_command])
    recorded = [change for change in outcome.changes if change.result in {"created", "updated", "added"}]
    if recorded:
        undo = "pc unlink --skill" if outcome.agent == SKILL_AGENT else f"pc unlink {outcome.agent}"
        lines.append(f"# Recorded in {paths.links_ledger_path()}; undo with `{undo}`.")
    lines.extend(f"# note: {notice}" for notice in outcome.notices)
    return "\n".join(lines)


def _emit(outcome: Outcome, command: str, json_output: bool) -> None:
    if json_output:
        typer.echo(json.dumps(outcome.as_dict(), indent=2))
    else:
        typer.echo(render_outcome(outcome, command))
    if not outcome.ok:
        raise typer.Exit(1)


def _fail(message: str, code: int = 1) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code)


def _usage_error(message: str) -> NoReturn:
    _fail(message, 2)


def _check_arguments(  # noqa: C901 - one line per rejected combination
    agent: Agent | None,
    *,
    prompt: bool,
    skill: bool,
    json_output: bool,
    model: str | None,
    print_key: bool,
    write: bool,
    output: Path | None,
    bearer_token_env: str | None,
) -> None:
    """Reject combinations whose meaning would be ambiguous or whose options would be silently ignored."""

    others = (agent is not None, prompt, skill, json_output, model is not None, write, output is not None)
    if print_key and (any(others) or bearer_token_env is not None):
        _usage_error("--print-key takes no other arguments")
    # `--skill --output DIR` reports what it wrote, so it may be combined with --json.
    if sum((prompt, skill, json_output and output is None)) > 1:
        _usage_error("use only one of --prompt, --skill and --json")
    if skill and agent is not None:
        _usage_error("--skill is the same for every agent; leave out AGENT")
    if output is not None and not skill:
        _usage_error("--output only goes with --skill")
    if write and (prompt or skill):
        _usage_error("--write cannot be combined with --prompt or --skill; use --skill --output DIR to write SKILL.md")
    if write and agent not in set(Agent) - {Agent.GENERIC}:
        _usage_error("--write needs an agent with its own CLI: codex, claude-code or antigravity")
    if write and agent is Agent.CODEX and model is None:
        _usage_error("--write needs --model for the Codex profile")
    if bearer_token_env is not None and not write:
        _usage_error("--bearer-token-env only applies with --write")
    if bearer_token_env is not None and not _ENV_NAME.fullmatch(bearer_token_env):
        _usage_error("--bearer-token-env needs an environment variable name such as POWERCONTEXT_CLIENT_API_TOKEN")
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
    write: Annotated[
        bool,
        typer.Option(
            "--write",
            help="Apply the settings with the agent's own `mcp add` (and, for Codex, a profile file of pc's own). "
            "Undo with `pc unlink AGENT`.",
        ),
    ] = False,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            help="With --skill: write DIR/powercontext-connect/SKILL.md instead of printing it.",
            metavar="DIR",
            show_default=False,
        ),
    ] = None,
    bearer_token_env: Annotated[
        str | None,
        typer.Option(
            "--bearer-token-env",
            help="With --write: the environment variable that holds the Core token. Only its name is stored.",
            metavar="VAR",
            show_default=False,
        ),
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
    """Connect an agent: print the standard settings. Nothing is written unless --write or --output is given."""

    _check_arguments(
        agent,
        prompt=prompt,
        skill=skill,
        json_output=json_output,
        model=model,
        print_key=print_key,
        write=write,
        output=output,
        bearer_token_env=bearer_token_env,
    )
    if print_key:
        print_access_key()

    notices: list[str] = []
    addresses = collect_addresses(notices)
    if write and agent is not None:
        outcome = write_link(WritableAgent(agent.value), addresses, model, bearer_token_env)
        outcome.notices[:0] = notices
        _emit(outcome, f"pc link {agent.value} --write", json_output)
        return
    if output is not None:
        outcome = write_skill(addresses, output)
        outcome.notices[:0] = notices
        _emit(outcome, "pc link --skill --output", json_output)
        return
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


def render_ledger(records: list[LinkRecord]) -> str:
    if not records:
        return "# pc link has not written anything on this machine."
    lines = [f"# Written by pc link and recorded in {paths.links_ledger_path()}:"]
    for record in records:
        target = record.path if record.kind == ledger.FILE else _mcp_label(record.name, record.cli, record.config_root)
        lines.append(f"#   {record.agent:<12} {target}")
    lines.append("# Undo with `pc unlink AGENT`, or `pc unlink --skill` for SKILL.md files.")
    return "\n".join(lines)


def unlink(
    agent: Annotated[
        WritableAgent | None,
        typer.Argument(help="Agent to disconnect; without one, list what pc link has written."),
    ] = None,
    skill: Annotated[
        bool, typer.Option("--skill", help="Remove the SKILL.md files written by `pc link --skill --output`.")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Print a stable JSON description.")] = False,
) -> None:
    """Undo what `pc link` wrote. Files changed since, and anything pc did not write, are left alone."""

    if skill and agent is not None:
        _usage_error("use either AGENT or --skill")
    if agent is None and not skill:
        try:
            records = ledger.load(paths.links_ledger_path())
        except LinkError as error:
            typer.echo(f"Error: {error}", err=True)
            raise typer.Exit(1) from error
        if json_output:
            report = {
                "schema_version": SCHEMA_VERSION,
                "ledger": str(paths.links_ledger_path()),
                "links": [record.as_dict() for record in records],
            }
            typer.echo(json.dumps(report, indent=2))
        else:
            typer.echo(render_ledger(records))
        return
    name = SKILL_AGENT if agent is None else agent.value
    _emit(unlink_agent(name), "pc unlink --skill" if agent is None else f"pc unlink {name}", json_output)


def register(app: typer.Typer) -> None:
    app.command("link", help="Connect an agent (prints settings; --write applies them).")(link)
    app.command("unlink", help="Undo what `pc link` wrote, and nothing else.")(unlink)


__all__ = [
    "LINKS",
    "MCP_CLIS",
    "SCHEMA_VERSION",
    "SKILL_AGENT",
    "Agent",
    "Change",
    "Outcome",
    "WritableAgent",
    "collect_addresses",
    "link",
    "link_report",
    "print_access_key",
    "register",
    "render_agent",
    "render_ledger",
    "render_outcome",
    "render_overview",
    "render_prompt",
    "render_skill",
    "unlink",
    "unlink_agent",
    "write_link",
    "write_skill",
]
