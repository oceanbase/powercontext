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

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self, cast
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.middleware import Middleware

from powercontext.artifacts import ArtifactAddress, ArtifactRef, ArtifactSearchExecutionContext
from powercontext.builtin.authz import (
    AccessAction,
    AccessAuditContext,
    AccessBinding,
    AccessBindingState,
    AccessControlService,
    AccessRole,
    BuiltinAuthorizationProvider,
    CreateBinding,
    GroupRef,
    PrincipalRef,
    ResourceRef,
    bounded_idempotency_key,
)
from powercontext.builtin.authz.repository import ACCESS_TABLES, RelationalAccessRepository
from powercontext.builtin.authz.service import BindingSearchRequest
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.publication import ArtifactPublication, ArtifactPublicationRequest
from powercontext.builtin.runtime.composition import BuiltinConfigurationError
from powercontext.builtin.runtime.config import InferenceConfig, RuntimeConfig
from powercontext.http import ReadinessResponse, ReadinessStatus
from powercontext.server.app import create_app
from powercontext.server.authentication import (
    AuthenticationResult,
    ProviderReadiness,
    StaticBearerAuthenticationProvider,
)
from powercontext.server.factory import create_server_app
from powercontext.server.middleware import AuthenticationMiddleware
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, MetricsConfig, ServerSettings

ADMIN = PrincipalRef(type="service", id="admin", description="deployment administrator")
BOB = PrincipalRef(type="user", id="bob")
ALICE = PrincipalRef(type="user", id="alice")
AUDIT = AccessAuditContext(transport="test", operation="seed")


class _FailingAuthenticationProvider:
    async def authenticate(self, request) -> AuthenticationResult:
        del request
        raise RuntimeError("private-provider-detail")

    async def readiness(self) -> ProviderReadiness:
        return ProviderReadiness(ready=False)


class _ActingAuthenticationProvider:
    async def authenticate(self, request) -> AuthenticationResult:
        del request
        return AuthenticationResult(subject=BOB, actor=ADMIN, credential_id="delegated-test")

    async def readiness(self) -> ProviderReadiness:
        return ProviderReadiness(ready=True)


def test_enforced_mode_cannot_silently_start_without_authentication_or_provider(tmp_path) -> None:
    with pytest.raises(ValueError, match="injected Authentication Provider or legacy AUTH_TOKEN"):
        create_server_app(settings=ServerSettings(access=AccessControlConfig(mode="enforced")))

    scheduled = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'scheduled.db'}"),
            access=AccessControlConfig(mode="enforced"),
            runtime=RuntimeConfig(schedule_seconds=60),
            inference=InferenceConfig(generation_model="test"),
        ),
        authentication_provider=_ActingAuthenticationProvider(),
    )
    with pytest.raises(ValueError, match="BACKGROUND_PRINCIPAL_ID"), TestClient(scheduled):
        pass

    # A schedule with no runnable family is rejected at startup as well.
    unrunnable = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'unrunnable.db'}"),
            access=AccessControlConfig(mode="enforced"),
            runtime=RuntimeConfig(schedule_seconds=60),
        ),
        authentication_provider=_ActingAuthenticationProvider(),
    )
    with pytest.raises(BuiltinConfigurationError), TestClient(unrunnable):
        pass


def test_enforced_mode_uses_injected_authentication_and_builtin_access(tmp_path: Path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            access=AccessControlConfig(mode="enforced"),
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'injected-auth.db'}"),
        ),
        authentication_provider=_ActingAuthenticationProvider(),
    )

    with TestClient(app) as client:
        principal = client.get("/v1/access/me")
        protected = client.get("/v1/capabilities")

    assert principal.status_code == 200
    assert principal.json()["principal"]["id"] == "bob"
    assert principal.json()["mode"] == "enforced"
    assert protected.status_code == 403


@pytest.mark.parametrize("scheduled", [False, True])
def test_declared_background_processing_requires_identity_even_without_automatic_schedule(
    tmp_path: Path, scheduled
) -> None:
    from powercontext.builtin.runtime.config import InferenceConfig

    app = create_server_app(
        settings=ServerSettings(
            access=AccessControlConfig(mode="enforced"),
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'profile-startup.db'}"),
            inference=InferenceConfig(generation_model="test"),
            runtime=RuntimeConfig(profile_schedule_enabled=scheduled),
        ),
        authentication_provider=_ActingAuthenticationProvider(),
    )
    with pytest.raises(ValueError, match="BACKGROUND_PRINCIPAL_ID"), TestClient(app):
        pass


