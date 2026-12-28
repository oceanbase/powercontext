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

"""Ready-to-run Server composition over the built-in runtime."""

from __future__ import annotations

import asyncio
import hmac
import logging
import warnings
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from functools import partial
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Request, Response
from prometheus_client.exposition import choose_encoder
from pydantic import SecretStr, TypeAdapter
from starlette.datastructures import State
from starlette.middleware import Middleware

from powercontext._logging import log_safely
from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryGenerationPipeline
from powercontext.builtin.artifacts.experience import ExperienceCandidatePipeline, ExperienceGenerator
from powercontext.builtin.artifacts.handoff import HandoffGenerationPipeline
from powercontext.builtin.artifacts.memory import CandidatePipeline
from powercontext.builtin.artifacts.profile.service import ProfileGenerator
from powercontext.builtin.artifacts.skill import ExternalSkillProvider, SkillGenerator
from powercontext.builtin.authz import (
    AccessAction,
    AccessAuditContext,
    AccessControlService,
    PrincipalRef,
    ResourceRef,
    access_control_for_mode,
    bounded_idempotency_key,
)
from powercontext.builtin.authz.composition import open_builtin_access_control
from powercontext.builtin.authz.owner_recovery import (
    OwnerRecovery,
    flush_owner_writes,
    owner_recovery_session,
    owner_write_access,
)
from powercontext.builtin.authz.repository import RelationalAccessRepository
from powercontext.builtin.authz.worker import WorkerSecurity
from powercontext.builtin.dream.generation import DreamGenerator
from powercontext.builtin.inference import EmbeddingModel
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.records import RelationalRecordService
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import (
    BuiltinRuntime,
)
from powercontext.builtin.runtime.composition import (
    artifact_processing_queue_options,
    open_artifact_processing_queue,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.context_bindings import BindingCodec
from powercontext.builtin.runtime.context_check import (
    MAX_CHECK_BODY_BYTES,
    MAX_PREPARED_CONTEXTS,
    RESPONSE_CORRELATION,
    SEND_VALIDITY,
)
from powercontext.builtin.runtime.context_reuse import MAX_REUSE_DEPENDENCIES
from powercontext.builtin.runtime.processing_registry import processing_capabilities
from powercontext.builtin.sources import CONTENT_SOURCE_NAME
from powercontext.http import (
    ArtifactDreamingOperationCapability,
    Capabilities,
    ContextProtectionCapabilities,
    ExtractionStatus,
    FamilyVectorBackfill,
    MemorySearchMode,
    PreparedContextSchema,
    PromptCapability,
    ReadinessResponse,
    ReadinessStatus,
)
from powercontext.paths import powercontext_data_dir
from powercontext.server.access import HttpAccessLogMiddleware
from powercontext.server.app import (
    _authenticate_remote_skill_request,
    _bind_evidence_access,
    create_app,
    server_readiness,
)
from powercontext.server.authentication import (
    AuthenticationProvider,
    MultiBearerAuthenticationProvider,
    OrganizationBearerAuthenticationProvider,
    StaticBearerAuthenticationProvider,
)
from powercontext.server.context import current_principal, current_request_id
from powercontext.server.cursor_secret import resolve_cursor_secret
from powercontext.server.dashboard import mount_dashboard
from powercontext.server.dream_access import DreamAccess
from powercontext.server.gateway_epoch_api import mount_gateway_epoch_api
from powercontext.server.gateway_epochs import EpochStore
from powercontext.server.http_limits import HttpAdmissionMiddleware, HttpRequestBodyLimitMiddleware
from powercontext.server.identity import ServerIdentityRepository
from powercontext.server.info import server_info
from powercontext.server.logging import worker_logging
from powercontext.server.mapping import MAX_CAPTURE_BATCH_SOURCES
from powercontext.server.mcp import mount_mcp
from powercontext.server.metrics import HttpMetricsMiddleware, ServerMetrics, http_operations
from powercontext.server.middleware import AuthenticationMiddleware
from powercontext.server.organization.accounts import OrganizationAccountDirectory, RelationalOrganizationAccounts
from powercontext.server.organization.application import OrganizationApplication, invitation_key_id
from powercontext.server.organization.storage import OrganizationCatalog
from powercontext.server.plugins import PluginManager
from powercontext.server.processing_security import (
    build_host_security,
    build_worker_security,
    processing_lease_admission,
)
from powercontext.server.request_id import HttpRequestIdMiddleware
from powercontext.server.settings import MissingAuthenticationProviderError, ServerSettings
from powercontext.server.tracing import HttpTracingMiddleware, ServerTracing
from powercontext.server.worker_tracing import WorkerTracing

logger = logging.getLogger(__name__)

_VECTOR_BACKFILL = TypeAdapter(dict[str, FamilyVectorBackfill] | None)


class BackgroundRoleRequiresBackgroundRunnerError(RuntimeError):
    """Prevent a background-only process from accidentally exposing HTTP/MCP."""

    def __init__(self) -> None:
        super().__init__("artifact processing role 'background' must use the background service runner")


class _MetricsEndpoint:
    def __init__(self, metrics: ServerMetrics) -> None:
        self._metrics = metrics

    async def __call__(self, request: Request) -> Response:
        access = access_control_for_mode(
            request.app.state.access_control,
            mode=request.app.state.access_mode,
        )
        if access is not None:
            await access.require(
                current_principal(),
                AccessAction.SERVER_OBSERVE,
                ResourceRef.server(access.deployment_id),
                context=AccessAuditContext(
                    transport="http",
                    operation="get_metrics",
                    request_id=current_request_id(),
                ),
            )
        runtime = request.app.state.application
        self._metrics.refresh_runtime(runtime)
        encoder, content_type = choose_encoder(request.headers.get("accept", ""))
        return Response(encoder(self._metrics.registry), media_type=content_type)


def create_server_app(  # noqa: C901
    *,
    settings: ServerSettings | None = None,
    scheduler_path: str | Path | None = None,
    candidate_pipeline: CandidatePipeline | AtomicMemoryGenerationPipeline | None = None,
    experience_pipeline: ExperienceCandidatePipeline | None = None,
    experience_generator: ExperienceGenerator | None = None,
    profile_generator: ProfileGenerator | None = None,
    skill_generator: SkillGenerator | None = None,
    dream_generator: DreamGenerator | None = None,
    external_skill_provider: ExternalSkillProvider | None = None,
    handoff_pipeline: HandoffGenerationPipeline | None = None,
    embedding_model: EmbeddingModel | None = None,
    middleware: Sequence[Middleware] = (),
    tracing: ServerTracing | None = None,
    access_control: AccessControlService | None = None,
    authentication_provider: AuthenticationProvider | None = None,
) -> FastAPI:
    """Build the Server process and mount MCP when configured.

    ``scheduler_path`` is deprecated and ignored.
    """

    if scheduler_path is not None:
        warnings.warn(
            "scheduler_path is ignored and will be removed; automatic processing is scheduled by the "
            "artifact processing supervisor",
            DeprecationWarning,
            stacklevel=2,
        )

    resolved = ServerSettings() if settings is None else settings
    if resolved.dashboard.enabled and (authentication_provider is not None or access_control is not None):
        raise ValueError("Dashboard supports only the built-in static Bearer profile")  # noqa: TRY003
    if resolved.runtime.artifact_processing_role == "background":
        raise BackgroundRoleRequiresBackgroundRunnerError
    static_principal, configured_authentication, configured_access_control, legacy_static_admin = (
        _resolve_security_providers(
            resolved,
            access_control=access_control,
            authentication_provider=authentication_provider,
        )
    )

    accounts: RelationalOrganizationAccounts | None = None

    def organization_accounts() -> RelationalOrganizationAccounts | None:
        return accounts

    request_authentication = (
        None
        if configured_authentication is None
        else OrganizationBearerAuthenticationProvider(organization_accounts, configured_authentication)
    )
    config = BuiltinConfig(
        code=resolved.code,
        runtime=resolved.runtime,
        database=resolved.database,
        handoff_report=resolved.handoff_report,
        inference=resolved.inference,
        external_skills=resolved.external_skills,
        system_prompts=resolved.system_prompts,
    )
    metrics = (
        ServerMetrics(
            role=resolved.runtime.artifact_processing_role,
            exemplars_enabled=resolved.tracing.enabled and tracing is not None,
        )
        if resolved.metrics.enabled
        else None
    )
    resolved_tracing = (
        ServerTracing.context_only(role=resolved.runtime.artifact_processing_role) if tracing is None else tracing
    )
    if metrics is not None:
        metrics.set_ready(False)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        nonlocal accounts
        _log_lifecycle("server.starting", "PowerContext Server is starting")
        if resolved.allow_insecure_http:
            _log_insecure_remote_http_warning()
        if isinstance(config.database, SQLiteConfig) and config.database.is_in_memory:
            _log_in_memory_database_warning()
        from powercontext.builtin.persistence.migrations.server_readiness import server_startup_storage

        async with AsyncExitStack() as resources:
            async with server_startup_storage(
                resolved,
                embedding_profile=None if embedding_model is None else embedding_model.profile,
            ):
                configured_cursor_secret = (
                    None
                    if resolved.cursor_signing_secret is None
                    else resolved.cursor_signing_secret.get_secret_value()
                )
                cursor_secret = resolve_cursor_secret(config.database, configured_cursor_secret)
                configured_target = resolved_tracing.provider.resource.attributes.get("powercontext.service.target")
                worker_target = configured_target if isinstance(configured_target, str) else None
                logging_bootstrap = resources.enter_context(
                    worker_logging(
                        resolved.logging,
                        role=resolved.runtime.artifact_processing_role,
                        target=worker_target,
                        owner_role=resolved.runtime.artifact_processing_role,
                    )
                )
                active_access_control = configured_access_control
                if active_access_control is None and resolved.access.mode == "enforced":
                    active_access_control = await resources.enter_async_context(
                        open_builtin_access_control(
                            resolved.database,
                            bootstrap_administrators=(static_principal,) if legacy_static_admin else (),
                            server_administrators=(
                                tuple(
                                    principal
                                    for principal in configured_authentication.principals()
                                    if f"{principal.type}:{principal.id}" in resolved.auth.administrators
                                )
                                if isinstance(configured_authentication, MultiBearerAuthenticationProvider)
                                else ()
                            ),
                            deployment_id=resolved.access.deployment_id,
                        )
                    )
                dream_access = (
                    DreamAccess(active_access_control)
                    if resolved.access.mode == "enforced" and isinstance(active_access_control, AccessControlService)
                    else None
                )
                lease_admission = processing_lease_admission(resolved)
                worker_security = build_worker_security(
                    resolved,
                    active_access_control,
                    legacy_static_principal=static_principal if legacy_static_admin else None,
                    enabled=config.runtime.artifact_processing_role != "api" and bool(processing_capabilities(config)),
                    injected=configured_access_control is not None,
                )
                runtime = await resources.enter_async_context(
                    open_builtin_runtime(
                        config,
                        # Only the serving lifespan owns backfill, including in split-role deployments.
                        _run_vector_backfill=True,
                        candidate_pipeline=candidate_pipeline,
                        experience_pipeline=experience_pipeline,
                        experience_generator=experience_generator,
                        profile_generator=profile_generator,
                        skill_generator=skill_generator,
                        dream_generator=dream_generator,
                        dream_authorizer=None if dream_access is None else dream_access.authorize,
                        dream_authorization_context=nullcontext
                        if dream_access is None
                        else dream_access.access.defer_decision_audit,
                        dream_candidate_attester=None if dream_access is None else dream_access.attest_candidate,
                        dream_candidate_authorizer=None if dream_access is None else dream_access.authorize_candidate,
                        external_skill_provider=external_skill_provider,
                        handoff_pipeline=handoff_pipeline,
                        embedding_model=embedding_model,
                        instrumentation=resolved_tracing.instrumentation,
                        scope_cache_observer=None if metrics is None else metrics.set_runtime_scopes,
                        topic_memory_search_observer=None if metrics is None else metrics.observe_topic_memory_search,
                        tracing=resolved_tracing,
                        model_usage_observer=None if metrics is None else metrics.observe_model_usage,
                        worker_model_usage_observer=None if metrics is None else metrics.observe_worker_model_usage,
                        provider_observer=None if metrics is None else metrics.observe_provider,
                        worker_provider_observer=None if metrics is None else metrics.observe_worker_provider,
                        processing_observer=None if metrics is None else metrics.observe_processing,
                        auto_approval_security=_automatic_reviewer_security(
                            resolved,
                            active_access_control,
                            legacy_static_principal=static_principal if legacy_static_admin else None,
                        ),
                        worker_security=worker_security,
                        lease_admission=lease_admission,
                        worker_initializer=logging_bootstrap,
                        worker_entrypoint_wrapper=WorkerTracing(
                            resolved.tracing,
                            target=worker_target,
                            owner_role=resolved.runtime.artifact_processing_role,
                        ).wrap,
                        scheduled_profile_runner=_scheduled_profile_runner(
                            resolved,
                            active_access_control,
                            enabled=config.runtime.profile_schedule_enabled
                            and (profile_generator is not None or config.inference.generation_model is not None),
                            legacy_static_principal=static_principal if legacy_static_admin else None,
                        ),
                        cursor_secret=cursor_secret,
                        handoff_verification_keys=tuple(
                            secret.get_secret_value().encode()
                            for secret in resolved.handoff_generation_verification_secrets
                        ),
                    )
                )
            if (
                active_access_control is not None
                and runtime.owner_write_database is not None
                and not active_access_control.supports_write_transaction(runtime.owner_write_database.engine)
            ):
                recovery = OwnerRecovery(runtime.owner_write_database, active_access_control)
                await recovery.initialize()
                app.state.owner_recovery = recovery
                await resources.enter_async_context(recovery.monitor())
            server_id = await _initialize_server_identity(runtime, cursor_secret)
            app.state.organization, app.state.organization_access_guard = await _organization_application(
                runtime,
                active_access_control,
                authentication=configured_authentication,
                cursor_secret=cursor_secret,
                background_principal_id=resolved.access.background_principal_id,
            )
            accounts = None if app.state.organization is None else app.state.organization.identities
            records = runtime._records()
            if not isinstance(records, RelationalRecordService):
                raise TypeError("Plugins require relational record storage")  # noqa: TRY003
            _bind_evidence_access(runtime, active_access_control, resolved.access.mode)
            dispatch_plugins = await _prepare_plugin_dispatch(config, records.database)

            def bind_supervisor(supervisors) -> None:
                runtime.artifact_processing_supervisor = supervisors

            app.state.plugin_manager = await resources.enter_async_context(
                PluginManager(
                    records.database,
                    config.database,
                    runtime.artifact_processing_supervisor,
                    lambda: (
                        build_worker_security(
                            resolved,
                            active_access_control,
                            legacy_static_principal=static_principal if legacy_static_admin else None,
                            enabled=True,
                            injected=configured_access_control is not None,
                        )
                        if dispatch_plugins
                        else None
                    ),
                    on_supervisor=bind_supervisor,
                    plugins_dir=resolved.plugins_dir,
                    register_merge=None if runtime.artifact_merge is None else runtime.artifact_merge.register,
                    archive=runtime.archive,
                    unregister_merge=None if runtime.artifact_merge is None else runtime.artifact_merge.unregister,
                    dispatch=dispatch_plugins,
                    lease_admission=lease_admission,
                    inference_config=config.inference,
                    storage_root=powercontext_data_dir() / "plugins",
                    snapshot_root=powercontext_data_dir() / "plugin-versions",
                    rescan_seconds=resolved.plugins_rescan_seconds,
                    tag_max_per_artifact=resolved.runtime.tag_max_per_artifact,
                    tag_max_query_labels=resolved.runtime.tag_max_query_labels,
                    supervisor_options=partial(artifact_processing_queue_options, config.runtime, records.database),
                    # Host processes authorize callers in every role that serves requests.
                    host_security_builder=lambda: build_host_security(
                        resolved,
                        active_access_control,
                        legacy_static_principal=static_principal if legacy_static_admin else None,
                        injected=configured_access_control is not None,
                    ),
                    upgrade_security_builder=partial(
                        _upgrade_security,
                        resolved,
                        active_access_control,
                        static_principal if legacy_static_admin else None,
                        injected=configured_access_control is not None,
                    ),
                    host_processes=resolved.plugin_host_processes,
                    host_processes_total=resolved.plugin_total_host_processes,
                )
            )
            if active_access_control is not None:
                migrated, unresolved = await runtime._records().migrate_handoff_receipts(
                    active_access_control.committed_receipt_identity,
                )
                _log_lifecycle(
                    "server.receipt_migration",
                    f"Receipt migration: {migrated} attested, {unresolved} pending in pc_receipt_migration_review",
                )
                await _remove_legacy_topic_owners(active_access_control)
            readiness_probe.bind(runtime)
            app.state.plugin_api_max_body_bytes = resolved.plugin_api_max_body_bytes
            app.state.application = runtime
            app.state.dashboard_runtime = runtime
            app.state.access_control = active_access_control
            app.state.authentication_provider = request_authentication
            capabilities = await _server_capabilities(runtime, access_mode=resolved.access.mode)

            def current_capabilities() -> Capabilities:
                extraction = runtime.extraction_status()
                vector_backfill, modes = runtime.vector_capabilities()
                return capabilities.model_copy(
                    update={
                        "vector_backfill": _VECTOR_BACKFILL.validate_python(vector_backfill),
                        "search_modes": [MemorySearchMode(mode) for mode in modes],
                        "extraction": (
                            None if extraction is None else ExtractionStatus.model_validate(extraction.model_dump())
                        ),
                    }
                )

            app.state.capabilities = capabilities
            app.state.capability_provider = current_capabilities
            app.state.server_info = server_info(server_id)
            await _initialize_gateway_epoch_state(app, runtime, resolved.gateway_state_token, resources, metrics)
            await readiness_probe()
            if metrics is not None:
                await resources.enter_async_context(readiness_probe.monitor())
            try:
                yield
            finally:
                _log_lifecycle("server.stopping", "PowerContext Server is stopping")
                readiness_probe.unbind()
                app.state.plugin_manager = None
                app.state.application = None
                app.state.dashboard_runtime = None
                app.state.capability_provider = None
                app.state.access_control = configured_access_control
                app.state.owner_recovery = None
                accounts = None
                app.state.organization = None
                app.state.organization_access_guard = None
                app.state.server_info = None
                app.state.capabilities = Capabilities(
                    source_types=[],
                    artifact_families=[],
                    memory_extraction=False,
                    experience_generation=False,
                    managed_skill_generation=False,
                    external_skill_registry=False,
                    handoff_generation=False,
                    search_modes=[],
                    context_versions=[],
                )
        _log_lifecycle("server.stopped", "PowerContext Server stopped")

    configured_middleware = list(middleware)
    configured_middleware.insert(
        0,
        Middleware(
            HttpRequestBodyLimitMiddleware,
            max_request_body_bytes=resolved.http.max_request_body_bytes,
            plugin_api_max_body_bytes=resolved.plugin_api_max_body_bytes,
            dashboard_enabled=resolved.dashboard.enabled,
        ),
    )
    configured_middleware.insert(
        0,
        Middleware(
            AuthenticationMiddleware,
            provider=request_authentication,
            dashboard_enabled=resolved.dashboard.enabled,
            authenticate_remote_skill=_authenticate_remote_skill_request,
        ),
    )

    app = create_app(
        lifespan=lifespan,
        middleware=configured_middleware,
        metrics=metrics,
        tracing=resolved_tracing,
        handoff_report_enabled=resolved.handoff_report.enabled,
        access_control=configured_access_control,
        access_mode=resolved.access.mode,
        authentication_provider=request_authentication,
        allow_insecure_remote_http=resolved.allow_insecure_http,
        tag_limits=resolved.runtime.tag_limits,
    )
    readiness_probe = _ServerReadinessProbe(app.state, metrics, tracing=resolved_tracing)
    app.state.builtin_readiness_probe = readiness_probe
    app.state.readiness_probe = readiness_probe
    app.state.source_content_max_chars = resolved.source_content_max_chars
    # Admission must see the outward send; only non-buffering instrumentation
    # wraps it so early rejections retain the same correlation and observations.
    app.add_middleware(HttpAdmissionMiddleware, max_concurrent_requests=resolved.http.max_concurrent_requests)
    app.add_middleware(HttpRequestIdMiddleware)
    if metrics is not None:
        app.add_api_route(
            "/metrics",
            _MetricsEndpoint(metrics),
            include_in_schema=False,
        )
        operations = http_operations(app.routes)
        app.add_middleware(
            HttpMetricsMiddleware,
            metrics=metrics,
            operations=operations,
            skip_paths=("/health/live", "/health/ready", "/metrics", resolved.mcp.path),
        )
    if resolved.logging.access:
        app.add_middleware(
            HttpAccessLogMiddleware,
            skip_paths=("/health/live", "/health/ready", "/metrics", resolved.mcp.path),
            operations=http_operations(app.routes),
        )
    app.add_middleware(
        HttpTracingMiddleware,
        tracing=resolved_tracing,
        operations=http_operations(app.routes),
        skip_paths=("/health/live", "/health/ready", "/metrics", resolved.mcp.path),
    )
    if resolved.mcp.enabled:
        mount_mcp(
            app,
            path=resolved.mcp.path,
            access_log=resolved.logging.access,
            metrics=metrics,
            tracing=resolved_tracing,
        )
    if resolved.dashboard.enabled:
        from powercontext.server.dashboard.runtime import runtime_configuration

        app.state.dashboard_runtime_configuration = runtime_configuration(config)
        mount_dashboard(app)
    return app


def _upgrade_security(settings, access, legacy_static_principal, *, injected: bool) -> dict[str, Any] | None:
    """The identity plugin upgrades write Artifacts as; without one, such writes are refused in the host."""

    try:
        return build_worker_security(
            settings, access, legacy_static_principal=legacy_static_principal, injected=injected
        )
    except ValueError:
        return None


async def _prepare_plugin_dispatch(config: BuiltinConfig, database: AsyncDatabase) -> bool:
    """Whether plugins dispatch processing in this process, after checking that the configured queue opens.

    A plugin opens the first Supervisor only when it is activated. A queue that cannot open, such as Redis without
    its extra, fails startup here as it does for built-in processing.
    """

    runtime = config.runtime
    if runtime.artifact_processing_supervisor_mode != "global" or runtime.artifact_processing_role == "api":
        return False
    await open_artifact_processing_queue(runtime, database).close()
    return True


async def _initialize_server_identity(runtime: BuiltinRuntime, cursor_secret: bytes | None) -> str:
    identity_repository = ServerIdentityRepository(runtime.primary_database)
    await identity_repository.initialize()
    server_id = await identity_repository.load_or_create()
    if cursor_secret is not None:
        runtime.context_binding_codec = BindingCodec(
            key=hmac.digest(cursor_secret, b"powercontext.context-bindings.v1", "sha256"),
            key_id="server-v1",
            deployment_id=server_id,
        )
    return server_id


async def _organization_application(
    runtime: BuiltinRuntime,
    access: AccessControlService | None,
    *,
    authentication: AuthenticationProvider | None,
    cursor_secret: bytes | None,
    background_principal_id: str | None,
) -> tuple[OrganizationApplication | None, OrganizationCatalog | None]:
    if access is not None and access.scope_eligibility is not None:
        access.scope_eligibility.background_principal_id = background_principal_id
    catalog = await OrganizationCatalog.open(runtime.primary_database)
    deployment = None if catalog is None else await catalog.deployment()
    compatible = (
        access is not None
        and access.scope_eligibility is not None
        and access.supports_write_transaction(runtime.primary_database.engine)
        and access.supports_read_snapshot(runtime.primary_database.engine)
    )
    if deployment is not None and (not compatible or access is None or deployment != access.deployment_id):
        raise ValueError("Organization database and Server Access configuration disagree")  # noqa: TRY003
    if not compatible or authentication is None:
        return None, None if compatible else catalog
    if access is None or runtime.scopes is None or cursor_secret is None:
        raise ValueError("Organization management requires persistent colocated Scope and Access storage")  # noqa: TRY003
    if catalog is not None:
        stored_key = await catalog.invitation_key_id()
        if stored_key is not None and stored_key != invitation_key_id(cursor_secret):
            raise ValueError("Organization replicas must share the invitation signing key")  # noqa: TRY003
    application = OrganizationApplication(
        runtime.primary_database,
        runtime.scopes,
        access,
        authentication if isinstance(authentication, OrganizationAccountDirectory) else None,
        invitation_secret=cursor_secret,
        credential_in_use=(
            authentication.uses_bearer_digest
            if isinstance(authentication, (StaticBearerAuthenticationProvider, MultiBearerAuthenticationProvider))
            else None
        ),
        background_principal_id=background_principal_id,
    )
    if isinstance(
        authentication, StaticBearerAuthenticationProvider
    ) and await application.identities.account_id_for_token(authentication.bearer_digest):
        raise ValueError("The deployment Bearer token conflicts with an organization account")  # noqa: TRY003
    return application, None


async def _initialize_gateway_epoch_state(
    app: FastAPI,
    runtime: BuiltinRuntime,
    token: SecretStr | None,
    resources: AsyncExitStack,
    metrics: ServerMetrics | None,
) -> None:
    if token is None:
        return
    store = EpochStore(runtime.primary_database)
    await store.initialize()
    await resources.enter_async_context(store.periodic_cleanup(metrics=metrics))
    app.state.gateway_epoch_store = store
    mount_gateway_epoch_api(app, store, token.get_secret_value())


def _resolve_security_providers(
    settings: ServerSettings,
    *,
    access_control: AccessControlService | None,
    authentication_provider: AuthenticationProvider | None,
) -> tuple[PrincipalRef, AuthenticationProvider | None, AccessControlService | None, bool]:
    static_principal = PrincipalRef(
        type="service",
        id="server-token",
        description="PowerContext static bearer",
    )
    if settings.access.mode == "disabled":
        if access_control is not None or authentication_provider is not None:
            raise ValueError("disabled Access Mode cannot load security Providers")  # noqa: TRY003
        return static_principal, None, None, False
    if authentication_provider is not None:
        return static_principal, authentication_provider, access_control, False
    if settings.auth.identities_file is not None:
        authentication = MultiBearerAuthenticationProvider(settings.auth.identities_file)
        return static_principal, authentication, access_control, False
    if settings.auth.token is None:
        raise MissingAuthenticationProviderError
    authentication = StaticBearerAuthenticationProvider(
        settings.auth.token.get_secret_value(),
        static_principal,
    )
    return static_principal, authentication, access_control, True


async def _remove_legacy_topic_owners(access: AccessControlService) -> None:
    """Drop the Artifact owner rows older versions retained for Topic Memory.

    Access tables are open only while a real service is configured, and a
    deployment that ran an older version may still hold stale rows that the
    owner-derived authorized resource filter reads back.
    """
    if not isinstance(access, AccessControlService):
        return
    relationships = access.relationships
    if not isinstance(relationships, RelationalAccessRepository):
        return
    removed = await relationships.delete_legacy_topic_memory_owners()
    if removed:
        _log_lifecycle("server.topic_owner_cleanup", f"Removed {removed} legacy topic-memory Artifact owner rows")


def _automatic_reviewer_security(
    settings: ServerSettings,
    access: AccessControlService | None,
    *,
    legacy_static_principal: PrincipalRef | None,
) -> WorkerSecurity | None:
    runtime = settings.runtime
    if (
        access is None
        or settings.access.mode != "enforced"
        or not (runtime.experience_auto_approve_scopes or runtime.skill_auto_approve_scopes)
    ):
        return None
    reviewer = _scheduled_principal(settings, legacy_static_principal=legacy_static_principal)
    return WorkerSecurity(access, reviewer)


def _scheduled_profile_runner(settings, access, *, enabled, legacy_static_principal):
    if settings.access.mode == "disabled" or not enabled:
        return None
    if access is None:
        raise ValueError("Profile scheduling requires an Authorization Provider")  # noqa: TRY003
    principal = _scheduled_principal(settings, legacy_static_principal=legacy_static_principal)
    access = access.for_background(principal)

    async def run(scope_id, high, profiles):
        context = AccessAuditContext(transport="background", operation="flush_profile")
        await access.bootstrap_static_scope(principal, scope_id, context=context)
        await access.require(principal, AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(scope_id), context=context)
        resource = ResourceRef.artifact(scope_id, family="profile", artifact_id="profile")

        async def authorize_snapshot(current):
            if current is not None:
                await access.require(principal, AccessAction.ARTIFACT_WRITE, resource, context=context)

        async def on_commit(connection, artifact, candidate):
            bound = owner_write_access(access, connection)
            if artifact is not None and await bound.artifact_owner(resource) is None:
                await bound.establish_artifact_owner(
                    resource,
                    principal,
                    idempotency_key=bounded_idempotency_key("profile-owner", scope_id),
                    context=context,
                )
            if candidate is not None:
                await bound.attest_candidate_owner(
                    scope_id=scope_id,
                    candidate_id=candidate.candidate_id,
                    family="profile",
                    proposed_owner=principal,
                    target=None if candidate.target is None else resource,
                    idempotency_key=bounded_idempotency_key("candidate-owner", scope_id, candidate.candidate_id),
                )

        recovery = (
            None
            if access.supports_write_transaction(profiles.database.engine)
            else OwnerRecovery(profiles.database, access)
        )
        async with owner_recovery_session(recovery):
            result = await profiles.flush(
                scope_id, high_watermark=high, authorize_snapshot=authorize_snapshot, on_commit=on_commit
            )
            await flush_owner_writes(
                artifact=resource,
                candidate=None if result.candidate_id is None else (scope_id, result.candidate_id),
            )
            return result

    return run


def _scheduled_principal(
    settings: ServerSettings,
    *,
    legacy_static_principal: PrincipalRef | None,
) -> PrincipalRef:
    if settings.access.background_principal_id is not None:
        return PrincipalRef(
            type="service",
            id=settings.access.background_principal_id,
            description=settings.access.background_principal_description,
        )
    if legacy_static_principal is not None:
        return legacy_static_principal
    raise ValueError("scheduled processing in enforced mode requires ACCESS_BACKGROUND_PRINCIPAL_ID")  # noqa: TRY003


class _ServerReadinessProbe:
    def __init__(
        self,
        state: State,
        metrics: ServerMetrics | None,
        *,
        tracing: ServerTracing,
    ) -> None:
        self._state = state
        self._metrics = metrics
        self._tracing = tracing
        self._runtime: BuiltinRuntime | None = None
        self._last_status: ReadinessStatus | None = None

    def bind(self, runtime: BuiltinRuntime) -> None:
        self._runtime = runtime

    def unbind(self) -> None:
        self._runtime = None
        self._last_status = None
        if self._metrics is not None:
            self._metrics.set_ready(False)

    async def __call__(self) -> ReadinessResponse:
        with self._tracing._suppress_readiness_spans():
            runtime = self._runtime
            if runtime is None:
                runtime_result = ReadinessResponse(
                    status=ReadinessStatus.NOT_READY,
                    checks={"runtime": "not_ready"},
                )
            else:
                runtime_result = await self._check(runtime)
            response = await server_readiness(runtime_result, self._state)
        if self._metrics is not None:
            self._metrics.set_ready(runtime_result.status is not ReadinessStatus.NOT_READY)
            self._metrics.observe_readiness(response.status.value, response.checks)
        self._observe(response.status)
        return response

    @asynccontextmanager
    async def monitor(self) -> AsyncIterator[None]:
        async def refresh() -> None:
            while True:
                await asyncio.sleep(30)
                await self()

        task = asyncio.create_task(refresh(), name="powercontext-readiness")
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _check(self, runtime: BuiltinRuntime) -> ReadinessResponse:
        try:
            readiness = await runtime.readiness()
        except asyncio.CancelledError:
            raise
        except Exception:
            return ReadinessResponse(
                status=ReadinessStatus.NOT_READY,
                checks={"runtime": "unavailable"},
            )
        return ReadinessResponse(
            status=ReadinessStatus(readiness.status.value),
            checks={name: str(status) for name, status in readiness.checks.items()},
        )

    def _observe(self, status: ReadinessStatus) -> None:
        if status is self._last_status:
            return
        self._last_status = status
        event, message = {
            ReadinessStatus.READY: ("server.ready", "PowerContext Server is ready"),
            ReadinessStatus.DEGRADED: ("server.degraded", "PowerContext Server is degraded"),
            ReadinessStatus.NOT_READY: ("server.not_ready", "PowerContext Server is not ready"),
        }[status]
        _log_lifecycle(event, message)


def _log_lifecycle(event: str, message: str) -> None:
    log_safely(
        logger,
        logging.INFO,
        message,
        extra={"event": event, "unit": "server"},
    )


def _log_in_memory_database_warning() -> None:
    log_safely(
        logger,
        logging.WARNING,
        "PowerContext Server is using an in-memory SQLite database; "
        "all main database data will be lost when the process stops",
        extra={"event": "server.database.in_memory", "unit": "server"},
    )


def _log_insecure_remote_http_warning() -> None:
    log_safely(
        logger,
        logging.WARNING,
        "PowerContext remote Skill Receiver cleartext HTTP opt-in is enabled; "
        "use it only on a protected private test network",
        extra={"event": "server.remote_skills.insecure_http_enabled", "unit": "server"},
    )


async def _server_capabilities(
    runtime: BuiltinRuntime,
    *,
    access_mode: Literal["disabled", "enforced"],
) -> Capabilities:
    capabilities = await runtime.capabilities()
    check_versions = ["powercontext.context-check.v1"]
    if access_mode == "enforced" and runtime.inference_protection.targets:
        check_versions.append("powercontext.context-target.v1")
    # Even a static bearer can have Scope access revoked. Only a deployment
    # without per-Scope authorization or inference checks can delegate local
    # model calls and turn-local replay to a Gateway at startup.
    if access_mode == "disabled" and runtime.inference_protection.mode == "disabled":
        check_versions.append("powercontext.gateway-independent.v1")
    return Capabilities(
        source_types=[CONTENT_SOURCE_NAME],
        artifact_families=[
            "memory",
            "atomic-memory",
            "topic-memory",
            "experience",
            "skill",
            "handoff",
            "profile",
            "prompt",
        ],
        prompts={
            key: PromptCapability.model_validate_json(value.model_dump_json())
            for key, value in capabilities.prompts.items()
        },
        memory_extraction=capabilities.memory_extraction,
        experience_generation=capabilities.experience_generation,
        managed_skill_generation=capabilities.managed_skill_generation,
        artifact_dreaming=capabilities.artifact_dreaming,
        artifact_dreaming_operations=[
            ArtifactDreamingOperationCapability.model_validate(value.model_dump())
            for value in capabilities.artifact_dreaming_operations
        ],
        external_skill_registry=capabilities.external_skill_registry,
        handoff_generation=capabilities.handoff_generation,
        search_modes=[MemorySearchMode(mode) for mode in capabilities.memory_search_modes],
        vector_backfill=_VECTOR_BACKFILL.validate_python(capabilities.vector_backfill),
        context_versions=[PreparedContextSchema(version) for version in capabilities.context_versions],
        context_protection=ContextProtectionCapabilities.model_validate({
            "check_versions": check_versions,
            "payload_versions": ["powercontext.model-json-payload.v1"],
            "reuse_versions": list(capabilities.context_reuse_versions),
            "reuse_families": list(capabilities.context_reuse_families),
            "enforcing": runtime.inference_protection.mode == "enforcing",
            "limits": {
                "payload_bytes": min(runtime.inference_protection.max_payload_bytes, MAX_CHECK_BODY_BYTES),
                "binding_bytes": runtime.context_binding_codec.max_token_bytes,
                "prepared_contexts": MAX_PREPARED_CONTEXTS,
                "dependencies": MAX_REUSE_DEPENDENCIES,
                "send_seconds": int(SEND_VALIDITY.total_seconds()),
                "correlate_seconds": int(RESPONSE_CORRELATION.total_seconds()),
                "capture_batch_sources": MAX_CAPTURE_BATCH_SOURCES,
                **(
                    {}
                    if capabilities.atomic_memory_input_tokens_limit is None
                    else {"atomic_memory_input_tokens": capabilities.atomic_memory_input_tokens_limit}
                ),
            },
        }),
    )


__all__ = [
    "create_background_metrics_app",
    "create_server_app",
]


def create_background_metrics_app(
    settings: ServerSettings,
    runtime: BuiltinRuntime | None,
    metrics: ServerMetrics,
    access_control: AccessControlService | None,
) -> FastAPI:
    """Expose infrastructure only, reusing the Server authentication/error contracts."""
    _, authentication, access, _ = _resolve_security_providers(
        settings, access_control=access_control, authentication_provider=None
    )
    middleware = [] if authentication is None else [Middleware(AuthenticationMiddleware, provider=authentication)]
    app = create_app(
        infrastructure_only=True,
        middleware=middleware,
        metrics=metrics,
        access_control=access,
        access_mode=settings.access.mode,
        authentication_provider=authentication,
    )
    app.state.application = runtime
    if settings.metrics.enabled:
        app.add_api_route("/metrics", _MetricsEndpoint(metrics), include_in_schema=False)
    return app
