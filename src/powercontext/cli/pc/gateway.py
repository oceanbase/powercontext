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

# ruff: noqa: TRY003 - keep actionable input errors beside their validation.

"""``pc gateway``: point the Gateway at an AI API, and optionally let Core use the same API.

The Gateway gets the full Chat Completions and Responses endpoints and the bare key. When the API is shared, Core
gets only its three Generation settings; Embedding and Rerank stay exactly as they were, because vectors already
written cannot follow a model change. Core is never touched when PowerContext Desktop manages it, and never moved
onto a configuration whose Processing declaration its existing database would refuse at startup.

Exit codes: ``0`` when everything that was asked for is saved, ``1`` when the Gateway settings were saved but the
Core part was refused or could not be applied, or when the API rejected the key and nothing was saved, and ``2``
when nothing was written because the input or the existing files cannot be used (or another ``pc`` command changed
the settings while this one ran, or an unexpected error stopped the command first).
API keys never appear in output, JSON, or error messages.
"""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
import shlex
import sqlite3
import sys
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from email.message import Message
from enum import IntEnum, StrEnum
from http.client import HTTPException
from pathlib import Path
from typing import IO, TYPE_CHECKING, Annotated, NoReturn, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import BaseHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener

import click
import typer
from typing_extensions import override

from powercontext.cli.pc import endpoints, gateway_service, paths, profiles
from powercontext.env_file import parse_environment
from powercontext.transport import is_loopback_host

if TYPE_CHECKING:
    from powercontext.service.adapters import NativeServiceAdapter
    from powercontext.service.controller import ServiceController
    from powercontext.service.model import ServiceDefinition

SCHEMA_VERSION = 1
GENERATION_MODEL_ENV = "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL"
GENERATION_BASE_URL_ENV = "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL"
GENERATION_HEADERS_ENV = "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS"
GENERATION_ADAPTER = "openai-chat"
GENERATION_PREFIX = "POWERCONTEXT_SERVER_INFERENCE_GENERATION_"
INFERENCE_ENV = "POWERCONTEXT_SERVER_INFERENCE"
UPSTREAM_CHAT_ENV = "PC_GATEWAY_UPSTREAM_URL_CHAT"
UPSTREAM_RESPONSES_ENV = "PC_GATEWAY_UPSTREAM_URL_RESPONSES"
UPSTREAM_KEY_ENV = "PC_GATEWAY_UPSTREAM_API_KEY"
UPSTREAM_PROXY_ENV = "PC_GATEWAY_UPSTREAM_PROXY"
ACCESS_KEY_ENV = "PC_GATEWAY_API_KEY"
CHECK_TIMEOUT = 5.0
# The spellings the SQLite driver accepts for its `uri` connect argument.
_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "t", "y"})
_CHAT_PATH = "/chat/completions"
_RESPONSES_PATH = "/responses"
# Per-endpoint keys take precedence over the shared one in the Gateway; each is sent only to its own endpoint.
_ROUTE_KEYS = {
    "PC_GATEWAY_UPSTREAM_API_KEY_CHAT": UPSTREAM_CHAT_ENV,
    "PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES": UPSTREAM_RESPONSES_ENV,
}
_OVERRIDING_KEYS = tuple(_ROUTE_KEYS)
_DESKTOP_PROGRAMS = ("PowerContextManaged", "programs")
_ANTHROPIC_DOMAIN = "anthropic.com"
_HISTORY_WARNING = (
    "warning: a key passed with --api-key stays in your shell history and process list; "
    "prefer --api-key - (read from stdin) or --api-key-env VAR"
)
_EXAMPLE = (
    "example: printf '%s' \"$KEY\" | pc gateway --base-url https://api.openai.com/v1 --api-key - "
    "--model gpt-4o-mini --share-with-core"
)
_MIGRATION_GUIDANCE = (
    "the Processing declaration stored in this Core database differs from the one the new AI model needs "
    "(for example, it was initialized without a model or with another provider), so Core would refuse to start; "
    "switch it first with the offline Processing switch (`powercontext server processing-migrate`, see "
    "https://powercontext.oceanbase.io/en/docs/operate/artifact-processing-migration/); Core settings were not changed"
)


class ExitCode(IntEnum):
    OK = 0
    PARTIAL = 1
    USAGE = 2


class CoreOwner(StrEnum):
    NONE = "none"
    CLI = "cli"
    DESKTOP = "desktop"
    CONFLICT = "conflict"


class CoreOutcome(StrEnum):
    NOT_SHARED = "not_shared"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    REFUSED_DESKTOP = "refused_desktop"
    REFUSED_CONFLICT = "refused_conflict"
    MIGRATION_REQUIRED = "migration_required"
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"


class ServiceAction(StrEnum):
    RESTARTED = "restarted"
    SWITCHED = "switched"
    PENDING_RESTART = "pending_restart"
    NOT_REGISTERED = "not_registered"
    UNCHANGED = "unchanged"


class StorageState(StrEnum):
    NEW = "new"
    MATCHES = "matches"
    MIGRATION_REQUIRED = "migration_required"
    UNCHECKED = "unchecked"


class UsageError(Exception):
    """Input that cannot be used; raised before anything is written."""


class KeyRejectedError(UsageError):
    """The API refused the key during the check; nothing is written and the exit code is 1."""


@dataclass(frozen=True)
class CoreService:
    owner: CoreOwner
    running: bool = False
    definition: ServiceDefinition | None = None
    detail: str | None = None


@dataclass(frozen=True)
class CheckResult:
    status: str
    models: tuple[str, ...] | None = None
    detail: str | None = None
    http_status: int | None = None

    @property
    def rejected(self) -> bool:
        return self.http_status in {401, 403}

    def as_json(self) -> dict[str, object]:
        return {
            "status": self.status,
            "model_count": len(self.models) if self.models is not None else None,
            "detail": self.detail,
        }