@pytest.mark.parametrize("background", [False, True])
def test_profile_flush_authorizes_the_actual_snapshot(tmp_path: Path, monkeypatch, background) -> None:
    from powercontext.builtin.authz import AccessDeniedError
    from powercontext.builtin.persistence.tables import BUILTIN_TABLES
    from powercontext.builtin.records import ArtifactWrite
    from powercontext.builtin.runtime.relational import RelationalContexts
    from powercontext.builtin.scope import ScopeDraft
    from powercontext.server.factory import _scheduled_profile_runner

    class Generator:
        async def generate(self, value):
            return "# Unauthorized replacement"

    async def scenario():
        async with SQLiteProfile.open(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'profile-race.db'}"),
            tables=(*BUILTIN_TABLES, *ACCESS_TABLES),
        ) as profile:
            contexts = RelationalContexts(database=profile.database)
            sid = (
                await contexts.scopes.create(ScopeDraft(title="User", summary="User", idempotency_key="user"))
            ).scope_id
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            access = AccessControlService(
                BuiltinAuthorizationProvider(repository), relationships=repository, audit=repository
            )
            await access.create_binding(
                ADMIN,
                CreateBinding(
                    subject=BOB,
                    resource=ResourceRef.scope(sid),
                    role=AccessRole.SCOPE_CONTRIBUTOR,
                    idempotency_key="bob-scope-contributor",
                ),
                context=AUDIT,
            )
            await contexts.profiles.put_policy(sid, generation_enabled=True, expected_version=0)
            await contexts.records.create_source(sid, "content", "New evidence")
            contexts.profiles.generator = Generator()
            original_flush = contexts.profiles.flush
            resource = ResourceRef.artifact(sid, family="profile", artifact_id="profile")

            async def interleaved_flush(*args, **kwargs):
                # Another request commits after entry-point checks, before the generation snapshot.
                await contexts.records.create_artifact(
                    sid, "profile", ArtifactWrite(content={"content": "# Owned by Alice"})
                )
                await access.establish_artifact_owner(
                    resource, ALICE, idempotency_key="alice-profile-owner", context=AUDIT
                )
                return await original_flush(*args, **kwargs)

            monkeypatch.setattr(contexts.profiles, "flush", interleaved_flush)
            if background:
                runner = _scheduled_profile_runner(
                    ServerSettings(access=AccessControlConfig(mode="enforced")),
                    access,
                    enabled=True,
                    legacy_static_principal=BOB,
                )
                with pytest.raises(AccessDeniedError):
                    await runner(sid, 1, contexts.profiles)
            else:
                token = "bob-token"  # noqa: S105
                async with _client(_app(access, principal=BOB, token=token, application=contexts)) as client:
                    response = await client.post(
                        "/v1/profile/flush", headers=_auth("bob-token"), json={"scope_id": sid}
                    )
                assert response.status_code == 403, response.text
            saved = await contexts.records.get_artifact(sid, "profile", "profile")
            assert saved.revision == 1
            assert saved.content["content"] == "# Owned by Alice\n"
            # A denied flush must not consume the evidence window either.
            monkeypatch.setattr(contexts.profiles, "flush", original_flush)
            result = await contexts.profiles.flush(sid)
            assert result.previous_cursor == 0

    asyncio.run(scenario())


def test_injected_authentication_takes_precedence_over_legacy_token(tmp_path: Path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr("legacy-server-secret")),
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'injected-precedence.db'}"),
        ),
        authentication_provider=_ActingAuthenticationProvider(),
    )

    with TestClient(app) as client:
        principal = client.get(
            "/v1/access/me",
            headers={"Authorization": "Bearer legacy-server-secret"},
        )
        protected = client.get(
            "/v1/capabilities",
            headers={"Authorization": "Bearer legacy-server-secret"},
        )

    assert principal.status_code == 200
    assert principal.json()["principal"]["id"] == "bob"
    assert protected.status_code == 403


def test_low_level_enforced_app_fails_closed_without_an_authorization_provider() -> None:
    async def scenario() -> None:
        async with _client(create_app(access_mode="enforced")) as client:
            readiness = await client.get("/health/ready")
            capabilities = await client.get("/v1/capabilities")

        assert readiness.status_code == 503
        assert readiness.json()["checks"]["access_provider"] == "not_ready"
        assert capabilities.status_code == 503
        assert capabilities.json()["error"]["code"] == "access_unavailable"

    asyncio.run(scenario())


@pytest.mark.parametrize("failed_check", ["authentication_provider", "access_provider"])
def test_custom_ready_probe_still_requires_healthy_security_providers(failed_check) -> None:
    async def ready_probe() -> ReadinessResponse:
        return ReadinessResponse(status=ReadinessStatus.READY, checks={"database": "ready"})

    access = AsyncMock(spec=AccessControlService)
    access.readiness.return_value = failed_check != "access_provider"
    auth = (
        _FailingAuthenticationProvider()
        if failed_check == "authentication_provider"
        else _ActingAuthenticationProvider()
    )
    app = create_app(
        readiness_probe=ready_probe,
        access_mode="enforced",
        authentication_provider=auth,
        access_control=access,
    )
    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert response.json()["checks"]["database"] == "ready"
    assert response.json()["checks"][failed_check] == "not_ready"


@pytest.mark.parametrize("stalled_check", ["authentication_provider", "access_provider"])
def test_security_timeout_at_startup_is_reported_and_recovers_without_metrics(
    tmp_path, monkeypatch, caplog, stalled_check
):
    stalled = True

    async def access_readiness(self) -> bool:
        if stalled and stalled_check == "access_provider":
            await asyncio.sleep(1)
        return True

    class Authentication(_ActingAuthenticationProvider):
        async def readiness(self) -> ProviderReadiness:
            if stalled and stalled_check == "authentication_provider":
                await asyncio.sleep(1)
            return ProviderReadiness(ready=True)

    monkeypatch.setattr(AccessControlService, "readiness", access_readiness)
    monkeypatch.setattr("powercontext.server.app._SECURITY_PROVIDER_READINESS_TIMEOUT_SECONDS", 0.02)
    app = create_server_app(
        settings=ServerSettings(
            access=AccessControlConfig(mode="enforced"),
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'auth-timeout.db'}"),
            metrics=MetricsConfig(enabled=False),
        ),
        authentication_provider=Authentication(),
    )
    with caplog.at_level(logging.INFO, logger="powercontext.server.factory"), TestClient(app) as client:
        transitions = {"server.ready", "server.degraded", "server.not_ready"}
        events = [getattr(record, "event", None) for record in caplog.records]
        assert [event for event in events if event in transitions] == ["server.not_ready"]
        assert client.get("/health/live").status_code == 200
        unavailable = client.get("/health/ready")
        assert unavailable.status_code == 503
        assert unavailable.json()["checks"][stalled_check] == "not_ready"
        stalled = False
        recovered = client.get("/health/ready")
        assert recovered.status_code == 200
        assert recovered.json()["status"] == "ready"


