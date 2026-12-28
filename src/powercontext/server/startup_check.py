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

"""The checks a Server start runs before storage records a capability widening, without the web stack.

The Server runs them with the Access service and the resources its application injects. ``powercontext config
validate`` and the ``db-migrate`` commands run them from the settings alone. ``powercontext[cli]`` installs no
Server, so nothing here may import the web stack.
"""

from __future__ import annotations

from typing import Any

from powercontext.builtin.authz import AccessControlService, PrincipalRef
from powercontext.builtin.runtime.composition import preflight_builtin_runtime
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_registry import processing_capabilities
from powercontext.server.authentication import AuthenticationProvider
from powercontext.server.processing_security import build_worker_security
from powercontext.server.settings import ServerSettings


def runtime_config(settings: ServerSettings) -> BuiltinConfig:
    """The runtime a Server start composes from these settings."""

    return BuiltinConfig(
        code=settings.code,
        runtime=settings.runtime,
        database=settings.database,
        handoff_report=settings.handoff_report,
        inference=settings.inference,
        external_skills=settings.external_skills,
        system_prompts=settings.system_prompts,
    )


def static_bearer_principal() -> PrincipalRef:
    """The identity of the static Bearer token, which was the Server's only authentication before Access Mode."""

    return PrincipalRef(
        type="service",
        id="server-token",
        description="PowerContext static bearer",
    )


def legacy_static_admin(settings: ServerSettings, authentication_provider: AuthenticationProvider | None) -> bool:
    """Whether the static Bearer token is the Server's only authentication, so it still acts as an administrator."""

    return (
        settings.access.mode != "disabled"
        and authentication_provider is None
        and settings.auth.identities_file is None
        and settings.auth.token is not None
    )


def scheduled_worker_identity(
    settings: ServerSettings,
    config: BuiltinConfig,
    access: AccessControlService | None,
    *,
    legacy_static_principal: PrincipalRef | None,
    injected: bool = False,
) -> dict[str, Any] | None:
    """The Worker identity of a Server start with these settings; refuse what that start refuses.

    Only a configuration that declares a Family with a Worker needs one. The Families are read from the runtime
    this start composes, database included: only OceanBase splits the roles, so a runtime left with the default
    SQLite database refuses the ``api`` and ``background`` roles before any Worker could be disabled.
    """

    capabilities = processing_capabilities(config)
    return build_worker_security(
        settings,
        access,
        legacy_static_principal=legacy_static_principal,
        enabled=settings.runtime.artifact_processing_role != "api" and bool(capabilities),
        injected=injected,
    )


async def check_configured_start(
    settings: ServerSettings,
    *,
    access: AccessControlService | None = None,
    authentication_provider: AuthenticationProvider | None = None,
    **resources: Any,
) -> None:
    """Refuse settings that a Server start refuses before storage records a capability widening.

    Neither check needs storage: the runtime is composed without opening it, and the Worker identity follows from
    the settings and from the Access service an application injects. ``resources`` are what that application
    injects into the runtime, so the composition refuses what the open would refuse. Commands that speak of the
    start pass nothing of theirs and run the checks from the settings alone, so they promise the start only for
    settings it accepts.
    """

    config = runtime_config(settings)
    await preflight_builtin_runtime(config, **resources)
    scheduled_worker_identity(
        settings,
        config,
        access,
        legacy_static_principal=static_bearer_principal()
        if legacy_static_admin(settings, authentication_provider)
        else None,
        injected=access is not None,
    )