@dataclass
class CoreResult:
    shared: bool
    outcome: CoreOutcome
    env_file: Path | None = None
    model: str | None = None
    service: ServiceAction | None = None
    detail: str | None = None

    def as_json(self) -> dict[str, object]:
        return {
            "shared": self.shared,
            "outcome": self.outcome.value,
            "env_file": str(self.env_file) if self.env_file is not None else None,
            "model": self.model,
            "service": self.service.value if self.service is not None else None,
            "detail": self.detail,
        }


@dataclass
class GatewayResult:
    base_url: str
    env_file: Path
    changed: bool
    listen: str | None
    access_key_generated: bool

    def as_json(self) -> dict[str, object]:
        return {
            "upstream": endpoints.display_url(self.base_url),
            "chat_url": self.base_url + _CHAT_PATH,
            "responses_url": self.base_url + _RESPONSES_PATH,
            "env_file": str(self.env_file),
            "changed": self.changed,
            "listen": self.listen,
            "access_key_generated": self.access_key_generated,
        }


@dataclass
class Result:
    gateway: GatewayResult
    check: CheckResult
    core: CoreResult
    notices: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> ExitCode:
        failed = {
            CoreOutcome.REFUSED_DESKTOP,
            CoreOutcome.REFUSED_CONFLICT,
            CoreOutcome.MIGRATION_REQUIRED,
            CoreOutcome.ROLLED_BACK,
            CoreOutcome.FAILED,
        }
        return ExitCode.PARTIAL if self.core.shared and self.core.outcome in failed else ExitCode.OK

    def as_json(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": self.exit_code is ExitCode.OK,
            "gateway": self.gateway.as_json(),
            "check": self.check.as_json(),
            "core": self.core.as_json(),
            "notices": list(self.notices),
        }


@dataclass
class _Options:
    baseurl: str | None
    apikey: str | None
    apikey_env: str | None
    model: str | None
    share: bool | None
    listen: str | None
    check: bool
    restart: bool | None
    json_output: bool
    interactive: bool


class _Redactor:
    """Remove every secret this run handles from text before it is shown."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def add(self, value: str | None) -> None:
        if value:
            self._secrets.add(value)

    def __call__(self, text: str) -> str:
        for value in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(value, "***")
        return text


def _redact_values(value: object, redact: Callable[[str], str]) -> object:
    """Redact every string inside a JSON-ready value, so field names and literals stay valid JSON."""

    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {name: _redact_values(item, redact) for name, item in value.items()}
    if isinstance(value, list | tuple):
        return [_redact_values(item, redact) for item in value]
    return value


def normalize_base_url(url: str) -> str:
    """Return the API base URL for a pasted base or endpoint URL, or raise :class:`UsageError`.

    >>> normalize_base_url(" https://api.example.com/v1/chat/completions/ ")
    'https://api.example.com/v1'
    >>> normalize_base_url("https://api.example.com/v1/responses")
    'https://api.example.com/v1'
    """

    candidate = url.strip()
    if not candidate or not candidate.isprintable() or any(character.isspace() for character in candidate):
        raise UsageError("the base URL must be a single http(s) URL without spaces")
    try:
        parts = urlsplit(candidate)
        host = parts.hostname
        port = parts.port
    except ValueError as error:
        raise UsageError("the base URL is not a valid URL") from error
    if parts.scheme not in {"http", "https"} or not host or port == 0:
        raise UsageError("the base URL must start with http:// or https:// and name a host")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise UsageError("the base URL must not contain a user name or password; pass the key with --api-key")
    if parts.query or parts.fragment or "?" in candidate or "#" in candidate:
        raise UsageError("the base URL must not contain a query string or fragment")
    path = parts.path.rstrip("/")
    for suffix in (_CHAT_PATH, _RESPONSES_PATH):
        if path.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _reject_anthropic(base_url: str) -> None:
    host = (urlsplit(base_url).hostname or "").lower().rstrip(".")
    if host == _ANTHROPIC_DOMAIN or host.endswith(f".{_ANTHROPIC_DOMAIN}"):
        raise UsageError(
            "the Gateway only supports OpenAI-compatible Chat Completions / Responses upstreams; "
            "Anthropic's Messages API cannot be used here"
        )


def _saved_base_url(gateway_values: Mapping[str, str], name: str = UPSTREAM_CHAT_ENV) -> str | None:
    saved = gateway_values.get(name)
    if not saved:
        return None
    try:
        return normalize_base_url(saved)
    except UsageError:
        return None


def _validate_key(key: str) -> str:
    if not key or not key.isprintable() or any(character.isspace() for character in key):
        raise UsageError("the API key must be non-empty and contain no spaces or control characters")
    return key


def _validate_model(model: str) -> str:
    model = model.strip()
    if not model or not model.isprintable() or any(character.isspace() for character in model):
        raise UsageError("the model name must be non-empty and contain no spaces")
    return model


def _loopback(listen: str) -> bool:
    host = urlsplit(f"//{listen.strip()}").hostname or ""
    address = ipaddress.ip_address(host)
    if address.version == 6:
        return address == ipaddress.IPv6Address("::1")
    return address in ipaddress.IPv4Network("127.0.0.0/8")


def _interactive() -> bool:
    return sys.stdin.isatty()


def _typed_in_terminal() -> bool:
    return sys.stdin.isatty() or sys.stderr.isatty()


class _NoRedirect(HTTPRedirectHandler):
    """Refuse redirects: urllib would carry the Authorization header to whatever host they name."""

    @override
    def redirect_request(
        self, req: Request, fp: IO[bytes], code: int, msg: str, headers: Message, newurl: str
    ) -> Request | None:
        return None


def _check_upstream(base_url: str, key: str, proxy: str | None) -> CheckResult:
    """``GET <base>/models`` once, following the Gateway's own proxy setting and never following redirects."""

    handlers: list[BaseHandler] = [_NoRedirect()]
    if proxy == "direct":
        handlers.append(ProxyHandler({}))
    elif proxy:
        handlers.append(ProxyHandler({"http": proxy, "https": proxy}))
    request = Request(  # noqa: S310 - the scheme was validated as http(s).
        f"{base_url}/models",
        headers={"Accept": "application/json", "Authorization": f"Bearer {key}", "User-Agent": "powercontext-pc"},
    )
    try:
        with build_opener(*handlers).open(request, timeout=CHECK_TIMEOUT) as response:
            payload = json.load(response)
    except HTTPError as error:
        error.close()
        reason = {401: "the key was rejected", 403: "the key is not allowed to list models"}.get(error.code)
        return CheckResult(
            "failed", detail=f"HTTP {error.code}" + (f": {reason}" if reason else ""), http_status=error.code
        )
    except (OSError, URLError) as error:
        return CheckResult("failed", detail=f"cannot reach the API ({type(error).__name__})")
    except HTTPException as error:
        return CheckResult("failed", detail=f"the API broke off its /models answer ({type(error).__name__})")
    except ValueError:
        return CheckResult("failed", detail="the API did not answer /models with JSON")
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return CheckResult("failed", detail="the API answered /models without a model list")
    models = tuple(item["id"] for item in data if isinstance(item, dict) and isinstance(item.get("id"), str))
    return CheckResult("ok", models=models)


