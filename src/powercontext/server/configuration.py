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

"""Shared configuration loading for foreground and native-service Server entry points."""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, EnvSettingsSource, PydanticBaseSettingsSource, SettingsError
from typing_extensions import override

from powercontext.env_file import EnvironmentFileError, environment_context, read_environment_file
from powercontext.paths import POWERCONTEXT_HOME_ENV
from powercontext.server.settings import HttpConfig, ServerSettings

if TYPE_CHECKING:
    from powercontext.builtin.runtime.config import DatabaseConfig

DEFAULT_SERVER_ENV_FILE = Path(".env")
_SERVER_ENVIRONMENT_PREFIX = "POWERCONTEXT_SERVER_"
_SERVER_ENVIRONMENT_FILE: ContextVar[Mapping[str, str] | None] = ContextVar(
    "powercontext_server_environment_file",
    default=None,
)


def _is_server_environment_name(name: str) -> bool:
    """Match Server settings the same way pydantic-settings matches environment names."""

    return name.casefold().startswith(_SERVER_ENVIRONMENT_PREFIX.casefold())


class ServerConfigurationError(ValueError):
    """Report a failure while loading or constructing Server settings."""

    def __init__(self, cause: EnvironmentFileError | OSError | ValidationError | ValueError) -> None:
        super().__init__(str(cause))
        self.cause = cause


class DatabaseTargetConflict(ServerConfigurationError):
    """The foreground and file-authoritative commands would open different databases."""

    def __init__(self) -> None:
        super().__init__(
            ValueError(
                "Conflicting database targets. Align the database settings and POWERCONTEXT_HOME "
                "in the environment file and process, or unset the conflicting overrides."
            )
        )


class _EnvironmentMappingSource(EnvSettingsSource):
    """Read Server settings from the strict environment-file parser's mapping."""

    def __init__(self, settings_cls: type[BaseSettings], environment: Mapping[str, str]) -> None:
        super().__init__(settings_cls)
        self.env_vars = {name if self.case_sensitive else name.lower(): value for name, value in environment.items()}


def _http_configuration_values(*environments: Mapping[str, str]) -> dict[str, Any]:
    """Parse HTTP fields with Server casing and source precedence, before validation."""
    values: dict[str, Any] = {}
    field = ServerSettings.model_fields["http"]
    try:
        for environment in environments:
            source = _EnvironmentMappingSource(ServerSettings, environment)
            raw, _, complex_value = source.get_field_value(field, "http")
            parsed = source.prepare_field_value("http", field, raw, complex_value)
            if parsed is not None:
                if not isinstance(parsed, dict):
                    raise ValueError("HTTP settings must be an object")  # noqa: TRY003, TRY301
                if not source.case_sensitive:
                    parsed = source._replace_field_names_case_insensitively(field, parsed)
                values.update(parsed)
    except (ValueError, SettingsError) as error:
        # Environment values may contain private paths; report the owning boundary only.
        raise ServerConfigurationError(ValueError("Invalid Server HTTP configuration")) from error
    return values


def has_uds_configuration(*environments: Mapping[str, str]) -> bool:
    """Detect a configured UDS value without validating editable TCP settings."""

    return _http_configuration_values(*environments).get("uds") is not None


def resolve_http_configuration(*environments: Mapping[str, str]) -> HttpConfig:
    """Resolve only HTTP settings, with later environment sources taking precedence.

    Use the Server's source parser so JSON objects, case-insensitive names and flat
    nested overrides behave identically, without requiring unrelated runtime settings.
    """

    values = _http_configuration_values(*environments)
    try:
        return HttpConfig.model_validate(values)
    except ValidationError as error:
        message = "Invalid Server HTTP configuration"
        if any(problem["loc"] == ("port",) for problem in error.errors()):
            message = "Server HTTP port must be an integer between 1 and 65535"
        raise ServerConfigurationError(ValueError(message)) from error


class _ServerSettingsWithEnvironmentFile(ServerSettings):
    """Use the strict environment-file mapping as a separate Pydantic source."""

    @classmethod
    @override
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        environment = _SERVER_ENVIRONMENT_FILE.get()
        if environment is None:
            return init_settings, env_settings, dotenv_settings, file_secret_settings
        return init_settings, env_settings, _EnvironmentMappingSource(settings_cls, environment), file_secret_settings


@contextmanager
def _server_environment_file_context(environment: Mapping[str, str]) -> Iterator[None]:
    token = _SERVER_ENVIRONMENT_FILE.set(environment)
    try:
        yield
    finally:
        _SERVER_ENVIRONMENT_FILE.reset(token)


def _database_target(database: DatabaseConfig) -> tuple[object, ...]:
    from sqlalchemy.engine import make_url

    if database.kind == "seekdb":
        return database.kind, database.path.expanduser().resolve(), database.database
    if database.kind == "oceanbase":
        # Keep credentials and all routing options, including query overrides of the URL authority.
        target = make_url(database.url.get_secret_value()).difference_update_query(["connect_timeout"])
        return database.kind, SecretStr(target.render_as_string(hide_password=False))
    if database.kind == "sqlite":
        url = make_url(database.url)
        if url.database and url.database != ":memory:" and not url.query:
            # Match the driver's file path without expanding a literal "~".
            return database.kind, url.set(database=os.path.abspath(url.database))
    return database.kind, database.url