def test_authentication_provider_failures_use_a_stable_secret_safe_response() -> None:
    async def scenario() -> None:
        provider = _FailingAuthenticationProvider()
        app = create_app(
            authentication_provider=provider,
            middleware=(Middleware(AuthenticationMiddleware, provider=provider),),
        )
        async with _client(app) as client:
            response = await client.get("/v1/access/me", headers=_auth("never-echo-this"))

        assert response.status_code == 503
        assert response.json()["error"]["code"] == "authentication_unavailable"
        assert "private-provider-detail" not in response.text
        assert "never-echo-this" not in response.text

    asyncio.run(scenario())


def test_access_audit_time_range_filters_results_and_binds_the_cursor() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
            )
            await service.check(
                ADMIN,
                AccessAction.SCOPE_READ,
                ResourceRef.scope("scope-a"),
                context=AUDIT,
            )
            app = _app(service, principal=ADMIN, token="admin-token")  # noqa: S106 - test credential.
            now = datetime.now(UTC)
            current_range = {
                "start": (now - timedelta(days=1)).isoformat(),
                "end": (now + timedelta(days=1)).isoformat(),
            }
            payload = {
                "resource": {"type": "scope", "scope_id": "scope-a"},
                "time_range": current_range,
                "limit": 1,
            }
            async with _client(app) as client:
                first = await client.post(
                    "/v1/access/audit/list",
                    headers=_auth("admin-token"),
                    json=payload,
                )
                assert first.status_code == 200, first.json()
                assert len(first.json()["items"]) == 1
                assert first.json()["next_cursor"] is not None

                outside = await client.post(
                    "/v1/access/audit/list",
                    headers=_auth("admin-token"),
                    json=payload
                    | {
                        "time_range": {
                            "start": (now - timedelta(days=3)).isoformat(),
                            "end": (now - timedelta(days=2)).isoformat(),
                        }
                    },
                )
                assert outside.status_code == 200
                assert outside.json()["items"] == []

                changed_filter = await client.post(
                    "/v1/access/audit/list",
                    headers=_auth("admin-token"),
                    json=payload
                    | {
                        "time_range": current_range | {"start": (now - timedelta(hours=12)).isoformat()},
                        "cursor": first.json()["next_cursor"],
                    },
                )
                assert changed_filter.status_code == 422
                assert changed_filter.json()["error"]["details"] == {"reason": "cursor"}

                invalid = await client.post(
                    "/v1/access/audit/list",
                    headers=_auth("admin-token"),
                    json=payload | {"time_range": {"start": now.isoformat(), "end": now.isoformat()}},
                )
                assert invalid.status_code == 422
                assert invalid.json()["error"]["details"] == {"reason": "time-range"}

    asyncio.run(scenario())


def test_access_audit_persists_the_trusted_actor_separately_from_the_subject() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
            )
            provider = _ActingAuthenticationProvider()
            app = create_app(
                access_control=service,
                authentication_provider=provider,
                middleware=(Middleware(AuthenticationMiddleware, provider=provider),),
            )
            async with _client(app) as client:
                checked = await client.post(
                    "/v1/access/check",
                    headers=_auth("delegated-token"),
                    json={
                        "match": "all",
                        "requirements": [
                            {
                                "action": "scope.read",
                                "resource": {"type": "scope", "scope_id": "scope-a"},
                            }
                        ],
                    },
                )
                assert checked.status_code == 200

            admin_app = _app(service, principal=ADMIN, token="admin-token")  # noqa: S106 - test credential.
            async with _client(admin_app) as admin:
                audit = await admin.post(
                    "/v1/access/audit/list",
                    headers=_auth("admin-token"),
                    json={
                        "resource": {"type": "scope", "scope_id": "scope-a"},
                        "subject": {"type": "user", "id": "bob"},
                    },
                )
            assert audit.status_code == 200, audit.json()
            assert len(audit.json()["items"]) == 1
            event = audit.json()["items"][0]
            assert event["principal"] == {"type": "user", "id": "bob", "description": None}
            assert event["actor"] == {
                "type": "service",
                "id": "admin",
                "description": "deployment administrator",
            }

    asyncio.run(scenario())


def test_compound_access_check_supports_all_and_any_without_a_batch_route() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
            )
            app = _app(service, principal=ADMIN, token="admin-token")  # noqa: S106 - test credential.
            requirements = [
                {
                    "action": "server.admin",
                    "resource": {"type": "server", "deployment_id": "powercontext"},
                },
                {
                    "action": "scope.read",
                    "resource": {"type": "scope", "scope_id": "scope-a"},
                },
            ]
            async with _client(app) as client:
                all_required = await client.post(
                    "/v1/access/check",
                    headers=_auth("admin-token"),
                    json={"match": "all", "requirements": requirements},
                )
                any_required = await client.post(
                    "/v1/access/check",
                    headers=_auth("admin-token"),
                    json={"match": "any", "requirements": requirements},
                )
                removed_batch = await client.post(
                    "/v1/access/check-batch",
                    headers=_auth("admin-token"),
                    json={"checks": []},
                )

            assert all_required.status_code == 200
            assert all_required.json()["allowed"] is False
            assert [decision["allowed"] for decision in all_required.json()["decisions"]] == [True, False]
            assert any_required.status_code == 200
            assert any_required.json()["allowed"] is True
            assert any_required.json()["decisions"] == all_required.json()["decisions"]
            assert removed_batch.status_code == 404

    asyncio.run(scenario())