def _desktop_managed(definition: ServiceDefinition) -> bool:
    if definition.isolated_runtime:
        return True
    parts = Path(definition.python_executable).parts
    width = len(_DESKTOP_PROGRAMS)
    return any(parts[index : index + width] == _DESKTOP_PROGRAMS for index in range(len(parts)))


def _service_adapter() -> NativeServiceAdapter:
    from powercontext.service.adapters import native_service_adapter

    return native_service_adapter()


def _service_controller(adapter: NativeServiceAdapter | None = None) -> ServiceController:
    from powercontext.service.controller import ServiceController

    return ServiceController(_service_adapter() if adapter is None else adapter)


def _inspect_core() -> CoreService:
    """Find out who manages Core here, using only the read-only service interfaces."""

    try:
        from powercontext.service.model import ManagerOwnershipState, ManagerState, RegistrationState, SupportState
    except ImportError:
        return CoreService(CoreOwner.NONE)
    try:
        adapter = _service_adapter()
        status = _service_controller(adapter).status()
        if status.support is SupportState.UNSUPPORTED or status.registration is RegistrationState.NOT_INSTALLED:
            return CoreService(CoreOwner.NONE)
        definition = adapter.inspect().definition
    except ImportError:
        return CoreService(CoreOwner.NONE)
    except Exception as error:  # A broken service manager means Core must not be touched.
        return CoreService(CoreOwner.CONFLICT, detail=f"cannot inspect the Core service: {type(error).__name__}")
    if status.registration is not RegistrationState.INSTALLED or definition is None:
        return CoreService(CoreOwner.CONFLICT, detail="the Core service registration cannot be trusted")
    if _desktop_managed(definition):
        return CoreService(CoreOwner.DESKTOP, definition=definition)
    if status.manager_ownership in {ManagerOwnershipState.FOREIGN, ManagerOwnershipState.UNKNOWN}:
        return CoreService(CoreOwner.CONFLICT, definition=definition, detail="the Core service is not owned by pc")
    return CoreService(CoreOwner.CLI, running=status.manager is ManagerState.ACTIVE, definition=definition)


def _storage_state(values: Mapping[str, str], data_dir: Path | None) -> tuple[StorageState, str | None]:
    """Read, without writing, whether Core's SQLite database would accept the new settings at startup.

    Core compares the Processing declaration stored in the database with the one its settings produce, field by
    field and ignoring ``legacy_automatic_bindings``, and refuses to start on any difference. The capabilities in
    that declaration depend on the Generation provider, so a database initialized with another provider (or with no
    model at all) needs the offline Processing switch first. Raises :class:`UsageError` when the new Core settings
    would not load at all.
    """

    try:
        from sqlalchemy.engine import make_url

        from powercontext.builtin.persistence.sqlite.profile import SQLiteConfig
        from powercontext.builtin.runtime.config import BuiltinConfig
        from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
        from powercontext.server.configuration import ServerConfigurationError, server_settings_context
    except ImportError:
        return StorageState.UNCHECKED, "the Server is not installed here, so the Core database was not checked"
    try:
        with server_settings_context(environment=values, data_dir=data_dir) as settings:
            database = settings.database
            expected = canonical_processing_manifest(
                BuiltinConfig(
                    code=settings.code,
                    runtime=settings.runtime,
                    database=settings.database,
                    inference=settings.inference,
                    handoff_report=settings.handoff_report,
                    external_skills=settings.external_skills,
                    system_prompts=settings.system_prompts,
                )
            )
    except (ServerConfigurationError, ValueError) as error:
        raise UsageError(f"the new Core settings would not load: {error}") from error
    if database.kind != "sqlite":
        return StorageState.UNCHECKED, (
            f"the {database.kind} database was not checked; if Core then refuses to start, "
            "run `powercontext server processing-migrate`"
        )
    if not isinstance(database, SQLiteConfig) or not database.is_persistent:
        return StorageState.NEW, None
    url = make_url(database.url)
    if str(url.query.get("uri", "false")).lower() in _TRUE_VALUES:
        return StorageState.UNCHECKED, (
            "the Core database is named by a SQLite URI filename, so it was not checked; if Core then refuses to "
            "start, run `powercontext server processing-migrate`"
        )
    return _compare_stored_manifest(Path(url.database or ""), expected)


