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

"""Serialize the processing-child authorization identity from Server settings."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.authz import AccessControlService, PrincipalRef
from powercontext.builtin.authz.repository import RelationalAccessRepository
from powercontext.builtin.authz.service import BuiltinAuthorizationProvider
from powercontext.builtin.authz.worker import HostSecuritySpec, WorkerSecuritySpec
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from powercontext.builtin.persistence.scope_ownership import read_scope_authority_deployment
from powercontext.builtin.runtime.artifact_processing import LeaseAdmission
from powercontext.builtin.runtime.composition import BuiltinConfigurationError
from powercontext.server.settings import ServerSettings


def processing_lease_admission(settings: ServerSettings) -> LeaseAdmission | None:
    if not isinstance(settings.database, OceanBaseConfig):
        return None
    configured = settings.access.deployment_id if settings.access.mode == "enforced" else None

    async def admit(connection: AsyncConnection) -> bool:
        deployment = await read_scope_authority_deployment(connection)
        return deployment is None or deployment == configured

    return admit


def build_worker_security(
    settings: ServerSettings,
    access: AccessControlService | None,
    *,
    legacy_static_principal: PrincipalRef | None = None,
    enabled: bool = True,
    injected: bool = False,
) -> dict[str, Any] | None:
    """Fail before dispatch when an enforced provider cannot be reconstructed."""

    if not enabled or settings.access.mode == "disabled":
        return None
    _validate_provider(access, injected=injected)
    if settings.access.background_principal_id is not None:
        principal = PrincipalRef(
            type="service",
            id=settings.access.background_principal_id,
            description=settings.access.background_principal_description,
        )
    elif legacy_static_principal is not None:
        principal = legacy_static_principal
    else:
        raise ValueError("scheduled processing in enforced mode requires ACCESS_BACKGROUND_PRINCIPAL_ID")  # noqa: TRY003
    return WorkerSecuritySpec(
        principal=principal,
        deployment_id=settings.access.deployment_id,
        static_preset=principal == legacy_static_principal,
    ).model_dump(mode="json")


def build_host_security(
    settings: ServerSettings,
    access: AccessControlService | None,
    *,
    legacy_static_principal: PrincipalRef | None = None,
    injected: bool = False,
) -> dict[str, Any] | None:
    """Reconstruct caller authorization without requiring a scheduled-work identity."""

    if settings.access.mode == "disabled":
        return None
    _validate_provider(access, injected=injected)
    return HostSecuritySpec(
        deployment_id=settings.access.deployment_id,
        static_scope_principal=legacy_static_principal,
    ).model_dump(mode="json")


def _validate_provider(access: AccessControlService | None, *, injected: bool) -> None:
    if injected or (
        access is not None
        and (
            type(access.provider) is not BuiltinAuthorizationProvider
            or type(access.relationships) is not RelationalAccessRepository
            or access.audit is not access.relationships
        )
    ):
        raise BuiltinConfigurationError("artifact-processing-worker-authorization-provider")