def test_access_requests_reject_legacy_memory_targets() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
            )
            app = _app(service, principal=ADMIN, token="admin-token")  # noqa: S106 - test credential.
            legacy = {
                "type": "artifact",
                "scope_id": "scope-a",
                "identity": {"family": "memory", "artifact_id": "memory-a"},
                "selector": {"type": "memory_entry", "entry_id": "entry-a"},
            }
            async with _client(app) as client:
                responses = [
                    await client.post(
                        "/v1/access/check",
                        headers=_auth("admin-token"),
                        json={"match": "all", "requirements": [{"action": "artifact.read", "resource": legacy}]},
                    ),
                    await client.post(
                        "/v1/access/bindings/create",
                        headers=_auth("admin-token"),
                        json={
                            "subject": {"type": "user", "id": "bob"},
                            "resource": legacy,
                            "role": "artifact.viewer",
                            "idempotency_key": "bob-legacy-memory",
                        },
                    ),
                ]
            for response in responses:
                assert response.status_code == 422, response.text
                assert response.json()["error"]["code"] == "legacy_memory_operation_unsupported"
            assert await repository.list_bindings(BindingSearchRequest(ResourceRef.server(), subject=BOB)) == ()

    asyncio.run(scenario())


def test_access_binding_replace_is_generic_and_atomic() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
            )
            original = await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=BOB,
                    resource=ResourceRef.scope("scope-a"),
                    role=AccessRole.SCOPE_VIEWER,
                    idempotency_key="scope-viewer-bob",
                ),
                context=AUDIT,
            )
            app = _app(service, principal=ADMIN, token="admin-token")  # noqa: S106 - test credential.
            async with _client(app) as client:
                response = await client.post(
                    "/v1/access/bindings/replace",
                    headers=_auth("admin-token"),
                    json={
                        "binding_id": original.binding_id,
                        "expected_version": 1,
                        "replacement": {
                            "subject": {"type": "user", "id": "alice"},
                            "reason": "transfer scope visibility",
                            "expires_at": None,
                        },
                        "idempotency_key": "replace-scope-viewer-with-alice",
                    },
                )
                removed_special_case = await client.post(
                    "/v1/access/bindings/reassign-handoff-receiver",
                    headers=_auth("admin-token"),
                    json={},
                )

            assert response.status_code == 200, response.json()
            assert response.json()["previous"]["state"] == "revoked"
            assert response.json()["previous"]["version"] == 2
            assert response.json()["current"]["subject"]["id"] == "alice"
            assert response.json()["current"]["resource"] == {
                "type": "scope",
                "scope_id": "scope-a",
            }
            assert response.json()["current"]["role"] == "scope.viewer"
            assert removed_special_case.status_code == 404

    asyncio.run(scenario())


def test_task_outcome_pre_authorization_validation_returns_safe_field_details() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
            )
            bob_bearer = "bob-token"
            payload: dict[str, Any] = {
                "scope_id": "scope-a",
                "source_id": "outcome-a",
                "outcome": {
                    "schema": "powercontext.task-outcome.v1",
                    "trust": "untrusted_observation",
                    "objective": "Review a task",
                    "status": "private-test-status",
                    "summary": "Review completed",
                    "observations": [],
                    "checks": [
                        {
                            "name": "Build",
                            "status": "passed",
                            "evidence": [],
                            "private-test-field": "private-test-value",
                        }
                    ],
                    "produced_artifacts": [{"family": "memory", "revision": 1}],
                    "remaining_work": [" "],
                },
            }
            async with _client(_app(service, principal=BOB, token=bob_bearer)) as client:
                invalid = await client.post("/v1/work/outcomes/record", headers=_auth(bob_bearer), json=payload)
                assert invalid.status_code == 422
                error = invalid.json()["error"]
                assert error["code"] == "invalid_access_request"
                assert error["details"]["errors"] == [
                    {"loc": ["body", "outcome", "status"], "type": "enum"},
                    {"loc": ["body", "outcome", "observations"], "type": "too_short"},
                    {"loc": ["body", "outcome", "checks", 0, "basis"], "type": "missing"},
                    {"loc": ["body", "outcome", "checks", 0], "type": "extra_forbidden"},
                    {"loc": ["body", "outcome", "produced_artifacts", 0, "artifact_id"], "type": "missing"},
                    {"loc": ["body", "outcome", "remaining_work", 0], "type": "string_pattern_mismatch"},
                ]
                assert "private-test-" not in invalid.text

                payload["outcome"]["observations"] = [{"text": "Build completed", "basis": "declared", "evidence": []}]
                payload["outcome"].update(status="succeeded", checks=[], produced_artifacts=[], remaining_work=[])
                denied = await client.post("/v1/work/outcomes/record", headers=_auth(bob_bearer), json=payload)
                assert denied.status_code == 403
                assert denied.json()["error"]["details"] is None

    asyncio.run(scenario())