def _compare_stored_manifest(path: Path, expected: Mapping[str, object]) -> tuple[StorageState, str | None]:
    """Compare the Processing declaration stored in the SQLite file at ``path`` with ``expected``."""

    if not path.is_file():
        return StorageState.NEW, None
    try:
        stored = _stored_manifest(path)
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return StorageState.UNCHECKED, "the Core database could not be read, so it was not checked"
    if stored is None:
        return StorageState.NEW, None
    if not isinstance(stored, dict):
        return StorageState.UNCHECKED, "the Core database has an unrecognized processing declaration"
    if _deployment_manifest(cast("dict[str, object]", stored)) != _deployment_manifest(expected):
        return StorageState.MIGRATION_REQUIRED, None
    return StorageState.MATCHES, None


def _stored_manifest(path: Path) -> object:
    """The Processing declaration a SQLite database holds, or ``None`` when it has none yet; opened read-only."""

    with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=0.25)) as connection:
        connection.execute("PRAGMA query_only=ON")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "pc_artifact_processing_schema" not in tables:
            return None
        row = connection.execute(
            "SELECT config_manifest FROM pc_artifact_processing_schema WHERE singleton=1"
        ).fetchone()
    return json.loads(row[0]) if row is not None else None


def _deployment_manifest(manifest: Mapping[str, object]) -> str:
    """The part of a Processing declaration Core compares at startup."""

    value = {name: item for name, item in manifest.items() if name != "legacy_automatic_bindings"}
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _prompt(text: str, *, default: str | None = None, hide_input: bool = False) -> str:
    value = typer.prompt(text, default=default, hide_input=hide_input, show_default=not hide_input and bool(default))
    return str(value)


def _explicit_key(options: _Options) -> str | None:
    if options.apikey is not None and options.apikey_env is not None:
        raise UsageError("use only one of --api-key and --api-key-env")
    if options.apikey == "-":
        return _validate_key(sys.stdin.read().strip())
    if options.apikey is not None:
        if _typed_in_terminal():
            typer.echo(_HISTORY_WARNING, err=True)
        return _validate_key(options.apikey)
    if options.apikey_env is not None:
        value = os.environ.get(options.apikey_env)
        if value is None:
            raise UsageError(f"the environment variable {options.apikey_env} is not set")
        return _validate_key(value.strip())
    return None


def _prompt_key(reusable: str | None) -> str:
    hint = " (hidden, Enter keeps the saved key)" if reusable else " (hidden)"
    while True:
        value = _prompt(f"API key{hint}", default="" if reusable else None, hide_input=True).strip()
        if not value and reusable:
            return reusable
        try:
            return _validate_key(value)
        except UsageError as error:
            typer.echo(str(error), err=True)


def _resolve_key(options: _Options, base_url: str, saved_base: str | None, saved_key: str | None) -> str:
    explicit = _explicit_key(options)
    if explicit is not None:
        return explicit
    # A saved key is only ever sent back to the API it was saved for.
    reusable = saved_key if saved_key and saved_base == base_url else None
    if options.interactive:
        return _prompt_key(reusable)
    if reusable:
        return reusable
    raise UsageError("pass the API key with --api-key -, --api-key-env VAR or --api-key KEY")


@dataclass
class _CorePlan:
    source: Path | None
    content: str
    current: str
    model: str
    data_dir: Path | None
    version: str | None


def _plan_core(service: CoreService, base_url: str, key: str, model: str, notices: list[str]) -> _CorePlan | CoreResult:
    """Decide whether Core may take the shared settings, before anything is written."""

    adapter_model = f"{GENERATION_ADAPTER}:{model}"
    if service.owner is CoreOwner.DESKTOP:
        return CoreResult(
            True,
            CoreOutcome.REFUSED_DESKTOP,
            model=adapter_model,
            detail="Core is managed by PowerContext Desktop; change its AI model in Desktop",
        )
    if service.owner is CoreOwner.CONFLICT:
        return CoreResult(
            True,
            CoreOutcome.REFUSED_CONFLICT,
            model=adapter_model,
            detail=f"{service.detail or 'the Core service is not managed by pc'}; Core settings were not changed",
        )
    registered = service.definition.env_file if service.definition is not None else None
    source = Path(registered.path) if registered is not None else None
    # Read before the profile, so a change made by another pc in between is refused at commit.
    version = profiles.current_version("core")
    current = profiles.load_profile("core", source)
    # The Server merges this JSON with the flat Generation settings, so its headers would survive a replacement.
    if any(name.upper() == INFERENCE_ENV for name in current.values):
        return CoreResult(
            True,
            CoreOutcome.REFUSED_CONFLICT,
            model=adapter_model,
            detail=(
                f"the Core settings set {INFERENCE_ENV} as JSON, which pc cannot replace safely; move its "
                f"Generation fields to {GENERATION_PREFIX}* settings and run this command again"
            ),
        )
    content = profiles.update_document(
        current.content,
        {
            GENERATION_MODEL_ENV: adapter_model,
            GENERATION_BASE_URL_ENV: base_url,
            GENERATION_HEADERS_ENV: json.dumps({"Authorization": f"Bearer {key}"}, separators=(",", ":")),
        },
        {"pc-config-version": profiles.CONFIG_VERSION, "pc-shared-from": "gateway"},
    )
    notices.extend(_leftover_generation_settings(current.values))
    data_dir = Path(service.definition.data_dir) if service.definition is not None else None
    storage, detail = _storage_state(parse_environment(content, source="core profile"), data_dir)
    if detail is not None:
        notices.append(detail)
    if storage is StorageState.MIGRATION_REQUIRED:
        return CoreResult(True, CoreOutcome.MIGRATION_REQUIRED, model=adapter_model, detail=_MIGRATION_GUIDANCE)
    return _CorePlan(current.source, content, current.content, adapter_model, data_dir, version)