def _check_database_target(loaded: Mapping[str, str], server_environment: set[str]) -> None:
    """Compare only database settings, using the same source precedence as the two CLI paths."""
    prefix = "POWERCONTEXT_SERVER_DATABASE"
    overrides = {name for name in server_environment if name.upper().startswith(prefix)}
    home = {name: value for name, value in loaded.items() if name == POWERCONTEXT_HOME_ENV}
    if not overrides and not any(os.environ.get(key, value) != value for key, value in home.items()):
        return

    # Filter unrelated settings so HTTP, provider and role overrides keep their own semantics.
    file_database = {name: value for name, value in loaded.items() if name.upper().startswith(prefix)}
    try:
        with environment_context({**file_database, **home}, override=True, clear=server_environment):
            configured = ServerSettings().database
        with (
            environment_context(home, clear=server_environment - overrides),
            _server_environment_file_context(file_database),
        ):
            foreground = _ServerSettingsWithEnvironmentFile().database
    except (SettingsError, ValidationError) as error:
        raise ServerConfigurationError(error) from error

    try:
        if _database_target(configured) != _database_target(foreground):
            raise DatabaseTargetConflict()
    except (OSError, RuntimeError) as error:
        raise DatabaseTargetConflict() from error


def resolve_server_environment_file(
    env_file: Path | None,
    *,
    discover: bool,
    directory: Path | None = None,
) -> Path | None:
    """Select an explicit env file or discover ``.env`` in one CLI working directory."""

    if env_file is not None:
        expanded = env_file.expanduser()
        return Path(os.path.abspath(expanded))
    if not discover:
        return None
    candidate = (Path.cwd() if directory is None else directory) / DEFAULT_SERVER_ENV_FILE
    return Path(os.path.abspath(candidate)) if candidate.is_file() else None


def _with_observability(loaded: Mapping[str, str], *, enabled: bool) -> Mapping[str, str]:
    if not enabled:
        return loaded
    from powercontext.observability.deployment import ObservabilityError
    from powercontext.observability.profile import profile_environment

    try:
        return profile_environment(loaded)
    except (ObservabilityError, OSError, ValueError) as error:
        raise ServerConfigurationError(error) from error


@contextmanager
def server_settings_context(
    *,
    host: str | None = None,
    port: int | None = None,
    uds: Path | None = None,
    env_file: Path | None = None,
    environment: Mapping[str, str] | None = None,
    data_dir: Path | None = None,
    process_environment_overrides: bool = False,
    check_database_target: bool = False,
    observability: bool = False,
) -> Iterator[ServerSettings]:
    """Load one reproducible Server configuration for the lifetime of a process operation.

    Explicit environment files remain authoritative by default for service and maintenance
    entry points. ``server run`` opts into process-environment precedence explicitly.
    """

    if env_file is not None and environment is not None:
        raise ServerConfigurationError(ValueError("env_file and environment are mutually exclusive"))
    try:
        loaded: Mapping[str, str] = (
            read_environment_file(env_file)
            if env_file is not None
            else dict(environment)
            if environment is not None
            else {}
        )
    except (EnvironmentFileError, OSError) as error:
        raise ServerConfigurationError(error) from error
    loaded = _with_observability(loaded, enabled=observability)
    server_environment = {name for name in os.environ if _is_server_environment_name(name)}
    if env_file is not None and check_database_target:
        _check_database_target(loaded, server_environment)
    settings_class: type[ServerSettings] = ServerSettings
    settings_context = nullcontext()
    if env_file is not None or observability:
        if process_environment_overrides:
            runtime_environment = {
                name: value for name, value in loaded.items() if not _is_server_environment_name(name)
            }
            loaded_context = environment_context(runtime_environment, override=False)
            settings_context = _server_environment_file_context(loaded)
            settings_class = _ServerSettingsWithEnvironmentFile
        else:
            # Native services and maintenance commands must keep the historical file-authority
            # behavior. Their launcher/controller also use this mode, so preflight and runtime
            # resolve the same effective configuration.
            loaded_context = environment_context(loaded, override=True, clear=server_environment)
    elif environment is not None or data_dir is not None:
        if data_dir is not None:
            loaded = {**loaded, POWERCONTEXT_HOME_ENV: str(data_dir.expanduser().resolve())}
            server_environment.add(POWERCONTEXT_HOME_ENV)
        loaded_context = environment_context(loaded, override=True, clear=server_environment)
    else:
        loaded_context = nullcontext()
    data_dir_context = (
        environment_context({POWERCONTEXT_HOME_ENV: str(data_dir.expanduser().resolve())}, override=True)
        if (env_file is not None or observability) and data_dir is not None
        else nullcontext()
    )
    with settings_context, loaded_context, data_dir_context:
        http_overrides: dict[str, Any] = {
            name: value for name, value in {"host": host, "port": port, "uds": uds}.items() if value is not None
        }
        settings_kwargs: dict[str, Any] = {"http": http_overrides} if http_overrides else {}
        try:
            settings = settings_class(**settings_kwargs)
        except (SettingsError, ValidationError) as error:
            raise ServerConfigurationError(error) from error
        if settings.http.uds is not None and (host is not None or port is not None):
            raise ServerConfigurationError(ValueError("--host and --port cannot be combined with HTTP_UDS or --uds"))
        yield settings


__all__ = [
    "DEFAULT_SERVER_ENV_FILE",
    "DatabaseTargetConflict",
    "ServerConfigurationError",
    "has_uds_configuration",
    "resolve_http_configuration",
    "resolve_server_environment_file",
    "server_settings_context",
]