def test_connector_checkpoint_routes_enforce_the_nested_scope_boundary() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
            )
            await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=BOB,
                    resource=ResourceRef.scope("scope-a"),
                    role=AccessRole.SCOPE_CONTRIBUTOR,
                    idempotency_key="connector-worker-scope-a",
                ),
                context=AUDIT,
            )
            binding = {
                "scope_id": "scope-a",
                "binding_id": "connector-a",
                "connector_name": "test-connector",
                "connector_version": "1",
            }
            requests = (
                ("/v1/connector-checkpoints/get", {"binding": binding}),
                (
                    "/v1/connector-checkpoints/commit",
                    {"binding": binding, "expected": None, "checkpoint": {"cursor": 1}},
                ),
            )

            contributor_app = _app(service, principal=BOB, token="bob-token")  # noqa: S106 - test credential.
            denied_app = _app(service, principal=ALICE, token="alice-token")  # noqa: S106 - test credential.
            async with _client(contributor_app) as contributor, _client(denied_app) as denied:
                for path, payload in requests:
                    authorized = await contributor.post(path, headers=_auth("bob-token"), json=payload)
                    unauthorized = await denied.post(path, headers=_auth("alice-token"), json=payload)
                    assert authorized.status_code == 503
                    assert authorized.json()["error"]["code"] == "runtime_not_ready"
                    assert unauthorized.status_code == 403

    asyncio.run(scenario())


def test_standard_skill_lifecycle_routes_enforce_access_before_runtime() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
            )
            await service.establish_artifact_owner(
                ResourceRef.artifact("scope-a", family="skill", artifact_id="skill-a"),
                ADMIN,
                idempotency_key="owner-skill-a-lifecycle",
                context=AUDIT,
            )
            app = _app(service, principal=BOB, token="bob-token")  # noqa: S106 - test credential.
            artifact = {"family": "skill", "artifact_id": "skill-a", "revision": 1}
            requests = (
                ("/v1/skill/library", {"scope_id": "scope-a"}),
                (
                    "/v1/skill/lifecycle",
                    {
                        "scope_id": "scope-a",
                        "artifact_id": "skill-a",
                        "expected_generation": 0,
                        "lifecycle_state": "active",
                    },
                ),
                (
                    "/v1/skill/usage",
                    {
                        "scope_id": "scope-a",
                        "observation_id": "usage-a",
                        "skill_ref": artifact,
                        "package_digest": f"sha256:{'a' * 64}",
                        "target_id": "codex-project",
                        "selected": True,
                        "invoked": "true",
                        "validation": "passed",
                        "outcome": "success",
                    },
                ),
                ("/v1/skill/remote/targets", {"scope_id": "scope-a"}),
                (
                    "/v1/skill/remote/publication/publish",
                    {
                        "scope_id": "scope-a",
                        "target_id": "target-a",
                        "artifact": artifact,
                        "expected_generation": 0,
                    },
                ),
            )
            async with _client(app) as client:
                for path, payload in requests:
                    response = await client.post(path, headers=_auth("bob-token"), json=payload)
                    assert response.status_code == 403, (path, response.json())
                    assert response.json()["error"]["code"] == "forbidden"

    asyncio.run(scenario())


class _HandoffShareability:
    def for_scope(self, scope_id: str) -> Self:
        del scope_id
        return self

    async def revision(self, artifact) -> object:
        del artifact
        return object()


class _ArtifactPublicationApplication:
    def __init__(self, target_artifact_id: str = "published-skill") -> None:
        self.requests: list[ArtifactPublicationRequest] = []
        self._target_artifact_id = target_artifact_id

    async def publish(self, request: ArtifactPublicationRequest) -> ArtifactPublication:
        self.requests.append(request)
        return ArtifactPublication(
            source=request.source,
            target=ArtifactAddress(
                scope_id=request.target_scope_id,
                artifact=ArtifactRef(
                    family=request.source.artifact.family, artifact_id=self._target_artifact_id, revision=1
                ),
            ),
            content_digest="0" * 64,
        )