def _leftover_generation_settings(values: Mapping[str, str]) -> list[str]:
    """Name Generation settings kept from another provider, whose options may not suit the new one."""

    previous = values.get(GENERATION_MODEL_ENV, "").split(":", 1)[0]
    if previous == GENERATION_ADAPTER:
        return []
    managed = {GENERATION_MODEL_ENV, GENERATION_BASE_URL_ENV, GENERATION_HEADERS_ENV}
    kept = sorted(name for name in values if name.startswith(GENERATION_PREFIX) and name not in managed)
    origin = f"the previous {previous} model" if previous else "an earlier configuration"
    return [
        f"{name} was kept from {origin}; check that its options suit {GENERATION_ADAPTER} before Core starts"
        for name in kept
    ]


def _apply_core(
    plan: _CorePlan,
    service: CoreService,
    options: _Options,
    redact: _Redactor,
    notices: list[str],
) -> CoreResult:
    previous_active = paths.active_revision("core")
    registered = service.definition.env_file if service.definition is not None else None
    registered_path = Path(registered.path) if registered is not None else None
    try:
        # The revision Core still runs is kept until it is switched away from.
        revision = profiles.commit("core", plan.content, keep=(registered_path,), expected=plan.version)
    except profiles.ProfileError as error:
        return CoreResult(True, CoreOutcome.FAILED, model=plan.model, detail=redact(str(error)))
    result = CoreResult(True, CoreOutcome.UPDATED, env_file=revision, model=plan.model)
    if plan.content == plan.current and plan.source == revision:
        result.outcome = CoreOutcome.UNCHANGED
    if service.owner is not CoreOwner.CLI or service.definition is None:
        result.service = ServiceAction.NOT_REGISTERED
        result.detail = "Core is not set up yet; run `pc up` to start it with these settings"
        notices.extend(_moved_source_notice(plan.source, revision, pending=False))
        return result
    if registered_path == revision:
        result.service = ServiceAction.UNCHANGED
        return result
    restart = options.restart
    if service.running and restart is None:
        restart = options.interactive and typer.confirm("Restart Core now to use the new settings?", default=True)
    if service.running and not restart:
        result.service = ServiceAction.PENDING_RESTART
        result.detail = (
            "Core keeps its previous settings until it is switched; run "
            f"`pc gateway --share-with-core --model {shlex.quote(plan.model.split(':', 1)[1])} --restart`"
        )
        notices.extend(_moved_source_notice(plan.source, revision, pending=True))
        return result
    # After a failed switch the active revision must again be the one Core runs.
    if registered_path is not None and registered_path.parent == paths.revisions_dir():
        previous: Path | None = registered_path
    else:
        previous = previous_active if previous_active != revision else None
    _switch_if_still_active(result, revision, service.definition, running=service.running, previous=previous)
    if result.service in {ServiceAction.RESTARTED, ServiceAction.SWITCHED}:
        notices.extend(_moved_source_notice(plan.source, revision, pending=False))
    result.detail = redact(result.detail) if result.detail else None
    return result


def _moved_source_notice(source: Path | None, revision: Path, *, pending: bool) -> list[str]:
    """Say so when settings were copied out of a file that ``pc`` does not manage, which then stops applying."""

    if source is None or source.parent == paths.revisions_dir():
        return []
    when = "once Core is switched, it" if pending else "Core now"
    return [
        f"the Core settings from {source} were copied into {revision}; {when} reads the new file, "
        f"so later edits to {source} no longer apply"
    ]


def _registered_env_path() -> Path | None:
    """The environment file the Core registration names right now, read without changing anything."""

    try:
        definition = _service_adapter().inspect().definition
    except Exception:
        return None
    env_file = definition.env_file if definition is not None else None
    return Path(env_file.path) if env_file is not None else None


def _switch_if_still_active(
    result: CoreResult, revision: Path, definition: ServiceDefinition, *, running: bool, previous: Path | None
) -> None:
    """Switch Core to ``revision`` unless another ``pc`` has made newer Core settings active since it was saved."""

    from powercontext.service.model import ServiceError

    controller = _service_controller()
    try:
        # The Core service lock first, then the settings lock: every pc command that changes both takes them in
        # this order. Neither is held while the user is asked to restart, so the active revision is checked again.
        with controller.mutation(), profiles.state_lock():
            if paths.active_revision("core") != revision:
                result.outcome = CoreOutcome.FAILED
                result.detail = (
                    "another pc command saved newer Core settings while this one waited; Core was not switched to these"
                )
                return
            _switch_service(result, revision, definition, running=running, previous=previous, controller=controller)
    except (ServiceError, profiles.ProfileError) as error:
        result.outcome = CoreOutcome.FAILED
        result.detail = f"Core was not switched to the new settings: {error}"


def _switch_service(
    result: CoreResult,
    revision: Path,
    definition: ServiceDefinition,
    *,
    running: bool,
    previous: Path | None,
    controller: ServiceController,
) -> None:
    """Move the registered Core to ``revision``; a failed start puts the previous revision back."""

    from powercontext.service.controller import ServiceRollbackError
    from powercontext.service.model import ServiceError

    try:
        controller.configure(
            env_file=revision,
            start_on_login=definition.start_on_login,
            restart=running,
            rollback_on_start_failure=True,
        )
    except ServiceRollbackError as error:
        if error.restored:
            _activate_quietly(previous, result)
            result.outcome = CoreOutcome.ROLLED_BACK
            result.detail = f"Core did not start with the new settings and was restored: {error}"
        else:
            result.outcome = CoreOutcome.FAILED
            result.detail = (
                f"Core did not start with the new settings and could not be restored: {error}; "
                "run `powercontext service status`"
            )
        return
    except ServiceError as error:
        result.outcome = CoreOutcome.FAILED
        if running and _registered_env_path() == revision:
            # Without a previous environment file the controller cannot roll back: Core stays on the new
            # revision, stopped, so the active revision stays the new one too.
            result.service = ServiceAction.SWITCHED
            result.detail = (
                f"Core was switched to the new settings but did not start: {error}; "
                "check its logs, then run `powercontext service start`"
            )
            return
        _activate_quietly(previous, result)
        result.detail = f"Core could not be switched to the new settings: {error}"
        return
    result.service = ServiceAction.RESTARTED if running else ServiceAction.SWITCHED
    if not running:
        result.detail = "Core is stopped; it uses the new settings when it starts"


def _activate_quietly(previous: Path | None, result: CoreResult) -> None:
    try:
        profiles.activate("core", previous)
    except profiles.ProfileError as error:
        result.outcome = CoreOutcome.FAILED
        result.detail = (
            f"{result.detail or 'Core was not switched'}; {paths.state_path()} still names the new Core settings "
            f"({error})"
        )


def _gateway_updates(
    options: _Options,
    gateway_values: Mapping[str, str],
    base_url: str,
    key: str,
    redact: _Redactor,
    notices: list[str],
    core_url: str,
) -> tuple[dict[str, str | None], str | None, bool]:
    updates: dict[str, str | None] = {
        UPSTREAM_CHAT_ENV: base_url + _CHAT_PATH,
        UPSTREAM_RESPONSES_ENV: base_url + _RESPONSES_PATH,
        UPSTREAM_KEY_ENV: key,
    }
    # The Gateway prefers per-endpoint keys over the shared one; each belongs to the API its own endpoint named.
    for name, url_name in _ROUTE_KEYS.items():
        if not gateway_values.get(name):
            continue
        if base_url != _saved_base_url(gateway_values, url_name):
            updates[name] = None
            notices.append(f"removed {name}: it was set for the previous API and would be sent to {base_url}")
        else:
            notices.append(f"{name} in the Gateway settings overrides the key saved here")
    listen = gateway_values.get(endpoints.GATEWAY_LISTEN_ENV)
    if options.listen is not None:
        listen = options.listen.strip()
        _check_listen(
            listen, core_url, unchanged=listen == gateway_values.get(endpoints.GATEWAY_LISTEN_ENV), notices=notices
        )
        updates[endpoints.GATEWAY_LISTEN_ENV] = listen
    generated = False
    exposed = listen is not None and endpoints.listen_url(listen) is not None and not _loopback(listen)
    if exposed and not gateway_values.get(ACCESS_KEY_ENV):
        access_key = secrets.token_urlsafe(32)
        redact.add(access_key)
        updates[ACCESS_KEY_ENV] = access_key
        generated = True
    return updates, listen, generated


def _check_listen(listen: str, core_url: str, *, unchanged: bool, notices: list[str]) -> None:
    """Refuse Core's own address and warn about a port another program already uses."""

    url = endpoints.listen_url(listen)
    if url is None:
        raise UsageError("--listen must be an IP address and port, such as 127.0.0.1:8787")
    if endpoints.same_origin(url, core_url):
        raise UsageError(f"--listen {listen} is Core's own address ({core_url}); choose another port, such as 8787")
    if unchanged:
        return
    from powercontext.cli.pc.status import GatewayState, probe_gateway

    state, _model_ready, detail = probe_gateway(url)
    if state is GatewayState.CONFLICT:
        notices.append(
            f"another program already listens on {url} ({detail}); the Gateway cannot start there until it stops"
        )


def _checked_base_url(raw: str) -> str:
    base_url = normalize_base_url(raw)
    _reject_anthropic(base_url)
    return base_url


def _resolve_base_url(options: _Options, saved_base: str | None) -> str:
    if options.baseurl is not None or not options.interactive:
        raw = options.baseurl or saved_base
        if raw is None:
            raise UsageError("pass the AI API base URL with --base-url")
        return _checked_base_url(raw)
    while True:
        raw = _prompt("AI API base URL (OpenAI-compatible, e.g. https://api.openai.com/v1)", default=saved_base)
        try:
            return _checked_base_url(raw)
        except UsageError as error:
            typer.echo(f"{error}; try again", err=True)


def _require_options(options: _Options, saved_base: str | None, saved_key: str | None, saved_model: str | None) -> None:
    """Without a terminal, name every missing option at once, with one command line that works."""

    missing = []
    if options.baseurl is None and saved_base is None:
        missing.append("--base-url")
    if options.apikey is None and options.apikey_env is None:
        try:
            same_api = options.baseurl is None or normalize_base_url(options.baseurl) == saved_base
        except UsageError:
            same_api = True  # The URL itself is reported next.
        if not (saved_key and same_api):
            missing.append("--api-key")
    if options.share is None:
        missing.append("--share-with-core/--no-share-with-core")
    elif options.share and options.model is None and saved_model is None:
        missing.append("--model")
    if missing:
        listed = missing[0] if len(missing) == 1 else f"{', '.join(missing[:-1])} and {missing[-1]}"
        raise UsageError(f"missing {listed}\n{_EXAMPLE}")