def test_access_api_and_handoff_pep_enforce_exact_receiver_visibility() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
            )
            handoff = ResourceRef.artifact("scope-a", family="handoff", artifact_id="handoff-a")
            await service.establish_artifact_owner(
                handoff,
                ADMIN,
                idempotency_key="owner-handoff-a",
                context=AUDIT,
            )
            await service.establish_artifact_owner(
                ResourceRef.artifact("scope-a", family="handoff", artifact_id="handoff-b"),
                ADMIN,
                idempotency_key="owner-handoff-b",
                context=AUDIT,
            )
            await service.establish_artifact_owner(
                ResourceRef.artifact("scope-a", family="handoff", artifact_id="handoff"),
                ADMIN,
                idempotency_key="owner-default-handoff",
                context=AUDIT,
            )
            admin_app = _app(
                service,
                principal=ADMIN,
                token="admin-token",  # noqa: S106 - test credential.
                application=SimpleNamespace(handoff=_HandoffShareability()),
            )
            async with _client(admin_app) as admin:
                readiness = await admin.get("/health/ready")
                assert readiness.status_code == 200
                readiness_checks = readiness.json()["checks"]
                assert readiness_checks["access_mode"] == "enforced"
                assert readiness_checks["access_provider"] == "ready"
                assert readiness_checks["access_resource_kinds"] == "server,scope,artifact"
                principal = await admin.get("/v1/access/me", headers=_auth("admin-token"))
                assert principal.status_code == 200
                assert principal.json()["principal"] == {
                    "type": "service",
                    "id": "admin",
                    "description": "deployment administrator",
                }
                assert principal.json()["mode"] == "enforced"
                assert principal.json()["resource_kinds"] == ["server", "scope", "artifact"]
                assert {
                    profile["family"] for profile in principal.json()["artifact_families"] if profile["enabled"]
                } == {
                    "atomic-memory",
                    "handoff",
                    "memory",
                    "experience",
                    "profile",
                    "skill",
                    "prompt",
                }
                roles = await admin.post(
                    "/v1/access/roles/list",
                    headers=_auth("admin-token"),
                    json={"resource_type": "artifact", "family": "skill"},
                )
                assert roles.status_code == 200
                assert {item["role"] for item in roles.json()["items"]} == {
                    "artifact.owner",
                    "artifact.viewer",
                }
                assert all(item["artifact_families"] == ["skill"] for item in roles.json()["items"])
                role_cardinalities = {item["role"]: item["cardinality"] for item in roles.json()["items"]}
                assert role_cardinalities == {
                    "artifact.owner": "one_per_resource",
                    "artifact.viewer": "many_per_resource",
                }
                created = await admin.post(
                    "/v1/access/bindings/create",
                    headers=_auth("admin-token"),
                    json={
                        "subject": {"type": "user", "id": "bob", "description": "forged directory name"},
                        "resource": {
                            "type": "artifact",
                            "scope_id": "scope-a",
                            "identity": {"family": "handoff", "artifact_id": "handoff-a"},
                            "selector": None,
                        },
                        "role": "handoff.receiver",
                        "idempotency_key": "handoff-a-to-bob",
                    },
                )
                assert created.status_code == 201
                assert created.json()["policy_revision"]
                assert created.json()["subject"] == {"type": "user", "id": "bob", "description": None}

            bob_app = _app(service, principal=BOB, token="bob-token")  # noqa: S106 - test credential.
            async with _client(bob_app) as bob:
                exact = {
                    "type": "artifact",
                    "scope_id": "scope-a",
                    "identity": {"family": "handoff", "artifact_id": "handoff-a"},
                    "selector": None,
                }
                decision = await bob.post(
                    "/v1/access/check",
                    headers=_auth("bob-token"),
                    json={
                        "match": "all",
                        "requirements": [{"action": "handoff.acknowledge", "resource": exact}],
                    },
                )
                assert decision.status_code == 200
                assert decision.json()["allowed"] is True
                assert decision.json()["decisions"][0]["allowed"] is True

                resources = await bob.post(
                    "/v1/access/resources/list",
                    headers=_auth("bob-token"),
                    json={"action": "artifact.read", "resource_type": "artifact", "family": "handoff"},
                )
                assert resources.status_code == 200
                assert resources.json()["items"] == [exact]
                assert resources.json()["total"] == 1

                denied = await bob.post(
                    "/v1/handoff/continue",
                    headers=_auth("bob-token"),
                    json={
                        "scope_id": "scope-a",
                        "selection": "exact",
                        "revision": {"family": "handoff", "artifact_id": "handoff-b", "revision": 1},
                    },
                )
                assert denied.status_code == 403, denied.json()
                assert denied.json()["error"]["code"] == "forbidden"

                latest = await bob.post(
                    "/v1/handoff/continue",
                    headers=_auth("bob-token"),
                    json={"scope_id": "scope-a", "selection": "latest"},
                )
                assert latest.status_code == 403

                allowed_to_runtime_boundary = await bob.post(
                    "/v1/handoff/continue",
                    headers=_auth("bob-token"),
                    json={
                        "scope_id": "scope-a",
                        "selection": "exact",
                        "revision": {"family": "handoff", "artifact_id": "handoff-a", "revision": 3},
                    },
                )
                assert allowed_to_runtime_boundary.status_code == 503
                assert allowed_to_runtime_boundary.json()["error"]["code"] == "runtime_not_ready"

                cannot_delegate = await bob.post(
                    "/v1/access/bindings/create",
                    headers=_auth("bob-token"),
                    json={
                        "subject": {"type": "user", "id": "alice"},
                        "resource": exact,
                        "role": "handoff.viewer",
                        "idempotency_key": "bob-cannot-delegate",
                    },
                )
                assert cannot_delegate.status_code == 403

                unauthenticated = await bob.get("/v1/access/me")
                assert unauthenticated.status_code == 401

    asyncio.run(scenario())