def _run_check(
    options: _Options, base_url: str, key: str, gateway_values: Mapping[str, str], redact: _Redactor
) -> tuple[str, CheckResult]:
    """List the API's models; a rejected key is asked again in a terminal and refused without one."""

    if not options.check:
        return key, CheckResult("skipped")
    proxy = os.environ.get(UPSTREAM_PROXY_ENV) or gateway_values.get(UPSTREAM_PROXY_ENV)
    while True:
        check = _check_upstream(base_url, key, proxy)
        if options.interactive:
            typer.echo(f"Checking {base_url}/models ... " + _check_text(check))
        if not check.rejected:
            return key, check
        if not options.interactive:
            raise KeyRejectedError(
                f"the API rejected the key ({check.detail}); nothing was saved. "
                "Check the key, or pass --no-check to save it without checking"
            )
        if not typer.confirm("The API rejected this key. Enter it again?", default=True):
            return key, check
        key = _prompt_key(None)
        redact.add(key)


def _resolve_sharing(
    options: _Options, service: CoreService, check: CheckResult, saved_model: str | None
) -> tuple[bool, str | None]:
    share = options.share
    if share is None:
        if not options.interactive:
            raise UsageError("choose --share-with-core or --no-share-with-core")
        if service.owner is CoreOwner.DESKTOP:
            typer.echo("Core is managed by PowerContext Desktop; set its AI model in Desktop.")
            share = False
        else:
            share = typer.confirm(
                "Also let PowerContext Core use this AI API for its own memory processing?", default=True
            )
    model = options.model
    if model is None and options.interactive:
        default = saved_model or (check.models[0] if check.models else None)
        if share:
            model = _prompt("Default model (agents use it, and Core for memory processing)", default=default)
        else:
            model = _prompt("Default model for agents (Enter to skip)", default=default or "").strip() or None
    if model is None:
        model = saved_model
    if share and model is None:
        raise UsageError("--share-with-core needs --model NAME (the model Core uses for memory processing)")
    return share, _validate_model(model) if model is not None else None


def _load_gateway_profile(options: _Options) -> tuple[profiles.Profile, str | None]:
    """Read the current Gateway profile; a damaged one is rebuilt only when this run supplies everything."""

    try:
        return profiles.load_profile("gateway"), None
    except profiles.ProfileDamagedError as error:
        rebuild = options.interactive or (
            options.baseurl is not None and (options.apikey is not None or options.apikey_env is not None)
        )
        if not rebuild:
            backup = paths.newest_backup("gateway", exclude=error.path)
            raise UsageError(
                f"cannot read the current Gateway settings: {error}. Either run the command again with --base-url "
                f"and --api-key - (or --api-key-env VAR) to rebuild them, or repair {error.path} by hand"
                + (f"; the newest other backup is {backup}" if backup is not None else "")
            ) from error
        notice = f"the current Gateway settings could not be read ({error}); they were rebuilt from this command"
        return profiles.Profile("gateway", None, "", {}), notice


@dataclass
class _Progress:
    """Whether a profile was written yet, which decides between exit codes 1 and 2 on an error."""

    written: bool = False


def _run(options: _Options, redact: _Redactor, progress: _Progress) -> Result:  # noqa: C901 - one linear flow.
    notices: list[str] = []
    # Read before the profile, so a change made by another pc in between is refused at commit.
    gateway_version = profiles.current_version("gateway")
    gateway_profile, damage = _load_gateway_profile(options)
    if damage is not None:
        notices.append(damage)
    gateway_values = gateway_profile.values
    saved_metadata = profiles.managed_metadata(gateway_profile.content)
    saved_model = saved_metadata.get("pc-default-model")
    saved_key = gateway_values.get(UPSTREAM_KEY_ENV)
    for name in (UPSTREAM_KEY_ENV, ACCESS_KEY_ENV, *_OVERRIDING_KEYS):
        redact.add(gateway_values.get(name))
    saved_base = _saved_base_url(gateway_values)
    if not options.interactive:
        _require_options(options, saved_base, saved_key, saved_model)

    base_url = _resolve_base_url(options, saved_base)
    key = _resolve_key(options, base_url, saved_base, saved_key)
    redact.add(key)
    if urlsplit(base_url).scheme == "http" and not is_loopback_host(urlsplit(base_url).hostname):
        notices.append("the API is reached over plain http, so the key travels unencrypted")
    key, check = _run_check(options, base_url, key, gateway_values, redact)
    if check.rejected:
        notices.append(f"the API rejected the key ({check.detail}); it was saved because you chose to keep it")
    elif check.status == "failed":
        notices.append(f"could not list models at {base_url}/models: {check.detail}; settings were saved anyway")
    service = _inspect_core()
    core_url = service.definition.endpoint if service.definition is not None else endpoints.DEFAULT_CORE_ENDPOINT
    updates, listen, generated = _gateway_updates(options, gateway_values, base_url, key, redact, notices, core_url)

    share, model = _resolve_sharing(options, service, check, saved_model)
    if model is not None and check.models and model not in check.models:
        notices.append(f"the API did not list a model named {model}; check the name if requests fail")
    # Everything that could refuse the Core part is decided here, before either profile is written.
    plan = _plan_core(service, base_url, key, model, notices) if share and model is not None else None

    metadata = {
        **saved_metadata,
        "pc-config-version": profiles.CONFIG_VERSION,
        "pc-shared-with-core": "true" if isinstance(plan, _CorePlan) else "false",
    }
    if model is not None:
        metadata["pc-default-model"] = model
    gateway_content = profiles.update_document(gateway_profile.content, updates, metadata)
    # The revision a registered Gateway service runs with stays until `pc up` moves the service off it.
    registered_gateway = gateway_service.registered_env_file()
    gateway_revision = profiles.commit("gateway", gateway_content, keep=(registered_gateway,), expected=gateway_version)
    if registered_gateway is not None and registered_gateway != gateway_revision:
        notices.append("Gateway settings changed; run `pc up` to apply them to the running Gateway service")
    progress.written = True
    if generated:
        notices.append(
            f"the Gateway listens beyond this machine, so a random {ACCESS_KEY_ENV} was generated and saved "
            f"in {gateway_revision}; clients must send it as their Bearer token"
        )
    gateway = GatewayResult(
        base_url=base_url,
        env_file=gateway_revision,
        changed=gateway_content != gateway_profile.content,
        listen=listen,
        access_key_generated=generated,
    )

    if isinstance(plan, _CorePlan):
        core = _apply_core(plan, service, options, redact, notices)
    else:
        core = plan or CoreResult(False, CoreOutcome.NOT_SHARED)
    return Result(gateway=gateway, check=check, core=core, notices=notices)