def test_artifact_publication_requires_logical_share_and_target_scope_admin() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
            )
            skill = ResourceRef.artifact("scope-a", family="skill", artifact_id="skill-a")
            await service.establish_artifact_owner(
                skill,
                BOB,
                idempotency_key="owner-skill-a",
                context=AUDIT,
            )
            await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=BOB,
                    resource=ResourceRef.scope("scope-b"),
                    role=AccessRole.SCOPE_ADMIN,
                    idempotency_key="bob-target-scope-admin",
                ),
                context=AUDIT,
            )
            await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=ALICE,
                    resource=skill,
                    role=AccessRole.ARTIFACT_VIEWER,
                    idempotency_key="alice-skill-viewer",
                ),
                context=AUDIT,
            )
            await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=ALICE,
                    resource=ResourceRef.scope("scope-b"),
                    role=AccessRole.SCOPE_ADMIN,
                    idempotency_key="alice-target-scope-admin",
                ),
                context=AUDIT,
            )
            publications = _ArtifactPublicationApplication()
            application = SimpleNamespace(publications=publications)
            bob_provider = StaticBearerAuthenticationProvider("bob-token", BOB)
            bob_app = create_app(
                application=application,
                access_control=service,
                authentication_provider=bob_provider,
                middleware=(Middleware(AuthenticationMiddleware, provider=bob_provider),),
            )
            payload = {
                "source": {
                    "scope_id": "scope-a",
                    "artifact": {"family": "skill", "artifact_id": "skill-a", "revision": 7},
                },
                "target_scope_id": "scope-b",
                "idempotency_key": "publish-skill-a-r7",
            }
            async with _client(bob_app) as bob:
                published = await bob.post(
                    "/v1/artifact-publications",
                    headers=_auth("bob-token"),
                    json=payload,
                )
                assert published.status_code == 201, published.json()
                assert published.json()["source"] == payload["source"]
                assert publications.requests[0].source.artifact.revision == 7
                target_artifact_id = published.json()["target"]["artifact"]["artifact_id"]
                target_resource = ResourceRef.artifact(
                    "scope-b",
                    family="skill",
                    artifact_id=target_artifact_id,
                )
                target_owner = await service.artifact_owner(target_resource)
                assert target_owner is not None
                assert target_owner.owner == BOB
                assert target_owner.idempotency_key == bounded_idempotency_key(
                    "skill-owner", "scope-b", target_artifact_id
                )
                assert (
                    await service.check(
                        BOB,
                        AccessAction.ARTIFACT_WRITE,
                        target_resource,
                        context=AUDIT,
                    )
                ).allowed
                repeated = await bob.post(
                    "/v1/artifact-publications",
                    headers=_auth("bob-token"),
                    json=payload,
                )
                assert repeated.status_code == 201, repeated.json()
                assert await service.artifact_owner(target_resource) == target_owner

            alice_provider = StaticBearerAuthenticationProvider("alice-token", ALICE)
            alice_app = create_app(
                application=application,
                access_control=service,
                authentication_provider=alice_provider,
                middleware=(Middleware(AuthenticationMiddleware, provider=alice_provider),),
            )
            async with _client(alice_app) as alice:
                denied = await alice.post(
                    "/v1/artifact-publications",
                    headers=_auth("alice-token"),
                    json=payload,
                )
                assert denied.status_code == 403
            assert len(publications.requests) == 2

    asyncio.run(scenario())


def test_artifact_publication_retry_accepts_legacy_key_for_same_owner_only() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
            )
            skill = ResourceRef.artifact("scope-a", family="skill", artifact_id="skill-a")
            await service.establish_artifact_owner(
                skill,
                BOB,
                idempotency_key="owner-skill-a",
                context=AUDIT,
            )
            for principal, key in ((BOB, "bob-target-admin"), (ALICE, "alice-target-admin")):
                await service.create_binding(
                    ADMIN,
                    CreateBinding(
                        subject=principal,
                        resource=ResourceRef.scope("scope-b"),
                        role=AccessRole.SCOPE_ADMIN,
                        idempotency_key=key,
                    ),
                    context=AUDIT,
                )
            await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=ALICE,
                    resource=ResourceRef.scope("scope-a"),
                    role=AccessRole.SCOPE_ADMIN,
                    idempotency_key="alice-source-admin",
                ),
                context=AUDIT,
            )
            target_resource = ResourceRef.artifact("scope-b", family="skill", artifact_id="published-skill")
            legacy_owner = await service.establish_artifact_owner(
                target_resource,
                BOB,
                idempotency_key="artifact-publication-owner:published-skill",
                context=AUDIT,
            )
            publications = _ArtifactPublicationApplication()
            application = SimpleNamespace(publications=publications)
            payload = {
                "source": {
                    "scope_id": "scope-a",
                    "artifact": {"family": "skill", "artifact_id": "skill-a", "revision": 7},
                },
                "target_scope_id": "scope-b",
                "idempotency_key": "publish-skill-a-r7",
            }

            bob_provider = StaticBearerAuthenticationProvider("bob-token", BOB)
            bob_app = create_app(
                application=application,
                access_control=service,
                authentication_provider=bob_provider,
                middleware=(Middleware(AuthenticationMiddleware, provider=bob_provider),),
            )
            async with _client(bob_app) as bob:
                repeated = await bob.post(
                    "/v1/artifact-publications",
                    headers=_auth("bob-token"),
                    json=payload,
                )
                assert repeated.status_code == 201, repeated.json()
                assert await service.artifact_owner(target_resource) == legacy_owner

            alice_provider = StaticBearerAuthenticationProvider("alice-token", ALICE)
            alice_app = create_app(
                application=application,
                access_control=service,
                authentication_provider=alice_provider,
                middleware=(Middleware(AuthenticationMiddleware, provider=alice_provider),),
            )
            async with _client(alice_app) as alice:
                conflict = await alice.post(
                    "/v1/artifact-publications",
                    headers=_auth("alice-token"),
                    json=payload,
                )
                assert conflict.status_code == 409, conflict.json()
                assert conflict.json()["error"]["code"] == "artifact-owner"
                assert await service.artifact_owner(target_resource) == legacy_owner

            unrelated_target = ResourceRef.artifact("scope-b", family="skill", artifact_id="unrelated-skill")
            unrelated_owner = await service.establish_artifact_owner(
                unrelated_target,
                BOB,
                idempotency_key="unrelated-owner-key",
                context=AUDIT,
            )
            unrelated_publications = _ArtifactPublicationApplication("unrelated-skill")
            unrelated_app = create_app(
                application=SimpleNamespace(publications=unrelated_publications),
                access_control=service,
                authentication_provider=bob_provider,
                middleware=(Middleware(AuthenticationMiddleware, provider=bob_provider),),
            )
            async with _client(unrelated_app) as bob:
                unrelated_conflict = await bob.post(
                    "/v1/artifact-publications",
                    headers=_auth("bob-token"),
                    json=payload,
                )
                assert unrelated_conflict.status_code == 409, unrelated_conflict.json()
                assert unrelated_conflict.json()["error"]["code"] == "artifact-owner"
                assert await service.artifact_owner(unrelated_target) == unrelated_owner

    asyncio.run(scenario())


@pytest.mark.parametrize("access_mode", ["enforced", "disabled"])
def test_artifact_search_uses_path_scope_permission_without_unrelated_owner_checks(access_mode) -> None:
    group = GroupRef(type="group", id="search-group")

    class Provider(_ActingAuthenticationProvider):
        async def authenticate(self, request) -> AuthenticationResult:
            return AuthenticationResult(subject=BOB, actor=ADMIN, subject_groups=(group,))

    class Application:
        def __init__(self) -> None:
            self.records = self.artifacts = self
            self.scope_id = ""
            self.reads: list[str] = []
            self.contexts: list[ArtifactSearchExecutionContext | None] = []

        def for_scope(self, scope_id: str):
            self.scope_id = scope_id
            return self

        async def logical_artifacts(self):
            return (SimpleNamespace(family="skill", artifact_id="pending", entry_id=None),)

        async def search(self, family, payload, *, execution_context: ArtifactSearchExecutionContext | None = None):
            self.reads.append(self.scope_id)
            self.contexts.append(execution_context)
            return SimpleNamespace(matches=(), artifacts=())

    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository), relationships=repository, audit=repository
            )
            await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=BOB,
                    resource=ResourceRef.scope("scope-a"),
                    role=AccessRole.SCOPE_VIEWER,
                    idempotency_key="search-viewer",
                ),
                context=AUDIT,
            )
            application = Application()
            provider = Provider()
            app = create_app(
                application=cast(Any, application),
                access_control=service,
                access_mode=access_mode,
                authentication_provider=provider,
                middleware=(Middleware(AuthenticationMiddleware, provider=provider),),
            )
            path = "/v1/scopes/scope-a/artifacts/custom-family/search"
            async with _client(app) as client:
                denied = await client.post(
                    path.replace("scope-a", "scope-b"), headers=_auth("search-token"), json={"query": "x"}
                )
                injected = await client.post(
                    path, headers=_auth("search-token"), json={"query": "x", "scope_id": "scope-b"}
                )
                assert denied.status_code == 403
                assert injected.status_code == 422
                ready = await client.post(path, headers=_auth("search-token"), json={"query": "x"})
                assert ready.status_code == 200
                assert ready.json() == {"results": []}
                assert application.reads == ["scope-a"]
                context = application.contexts[0]
                assert context is not None
                assert context.principal == BOB
                assert context.access is service
                assert context.trusted_local is False
                assert context.audit.actor == ADMIN
                assert context.audit.subject_groups == (group,)
                assert context.audit.operation == "search_artifacts"
                assert context.audit.transport == "http"
                assert context.audit.request_id == ready.headers["x-powercontext-request-id"]

    asyncio.run(scenario())


def test_enforced_access_reports_generation_body_shape_errors() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
            )
            app = _app(service, principal=ADMIN, token="admin-token")  # noqa: S106 - test credential.
            async with _client(app) as client:
                for payload, location in (
                    (
                        {
                            "scope_id": "scope-a",
                            "source_refs": [],
                            "artifact_refs": [],
                            "target": {"kind": "experience", "scope_id": "scope-a"},
                        },
                        ["body", "target", "family"],
                    ),
                    (
                        {
                            "scope_id": "scope-a",
                            "source_refs": [],
                            "artifact_refs": [
                                {"family": "experience", "artifact_id": "artifact-a", "revision": 1, "kind": "x"}
                            ],
                        },
                        ["body", "artifact_refs", 0, "kind"],
                    ),
                ):
                    response = await client.post("/v1/experience/generate", headers=_auth("admin-token"), json=payload)

                    assert response.status_code == 422, response.text
                    body = response.json()
                    assert body["error"]["code"] == "invalid_request"
                    assert any(error["loc"] == location for error in body["error"]["details"]["errors"])

    asyncio.run(scenario())


def _app(service: AccessControlService, *, principal: PrincipalRef, token: str, application=None):
    provider = StaticBearerAuthenticationProvider(token, principal)
    return create_app(
        application=application,
        access_control=service,
        authentication_provider=provider,
        middleware=(Middleware(AuthenticationMiddleware, provider=provider),),
    )


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _seed_admin(repository: RelationalAccessRepository) -> None:
    await repository.create_binding(
        AccessBinding(
            binding_id="seed-admin",
            subject=ADMIN,
            resource=ResourceRef.server(),
            role=AccessRole.SERVER_ADMIN,
            granted_by=ADMIN,
            reason="test bootstrap",
            created_at=datetime.now(UTC),
            expires_at=None,
            state=AccessBindingState.ACTIVE,
            version=1,
            policy_revision="pending",
            idempotency_key="seed-admin",
        )
    )