def _check_text(check: CheckResult) -> str:
    if check.status == "ok":
        return f"ok ({len(check.models or ())} models)"
    if check.status == "skipped":
        return "skipped"
    return f"failed ({check.detail})"


def render_text(result: Result) -> str:
    gateway, core = result.gateway, result.core
    lines = [
        f"upstream  {gateway.base_url}  (key: set)",
        f"check     {_check_text(result.check)}",
        f"gateway   {'saved' if gateway.changed else 'unchanged'}  {gateway.env_file}",
    ]
    if gateway.listen is not None:
        lines.append(f"          listen   {gateway.listen}")
    if not core.shared:
        lines.append("core      not shared (Core settings unchanged)")
    elif core.env_file is None:
        lines.append(f"core      not changed ({core.outcome.value.replace('_', ' ')})")
    else:
        state = "unchanged" if core.outcome is CoreOutcome.UNCHANGED else core.outcome.value.replace("_", " ")
        lines.append(f"core      {state}  {core.env_file}")
        lines.append(f"          model    {core.model} (Generation only; Embedding and Rerank unchanged)")
        if core.service is not None:
            lines.append(f"          service  {core.service.value.replace('_', ' ')}")
    lines.extend(f"note      {notice}" for notice in result.notices)
    if core.detail:
        label = "action" if result.exit_code is not ExitCode.OK else "note"
        lines.append(f"{label:<10}{core.detail}")
    return "\n".join(lines)


def _fail(message: str, code: ExitCode, *, json_output: bool, redact: _Redactor) -> NoReturn:
    message = redact(message)
    if json_output:
        typer.echo(json.dumps({"schema_version": SCHEMA_VERSION, "ok": False, "error": message}, indent=2))
    else:
        typer.echo(f"error: {message}", err=True)
    raise typer.Exit(int(code))


def gateway(
    baseurl: Annotated[
        str | None, typer.Option("--base-url", help="OpenAI-compatible API base URL, e.g. https://api.openai.com/v1.")
    ] = None,
    apikey: Annotated[
        str | None,
        typer.Option("--api-key", metavar="KEY|-", help="API key; `-` reads it from stdin (recommended)."),
    ] = None,
    apikey_env: Annotated[
        str | None, typer.Option("--api-key-env", metavar="VAR", help="Read the API key from this variable.")
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model", help="Default model for agents (pc link codex) and, when sharing, for Core; remembered."
        ),
    ] = None,
    share_with_core: Annotated[
        bool | None,
        typer.Option(
            "--share-with-core/--no-share-with-core",
            help="Also let Core use this AI API (Generation only). Required without a terminal.",
            show_default=False,
        ),
    ] = None,
    listen: Annotated[
        str | None, typer.Option("--listen", metavar="ADDR", help="Gateway listen address, e.g. 127.0.0.1:8787.")
    ] = None,
    no_check: Annotated[
        bool, typer.Option("--no-check", help="Do not list the API's models first, so a rejected key is saved too.")
    ] = False,
    restart: Annotated[
        bool | None,
        typer.Option(
            "--restart/--no-restart", help="Restart a running Core to apply shared settings.", show_default=False
        ),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print a stable JSON result.")] = False,
) -> None:
    """Point the Gateway at an AI API, and optionally share it with Core."""

    redact = _Redactor()
    redact.add(apikey if apikey != "-" else None)
    options = _Options(
        baseurl=baseurl,
        apikey=apikey,
        apikey_env=apikey_env,
        model=model,
        share=share_with_core,
        listen=listen,
        check=not no_check,
        restart=restart,
        json_output=json_output,
        interactive=_interactive() and not json_output and apikey != "-",
    )
    progress = _Progress()
    try:
        result = _run(options, redact, progress)
    except (typer.Exit, click.exceptions.Exit, click.ClickException, click.exceptions.Abort):
        raise
    except Exception as error:  # Never let a traceback (and its local variables) show a key.
        message = str(error) if isinstance(error, UsageError | profiles.ProfileError) else None
        if message is None:
            message = f"pc gateway failed: {type(error).__name__}"
        if progress.written:
            message += "; the Gateway settings were already saved"
        code = ExitCode.PARTIAL if progress.written or isinstance(error, KeyRejectedError) else ExitCode.USAGE
        _fail(message, code, json_output=json_output, redact=redact)
    if json_output:
        typer.echo(json.dumps(_redact_values(result.as_json(), redact), indent=2))
    else:
        typer.echo(redact(render_text(result)))
    raise typer.Exit(int(result.exit_code))


def register(app: typer.Typer) -> None:
    app.command("gateway")(gateway)


__all__ = [
    "SCHEMA_VERSION",
    "CoreOutcome",
    "ExitCode",
    "ServiceAction",
    "gateway",
    "normalize_base_url",
    "register",
    "render_text",
]
