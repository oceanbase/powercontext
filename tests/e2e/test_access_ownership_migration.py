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

"""Public regressions for the supported Access enforcement switch (#2299).

Data accepted while Access was disabled stays readable but immutable after
switching to enforced mode until an administrator migrates the missing
ownership data. These tests keep the switch flow honest: pre-switch inventory,
explicit attribution, idempotent application, preserved denials for
unauthorized identities, and conflict reporting.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from pydantic import SecretStr
from starlette.middleware import Middleware
from typer.testing import CliRunner

from powercontext.builtin.authz import (
    AccessAction,
    AccessAuditContext,
    AccessConflictError,
    AccessControlService,
    AccessRole,
    AccessUnavailableError,
    BindingSearchRequest,
    PrincipalRef,
    ResourceRef,
    bounded_idempotency_key,
)
from powercontext.builtin.authz.composition import open_builtin_access_control
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import RuntimeConfig
from powercontext.builtin.scope import ScopeApplication, ScopeDraft
from powercontext.cli.app import create_cli
from powercontext.server.app import create_app
from powercontext.server.authentication import AuthenticationResult, ProviderReadiness
from powercontext.server.factory import create_server_app
from powercontext.server.middleware import AuthenticationMiddleware
from powercontext.server.ownership import ArtifactOwnershipGap, apply_ownership_migration
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, McpConfig, MetricsConfig, ServerSettings

ADMIN = PrincipalRef(type="service", id="admin")
SERVER_TOKEN = PrincipalRef(type="service", id="server-token")
AGENT = PrincipalRef(type="user", id="agent")
DEPLOYMENT = "ownership-migration"


class _Authentication:
    async def authenticate(self, request):
        identity = request.headers.get("authorization", "Bearer admin").removeprefix("Bearer ")
        subject = (
            ADMIN
            if identity == "admin"
            else SERVER_TOKEN
            if identity == "server-token"
            else PrincipalRef(type="user", id=identity)
        )
        return AuthenticationResult(subject=subject)

    async def readiness(self):
        return ProviderReadiness(ready=True)


def _settings(database: SQLiteConfig, mode: Literal["disabled", "enforced"]) -> ServerSettings:
    return ServerSettings(
        database=database,
        runtime=RuntimeConfig(
            artifact_processing_families=(),
            atomic_memory_preview_signing_secret=SecretStr("ownership-migration-test-signing-key"),
        ),
        access=AccessControlConfig(mode=mode, deployment_id=DEPLOYMENT),
        mcp=McpConfig(enabled=False),
        metrics=MetricsConfig(enabled=False),
    )


def checked(response: httpx.Response, expected: int) -> dict[str, Any]:
    data = response.json()
    assert response.status_code == expected, data
    return data


async def _create_legacy_data(client: httpx.AsyncClient) -> tuple[str, str, dict[str, Any]]:
    scope = checked(
        await client.post(
            "/v1/scopes",
            json={"title": "Legacy scope", "summary": "Created before enforcement", "idempotency_key": "legacy"},
        ),
        201,
    )["scope_id"]
    artifact = checked(
        await client.post(
            f"/v1/scopes/{scope}/artifacts",
            json={"family": "atomic-memory", "content": {"kind": "fact", "text": "Existing fact."}},
        ),
        201,
    )
    source = checked(
        await client.post(
            "/v1/sources/content",
            json={"scope_id": scope, "source_id": "legacy-source", "content": "A test passed."},
        ),
        202,
    )["source"]
    candidate = checked(
        await client.post(
            "/v1/experience/propose",
            json={
                "scope_id": scope,
                "source_refs": [source],
                "artifact_refs": [],
                "proposal": {
                    "situation": "API changes.",
                    "action": "Run tests.",
                    "outcome": "Tests pass.",
                    "lesson": "Run tests before delivery.",
                },
            },
        ),
        201,
    )
    return scope, f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact['artifact_id']}", candidate


@pytest.mark.parametrize("profile_owner", [None, "server-token", "other", "revoked"])
@pytest.mark.parametrize("scope_length", [None, 220, 256])
def test_background_plan_accounts_for_static_preset_without_granting_bindings(
    tmp_path: Path, profile_owner: str | None, scope_length: int | None
) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{(tmp_path / 'static-background.db').as_posix()}")
        app = create_server_app(settings=_settings(database, "disabled"))
        async with app.router.lifespan_context(app):
            scopes = (
                app.state.application.scopes
                if scope_length is None
                else ScopeApplication(app.state.application.primary_database, id_factory=lambda: "s" * scope_length)
            )
            scope = await scopes.create(
                ScopeDraft(title="Legacy", summary="No static bindings", idempotency_key="static-background")
            )
            if profile_owner in {"server-token", "other"}:
                from powercontext.builtin.records import ArtifactWrite

                await app.state.application.records.for_scope(scope.scope_id).create_artifact(
                    "profile", ArtifactWrite(content={"content": "# Legacy profile"})
                )
        settings = _settings(database, "enforced").model_copy(
            update={"auth": BearerAuthConfig(token=SecretStr("static-test-token"))}
        )
        app = create_server_app(settings=settings)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                headers={"Authorization": "Bearer static-test-token"},
            ) as client,
        ):
            # SQLite normally accepts oversized VARCHAR values. Enforce the strict
            # relationship-key limit here without claiming a native MySQL run.
            with sqlite3.connect(tmp_path / "static-background.db") as connection:
                connection.execute(
                    "CREATE TRIGGER reject_oversized_static_key BEFORE INSERT ON pc_access_relationships "
                    "WHEN length(NEW.idempotency_key) > 255 "
                    "BEGIN SELECT RAISE(ABORT, 'idempotency_key too long'); END"
                )
            access = app.state.access_control
            context = AccessAuditContext(transport="background", operation="test.background")
            if profile_owner in {"server-token", "other"}:
                await access.establish_artifact_owner(
                    ResourceRef.artifact(scope.scope_id, family="profile", artifact_id="profile"),
                    PrincipalRef(type="service", id=profile_owner),
                    idempotency_key="static-profile-owner",
                    context=context,
                )
            resource = ResourceRef.scope(scope.scope_id)
            if profile_owner == "revoked":
                checked(
                    await client.post(f"/v1/scopes/{scope.scope_id}/sources", json={"content": "Initialize preset."}),
                    201,
                )
                bindings = await access.list_bindings(
                    SERVER_TOKEN,
                    BindingSearchRequest(management_resource=resource, role=AccessRole.SCOPE_CONTRIBUTOR),
                    context=context,
                )
                (binding,) = bindings.items
                await access.revoke_binding(
                    SERVER_TOKEN,
                    binding.binding_id,
                    expected_version=binding.version,
                    idempotency_key="revoke-static",
                    context=context,
                )
            assert not (
                await access.check(SERVER_TOKEN, AccessAction.SCOPE_CONTRIBUTE, resource, context=context)
            ).allowed
            for principal, gaps in (("server-token", int(profile_owner in {"other", "revoked"})), ("other-worker", 1)):
                plan = checked(
                    await client.post(
                        "/v1/access/ownership/plan",
                        json={
                            "scope_ids": [scope.scope_id],
                            "background_principal": {"type": "service", "id": principal},
                        },
                    ),
                    200,
                )
                assert len(plan["background"]) == gaps
            assert not (
                await access.check(SERVER_TOKEN, AccessAction.SCOPE_CONTRIBUTE, resource, context=context)
            ).allowed
            written = await client.post(
                f"/v1/scopes/{scope.scope_id}/sources", json={"content": "Exercise the actual static bootstrap."}
            )
            assert written.status_code == (403 if profile_owner == "revoked" else 201), written.text
            decision = await access.check(SERVER_TOKEN, AccessAction.SCOPE_CONTRIBUTE, resource, context=context)
            assert decision.allowed == (profile_owner != "revoked")
            after = checked(
                await client.post(
                    "/v1/access/ownership/plan",
                    json={
                        "scope_ids": [scope.scope_id],
                        "background_principal": {"type": "service", "id": "server-token"},
                    },
                ),
                200,
            )
            assert len(after["background"]) == int(profile_owner in {"other", "revoked"})

    asyncio.run(scenario())


def test_migration_inventories_published_handoff_identities(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{(tmp_path / 'published.db').as_posix()}")
        app = create_server_app(settings=_settings(database, "disabled"))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            scope, _, _ = await _create_legacy_data(client)
            original = checked(
                await client.post(
                    f"/v1/scopes/{scope}/artifacts",
                    json={
                        "family": "handoff",
                        "content": {
                            "schema": "powercontext.handoff.v1",
                            "objective": "Completed task.",
                            "state": [
                                {
                                    "text": "Verified task state.",
                                    "citations": [
                                        {
                                            "kind": "source",
                                            "source_ref": {"name": "content", "source_id": "legacy-source"},
                                        }
                                    ],
                                }
                            ],
                            "disposition": "complete",
                            "next_action": None,
                            "omissions": [],
                        },
                    },
                ),
                201,
            )
            target = checked(
                await client.post(
                    "/v1/scopes", json={"title": "Target", "summary": "Copies", "idempotency_key": "copy-target"}
                ),
                201,
            )["scope_id"]
            for key in ("first-copy", "second-copy"):
                checked(
                    await client.post(
                        "/v1/artifact-publications",
                        json={
                            "source": {
                                "scope_id": scope,
                                "artifact": {
                                    "family": "handoff",
                                    "artifact_id": "handoff",
                                    "revision": original["revision"],
                                },
                            },
                            "target_scope_id": target,
                            "idempotency_key": key,
                        },
                    ),
                    201,
                )
            records = await app.state.application.records.for_scope(target).logical_artifacts()
            identities = {record.artifact_id for record in records if record.family == "handoff"}
            assert len(identities) == 2 and all(identity.startswith("pub_") for identity in identities)
        async with _enforced_server(database, tmp_path) as (client, access):
            plan = checked(await client.post("/v1/access/ownership/plan", json={"scope_ids": [target]}), 200)
            assert {item["artifact_id"] for item in plan["scopes"][0]["artifact_gaps"]} == identities
            payload = {"scope_ids": [target], "owner": {"type": ADMIN.type, "id": ADMIN.id}}
            preview = checked(await client.post("/v1/access/ownership/apply", json={**payload, "dry_run": True}), 200)
            applied = checked(await client.post("/v1/access/ownership/apply", json=payload), 200)
            assert preview["applied"] == applied["applied"]
            assert applied["conflicts"] == []
            for identity in identities:
                resource = ResourceRef.artifact(target, family="handoff", artifact_id=identity)
                relation = await access.artifact_owner(resource)
                assert relation is not None and relation.owner == ADMIN
                await access.require(
                    ADMIN,
                    AccessAction.ARTIFACT_WRITE,
                    resource,
                    context=AccessAuditContext(transport="http", operation="test.migrated-handoff"),
                )
            repeated = checked(await client.post("/v1/access/ownership/apply", json=payload), 200)
            assert repeated["applied"] == [] and repeated["conflicts"] == []

    asyncio.run(scenario())


@pytest.mark.parametrize("static_token", [False, True])
@pytest.mark.parametrize("scope_length", [None, 220, 256])
def test_offline_background_plan_uses_configured_static_preset_without_grants(
    tmp_path: Path, static_token: bool, scope_length: int | None
) -> None:
    from powercontext.server.cli import app as server_cli

    database = SQLiteConfig(url=f"sqlite+aiosqlite:///{(tmp_path / 'offline-static.db').as_posix()}")

    async def seed() -> str:
        app = create_server_app(settings=_settings(database, "disabled"))
        async with app.router.lifespan_context(app):
            scopes = (
                app.state.application.scopes
                if scope_length is None
                else ScopeApplication(app.state.application.primary_database, id_factory=lambda: "s" * scope_length)
            )
            scope = await scopes.create(
                ScopeDraft(title="Legacy", summary="Static preview", idempotency_key="offline-static")
            )
            return scope.scope_id

    scope_id = asyncio.run(seed())
    environment = tmp_path / "offline-static.env"
    environment.write_text(
        f"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nPOWERCONTEXT_SERVER_DATABASE_URL={database.url}\n"
        f"POWERCONTEXT_SERVER_ACCESS_MODE={'enforced' if static_token else 'disabled'}\n"
        f"POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID={DEPLOYMENT}\n"
        "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES=[]\n"
        + ("POWERCONTEXT_SERVER_AUTH_TOKEN=static-test-token\n" if static_token else ""),
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        create_cli([server_cli]),
        [
            "server",
            "access-ownership-migrate",
            "--env-file",
            str(environment),
            "--action",
            "plan",
            "--scope-id",
            scope_id,
            "--background-principal",
            "service:server-token",
        ],
    )
    assert result.exit_code == 0, result.output
    assert len(json.loads(result.output)["background"]) == (0 if static_token else 1)

    async def verify() -> None:
        async with open_builtin_access_control(database, deployment_id=DEPLOYMENT) as access:
            decision = await access.check(
                SERVER_TOKEN,
                AccessAction.SCOPE_CONTRIBUTE,
                ResourceRef.scope(scope_id),
                context=AccessAuditContext(transport="background", operation="test.offline-static"),
            )
            assert not decision.allowed

    asyncio.run(verify())


def test_disabled_data_becomes_mutable_again_after_ownership_migration(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'migration.db'}")

        app = create_server_app(
            settings=_settings(database, "disabled"),
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            scope, artifact_path, candidate = await _create_legacy_data(client)
            plan = checked(
                await client.post("/v1/access/ownership/plan", json={"scope_ids": [scope]}),
                200,
            )
            assert plan["mode"] == "disabled"
            scope_plan = next(item for item in plan["scopes"] if item["scope_id"] == scope)
            assert [gap["family"] for gap in scope_plan["artifact_gaps"]] == ["atomic-memory"]
            assert [gap["candidate_id"] for gap in scope_plan["candidate_gaps"]] == [candidate["candidate_id"]]
            background_without_store = await client.post(
                "/v1/access/ownership/plan",
                json={"scope_ids": [scope], "background_principal": {"type": "service", "id": "future-worker"}},
            )
            assert background_without_store.status_code == 503
            assert background_without_store.json()["error"]["code"] == "relationship_management_unavailable"
            apply_while_disabled = await client.post(
                "/v1/access/ownership/apply",
                json={"owner": {"type": "service", "id": "admin"}, "scope_ids": [scope]},
            )
            assert apply_while_disabled.status_code == 503
            assert apply_while_disabled.json()["error"]["code"] == "ownership_migration_unavailable"

        async with open_builtin_access_control(
            database, bootstrap_administrators=(ADMIN,), deployment_id=DEPLOYMENT
        ) as access:
            app = create_server_app(
                settings=_settings(database, "enforced"),
                authentication_provider=_Authentication(),
                access_control=access,
            )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
            ):
                headers = {"Authorization": "Bearer admin"}
                artifact_headers = {**headers, "If-Match": '"revision:1"'}
                assert (
                    await client.put(
                        artifact_path,
                        headers=artifact_headers,
                        json={"content": {"kind": "fact", "text": "Updated fact."}},
                    )
                ).status_code == 403
                assert (
                    await client.post(
                        "/v1/candidates/approve",
                        headers=headers,
                        json={
                            "scope_id": scope,
                            "candidate_id": candidate["candidate_id"],
                            "expected_version": candidate["version"],
                        },
                    )
                ).status_code == 503

                plan = checked(
                    await client.post("/v1/access/ownership/plan", headers=headers, json={"scope_ids": [scope]}),
                    200,
                )
                scope_plan = next(item for item in plan["scopes"] if item["scope_id"] == scope)
                assert [gap["family"] for gap in scope_plan["artifact_gaps"]] == ["atomic-memory"]

                background_plan = checked(
                    await client.post(
                        "/v1/access/ownership/plan",
                        headers=headers,
                        json={
                            "scope_ids": [scope],
                            "background_principal": {"type": "service", "id": "background-worker"},
                        },
                    ),
                    200,
                )
                assert [gap["scope_id"] for gap in background_plan["background"]] == [scope]
                assert background_plan["background"][0]["principal_id"] == "background-worker"
                assert background_plan["background"][0]["allowed"] is False

                preview = checked(
                    await client.post(
                        "/v1/access/ownership/apply",
                        headers=headers,
                        json={"owner": {"type": "service", "id": "admin"}, "scope_ids": [scope], "dry_run": True},
                    ),
                    200,
                )
                assert preview["dry_run"] is True
                assert len(preview["applied"]) == 2
                assert preview["conflicts"] == []

                applied = checked(
                    await client.post(
                        "/v1/access/ownership/apply",
                        headers=headers,
                        json={"owner": {"type": "service", "id": "admin"}, "scope_ids": [scope]},
                    ),
                    200,
                )
                assert sorted(item["kind"] for item in applied["applied"]) == [
                    "artifact_owner",
                    "candidate_attestation",
                ]
                assert applied["conflicts"] == []

                updated = checked(
                    await client.put(
                        artifact_path,
                        headers=artifact_headers,
                        json={"content": {"kind": "fact", "text": "Updated fact."}},
                    ),
                    200,
                )
                assert updated["revision"] >= 2
                approved = checked(
                    await client.post(
                        "/v1/candidates/approve",
                        headers=headers,
                        json={
                            "scope_id": scope,
                            "candidate_id": candidate["candidate_id"],
                            "expected_version": candidate["version"],
                        },
                    ),
                    200,
                )
                assert approved["status"] == "approved"

                repeated = checked(
                    await client.post(
                        "/v1/access/ownership/apply",
                        headers=headers,
                        json={"owner": {"type": "service", "id": "admin"}, "scope_ids": [scope]},
                    ),
                    200,
                )
                assert repeated["applied"] == []
                assert repeated["conflicts"] == []

                unprivileged = {"Authorization": "Bearer worker"}
                denied_plan = await client.post(
                    "/v1/access/ownership/plan", headers=unprivileged, json={"scope_ids": [scope]}
                )
                assert denied_plan.status_code == 403
                denied_apply = await client.post(
                    "/v1/access/ownership/apply",
                    headers=unprivileged,
                    json={"owner": {"type": "user", "id": "worker"}, "scope_ids": [scope]},
                )
                assert denied_apply.status_code == 403

    asyncio.run(scenario())


@asynccontextmanager
async def _enforced_server(
    database: SQLiteConfig,
    tmp_path: Path,
    *,
    access_database: SQLiteConfig | None = None,
    profile_generator: Any = None,
):
    async with open_builtin_access_control(
        access_database or database, bootstrap_administrators=(ADMIN,), deployment_id=DEPLOYMENT
    ) as access:
        app = create_server_app(
            settings=_settings(database, "enforced"),
            authentication_provider=_Authentication(),
            access_control=access,
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            if profile_generator is not None:
                app.state.application.profiles.generator = profile_generator
            yield client, access


@pytest.mark.parametrize("scope_length", [240, 256])
@pytest.mark.parametrize("kind", ["experience", "profile", "candidate"])
def test_long_scope_ownership_migration_matches_preview(tmp_path: Path, scope_length: int, kind: str) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'long-scope.db'}")
        scope_id = "s" * scope_length
        artifacts: list[dict[str, Any]] = []
        candidate: dict[str, Any] | None = None
        app = create_server_app(settings=_settings(database, "disabled"))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            scopes = ScopeApplication(app.state.application.primary_database, id_factory=lambda: scope_id)
            await scopes.create(
                ScopeDraft(title="Long Scope", summary="Legacy ownership", idempotency_key="long-scope")
            )
            if kind == "candidate":
                source = checked(
                    await client.post(
                        "/v1/sources/content",
                        json={"scope_id": scope_id, "source_id": "legacy-source", "content": "A test passed."},
                    ),
                    202,
                )["source"]
                candidate = checked(
                    await client.post(
                        "/v1/experience/propose",
                        json={
                            "scope_id": scope_id,
                            "source_refs": [source],
                            "artifact_refs": [],
                            "proposal": {
                                "situation": "An identity is long.",
                                "action": "Migrate its owner.",
                                "outcome": "The owner is recorded.",
                                "lesson": "Accept supported identities.",
                            },
                        },
                    ),
                    201,
                )
            else:
                for index in range(2 if kind == "experience" else 1):
                    content = (
                        {"content": "# Legacy profile"}
                        if kind == "profile"
                        else {
                            "situation": "An identity is long.",
                            "action": "Migrate its owner.",
                            "outcome": "The owner is recorded.",
                            "lesson": f"Preserve identity {index}.",
                        }
                    )
                    created = checked(
                        await client.post(
                            f"/v1/scopes/{scope_id}/artifacts", json={"family": kind, "content": content}
                        ),
                        201,
                    )
                    artifacts.append(
                        checked(
                            await client.get(f"/v1/scopes/{scope_id}/artifacts/{kind}/{created['artifact_id']}"), 200
                        )
                    )
        async with _enforced_server(database, tmp_path) as (client, access):
            payload = {"scope_ids": [scope_id], "owner": {"type": ADMIN.type, "id": ADMIN.id}}
            preview = checked(await client.post("/v1/access/ownership/apply", json={**payload, "dry_run": True}), 200)
            assert preview["conflicts"] == []
            assert len(preview["applied"]) == len(artifacts) + int(candidate is not None)
            applied = checked(await client.post("/v1/access/ownership/apply", json=payload), 200)
            assert applied["applied"] == preview["applied"]
            assert applied["conflicts"] == []
            keys = []
            for artifact in artifacts:
                resource = ResourceRef.artifact(scope_id, family=kind, artifact_id=artifact["artifact_id"])
                relation = await access.artifact_owner(resource)
                assert relation is not None and relation.owner == ADMIN
                keys.append(relation.idempotency_key)
                restored = checked(
                    await client.get(f"/v1/scopes/{scope_id}/artifacts/{kind}/{artifact['artifact_id']}"), 200
                )
                assert restored["artifact_id"] == artifact["artifact_id"]
                assert restored["revision"] == artifact["revision"]
                assert restored["content"] == artifact["content"]
            if candidate is not None:
                attestation = await access.candidate_owner(scope_id, candidate["candidate_id"])
                assert attestation is not None and attestation.proposed_owner == ADMIN
                keys.append(attestation.idempotency_key)
                approved = checked(
                    await client.post(
                        "/v1/candidates/approve",
                        json={
                            "scope_id": scope_id,
                            "candidate_id": candidate["candidate_id"],
                            "expected_version": candidate["version"],
                        },
                    ),
                    200,
                )
                assert approved["status"] == "approved"
                target = approved["result_artifact"]
                relation = await access.artifact_owner(
                    ResourceRef.artifact(scope_id, family=target["family"], artifact_id=target["artifact_id"])
                )
                assert relation is not None and relation.owner == ADMIN
                keys.append(relation.idempotency_key)
            assert all(len(key) <= 255 for key in keys)
            assert len(set(keys)) == len(keys)
            repeated = checked(await client.post("/v1/access/ownership/apply", json=payload), 200)
            assert repeated["applied"] == repeated["conflicts"] == []

    asyncio.run(scenario())


@pytest.mark.parametrize("retire_result_before_switch", [False, True])
def test_migration_preserves_authority_to_undo_a_legacy_merge(
    tmp_path: Path, retire_result_before_switch: bool
) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'merged.db'}")
        app = create_server_app(settings=_settings(database, "disabled"))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            scope, first_path, _ = await _create_legacy_data(client)
            second = checked(
                await client.post(
                    f"/v1/scopes/{scope}/artifacts",
                    json={"family": "atomic-memory", "content": {"kind": "fact", "text": "Second fact."}},
                ),
                201,
            )
            states = [
                checked(await client.get(path + "/state"), 200)
                for path in (first_path, f"/v1/scopes/{scope}/artifacts/atomic-memory/{second['artifact_id']}")
            ]
            merged = checked(
                await client.post(
                    "/v1/atomic-memory/merges",
                    json={
                        "scope_id": scope,
                        "inputs": [
                            {"artifact": state["artifact"], "state_version": state["state_version"]} for state in states
                        ],
                        "content": {"kind": "fact", "text": "Combined fact."},
                    },
                ),
                200,
            )
            output = next(item for item in merged["records"] if item["state"] == "active")
            identities = {item["artifact"]["artifact_id"] for item in merged["records"]}
            payload = {
                "scope_id": scope,
                "target": {"artifact_id": output["artifact"]["artifact_id"]},
                "operation": "undo_merge",
            }
            if retire_result_before_switch:
                preview = checked(await client.post("/v1/atomic-memory/restoration-previews", json=payload), 200)
                checked(
                    await client.post(
                        "/v1/atomic-memory/restorations", json={**payload, "preview_token": preview["preview_token"]}
                    ),
                    200,
                )

        async with _enforced_server(database, tmp_path) as (client, access):
            plan = checked(await client.post("/v1/access/ownership/plan", json={"scope_ids": [scope]}), 200)
            assert {item["artifact_id"] for item in plan["scopes"][0]["artifact_gaps"]} == identities
            applied = checked(
                await client.post(
                    "/v1/access/ownership/apply",
                    json={"scope_ids": [scope], "owner": {"type": ADMIN.type, "id": ADMIN.id}},
                ),
                200,
            )
            assert applied["conflicts"] == []
            if retire_result_before_switch:
                resource = ResourceRef.artifact(
                    scope, family="atomic-memory", artifact_id=output["artifact"]["artifact_id"]
                )
                owner = await access.artifact_owner(resource)
                assert owner is not None and owner.owner == ADMIN
                state = checked(
                    await client.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{resource.artifact_id}/state"), 200
                )
                assert state["state"] == "retired"
                return
            preview = checked(await client.post("/v1/atomic-memory/restoration-previews", json=payload), 200)
            restored = checked(
                await client.post(
                    "/v1/atomic-memory/restorations", json={**payload, "preview_token": preview["preview_token"]}
                ),
                200,
            )
            assert {item["artifact_id"] for item in restored["restored"]} == {
                state["artifact"]["artifact_id"] for state in states
            }
            assert [item["artifact_id"] for item in restored["retired"]] == [output["artifact"]["artifact_id"]]

    asyncio.run(scenario())


def test_existing_owner_and_attestation_conflicts_are_reported_in_preview_and_apply(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'existing-owners.db'}")
        app = create_server_app(settings=_settings(database, "disabled"))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            scope, path, candidate = await _create_legacy_data(client)
            original = checked(await client.get(path), 200)
        other = PrincipalRef(type="user", id="original-owner")
        resource = ResourceRef.artifact(scope, family="atomic-memory", artifact_id=path.rsplit("/", 1)[-1])
        async with _enforced_server(database, tmp_path) as (client, access):
            owner = await access.establish_artifact_owner(
                resource,
                other,
                idempotency_key="original-owner",
                context=AccessAuditContext(transport="http", operation="fixture"),
            )
            attestation = await access.attest_candidate_owner(
                scope_id=scope,
                candidate_id=candidate["candidate_id"],
                family="experience",
                proposed_owner=other,
                target=None,
                idempotency_key="original-candidate-owner",
            )
            for dry_run in (True, False):
                result = checked(
                    await client.post(
                        "/v1/access/ownership/apply",
                        json={"scope_ids": [scope], "owner": {"type": ADMIN.type, "id": ADMIN.id}, "dry_run": dry_run},
                    ),
                    200,
                )
                assert result["applied"] == []
                assert {item["conflict_code"] for item in result["conflicts"]} == {"artifact-owner", "candidate-owner"}
            assert await access.artifact_owner(resource) == owner
            assert await access.candidate_owner(scope, candidate["candidate_id"]) == attestation
            retained = checked(await client.get(path, headers={"Authorization": "Bearer original-owner"}), 200)
            assert retained["revision"] == original["revision"]
            assert retained["content"] == original["content"]

    asyncio.run(scenario())


def test_background_checks_remain_after_migration_and_cover_profile_writes(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'background.db'}")
        app = create_server_app(settings=_settings(database, "disabled"))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            scope, _, _ = await _create_legacy_data(client)
            checked(
                await client.post(
                    f"/v1/scopes/{scope}/artifacts",
                    json={"family": "profile", "content": {"content": "# Legacy profile"}},
                ),
                201,
            )
        async with _enforced_server(database, tmp_path) as (client, _):
            checked(
                await client.post(
                    "/v1/access/ownership/apply",
                    json={"scope_ids": [scope], "owner": {"type": ADMIN.type, "id": ADMIN.id}},
                ),
                200,
            )
            checked(
                await client.post(
                    "/v1/access/bindings/create",
                    json={
                        "subject": {"type": "service", "id": "worker"},
                        "resource": {"type": "scope", "scope_id": scope},
                        "role": "scope.contributor",
                        "idempotency_key": "worker-contribution",
                    },
                ),
                201,
            )
            checked(
                await client.post(
                    "/v1/access/bindings/create",
                    json={
                        "subject": {"type": ADMIN.type, "id": ADMIN.id},
                        "resource": {"type": "scope", "scope_id": scope},
                        "role": "scope.contributor",
                        "idempotency_key": "owner-contribution",
                    },
                ),
                201,
            )
            for principal, expected_gaps in (("unbound-worker", 1), ("worker", 1), (ADMIN.id, 0)):
                plan = checked(
                    await client.post(
                        "/v1/access/ownership/plan",
                        json={"scope_ids": [scope], "background_principal": {"type": "service", "id": principal}},
                    ),
                    200,
                )
                assert plan["scopes"][0]["artifact_gaps"] == []
                assert len(plan["background"]) == expected_gaps
                if expected_gaps:
                    assert plan["background"][0]["scope_id"] == scope

    asyncio.run(scenario())


def test_offline_cli_checks_future_background_principal_before_enforcement(tmp_path: Path) -> None:
    from powercontext.server.cli import app as server_cli

    database = SQLiteConfig(url=f"sqlite+aiosqlite:///{(tmp_path / 'cli-background.db').as_posix()}")

    async def seed() -> str:
        app = create_server_app(settings=_settings(database, "disabled"))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            scope, _, _ = await _create_legacy_data(client)
            return scope

    scope = asyncio.run(seed())
    environment = tmp_path / "server.env"
    environment.write_text(
        f"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nPOWERCONTEXT_SERVER_DATABASE_URL={database.url}\n"
        f"POWERCONTEXT_SERVER_ACCESS_MODE=disabled\nPOWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID={DEPLOYMENT}\n"
        "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES=[]\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        create_cli([server_cli]),
        [
            "server",
            "access-ownership-migrate",
            "--env-file",
            str(environment),
            "--action",
            "plan",
            "--scope-id",
            scope,
            "--background-principal",
            "service:future-worker",
        ],
    )
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert [item["principal_id"] for item in report["background"]] == ["future-worker"]
    assert [item["scope_id"] for item in report["background"]] == [scope]


@pytest.mark.parametrize("principal", ["missing-type", "user:", "group:workers", "service: worker"])
def test_cli_rejects_invalid_background_identity(principal: str) -> None:
    from powercontext.server.cli import app as server_cli

    result = CliRunner().invoke(
        create_cli([server_cli]), ["server", "access-ownership-migrate", "--background-principal", principal]
    )
    assert result.exit_code == 2


def test_offline_cli_migration_repairs_the_switch(tmp_path: Path) -> None:
    """The offline command plans and applies without a running Server, before or after the switch."""

    async def scenario() -> None:
        from powercontext.server.cli import _access_ownership_maintenance

        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}")
        app = create_server_app(
            settings=_settings(database, "disabled"),
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            scope, artifact_path, candidate = await _create_legacy_data(client)

        settings = _settings(database, "disabled")
        planned = await _access_ownership_maintenance(settings, "plan", owner=None, scope_ids=(scope,))
        assert planned is True
        applied = await _access_ownership_maintenance(
            settings, "apply", owner="service:server-token", scope_ids=(scope,)
        )
        assert applied is True

        async with open_builtin_access_control(
            database, bootstrap_administrators=(ADMIN,), deployment_id=DEPLOYMENT
        ) as access:
            app = create_server_app(
                settings=_settings(database, "enforced"),
                authentication_provider=_Authentication(),
                access_control=access,
            )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
            ):
                headers = {"Authorization": "Bearer admin"}
                assert (
                    await client.put(
                        artifact_path,
                        headers={"Authorization": "Bearer server-token", "If-Match": '"revision:1"'},
                        json={"content": {"kind": "fact", "text": "Updated fact."}},
                    )
                ).status_code == 200
                approved = checked(
                    await client.post(
                        "/v1/candidates/approve",
                        headers=headers,
                        json={
                            "scope_id": scope,
                            "candidate_id": candidate["candidate_id"],
                            "expected_version": candidate["version"],
                        },
                    ),
                    200,
                )
                assert approved["status"] == "approved"
                again = await _access_ownership_maintenance(
                    settings, "apply", owner="service:server-token", scope_ids=(scope,)
                )
                assert again is True

    asyncio.run(scenario())


@pytest.mark.parametrize("store", ["local", "external", "external-retry"])
def test_migration_audit_preserves_request_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: str) -> None:
    from powercontext.builtin.authz import AccessUnavailableError
    from powercontext.builtin.records import ArtifactWrite

    actor = PrincipalRef(type="service", id="trusted-delegate")
    owner = PrincipalRef(type="user", id="bob")

    class DelegatedAuthentication(_Authentication):
        async def authenticate(self, request):
            authentication = await super().authenticate(request)
            return AuthenticationResult(subject=authentication.subject, actor=actor)

    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{(tmp_path / 'audit-domain.db').as_posix()}")
        relationships = (
            database
            if store == "local"
            else SQLiteConfig(url=f"sqlite+aiosqlite:///{(tmp_path / 'audit-access.db').as_posix()}")
        )
        seed = create_server_app(settings=_settings(database, "disabled"))
        async with (
            seed.router.lifespan_context(seed),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=seed), base_url="http://test") as client,
        ):
            scope = checked(
                await client.post(
                    "/v1/scopes",
                    json={"title": "Audit context", "summary": "Legacy ownership", "idempotency_key": "audit"},
                ),
                201,
            )["scope_id"]
            await seed.state.application.records.for_scope(scope).create_artifact(
                "profile", ArtifactWrite(content={"content": "# Legacy profile"})
            )
        async with open_builtin_access_control(
            relationships, bootstrap_administrators=(ADMIN,), deployment_id=DEPLOYMENT
        ) as access:
            app = create_server_app(
                settings=_settings(database, "enforced"),
                authentication_provider=DelegatedAuthentication(),
                access_control=access,
            )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
            ):
                resource = ResourceRef.artifact(scope, family="profile", artifact_id="profile")
                payload = {"scope_ids": [scope], "owner": {"type": owner.type, "id": owner.id}}
                original_request_id = None
                if store == "external-retry":

                    async def unavailable(event):
                        raise AccessUnavailableError("external_audit_unavailable")

                    with monkeypatch.context() as patch:
                        patch.setattr(access.audit, "append_audit_once", unavailable)
                        failed = await client.post("/v1/access/ownership/apply", json=payload)
                        assert failed.status_code == 503, failed.text
                        original_request_id = failed.headers["X-PowerContext-Request-ID"]
                        assert len(await app.state.owner_recovery.pending(scope_id=scope)) == 1
                response = await client.post("/v1/access/ownership/apply", json=payload)
                assert response.status_code == 200, response.text
                request_id = original_request_id or response.headers["X-PowerContext-Request-ID"]
                events = await access.audit.list_audit(resource=resource, limit=100)
                owners = [event for event in events if event.reason_code == "artifact-owner-established"]
                assert len(owners) == 1
                assert owners[0].principal == owner
                assert owners[0].request_id == request_id
                assert owners[0].actor == actor
                assert owners[0].transport == "http"
                assert owners[0].operation == "access.ownership.apply"
                preview = await client.post(
                    "/v1/access/ownership/plan",
                    json={"scope_ids": [scope], "background_principal": payload["owner"]},
                )
                assert preview.status_code == 200, preview.text
                scope_events = await access.audit.list_audit(resource=ResourceRef.scope(scope), limit=100)
                planned = [event for event in scope_events if event.operation == "access.ownership.plan"]
                assert planned
                assert all(event.request_id == preview.headers["X-PowerContext-Request-ID"] for event in planned)
                assert all(event.actor == actor for event in planned)

    asyncio.run(scenario())


async def _agent_experience_candidate(client: httpx.AsyncClient) -> tuple[str, dict[str, Any]]:
    """Create a Scope with one pending Experience Candidate proposed and attested by AGENT."""

    scope = checked(
        await client.post("/v1/scopes", json={"title": "S", "summary": "S", "idempotency_key": "scope"}), 201
    )["scope_id"]
    checked(
        await client.post(
            "/v1/access/bindings/create",
            json={
                "subject": {"type": AGENT.type, "id": AGENT.id},
                "resource": {"type": "scope", "scope_id": scope},
                "role": "scope.contributor",
                "idempotency_key": "agent-contribution",
            },
        ),
        201,
    )
    agent = {"Authorization": f"Bearer {AGENT.id}"}
    source = checked(
        await client.post(
            "/v1/sources/content",
            headers=agent,
            json={"scope_id": scope, "source_id": "evidence", "content": "A test passed."},
        ),
        202,
    )["source"]
    candidate = checked(
        await client.post(
            "/v1/experience/propose",
            headers=agent,
            json={
                "scope_id": scope,
                "source_refs": [source],
                "artifact_refs": [],
                "proposal": {
                    "situation": "API changes.",
                    "action": "Run tests.",
                    "outcome": "Tests pass.",
                    "lesson": "Run tests before delivery.",
                },
            },
        ),
        201,
    )
    return scope, candidate


async def _agent_profile_candidate(client: httpx.AsyncClient) -> tuple[str, dict[str, Any]]:
    """Create a Scope with one pending Profile Candidate generated and attested by AGENT."""

    scope = checked(
        await client.post("/v1/scopes", json={"title": "S", "summary": "S", "idempotency_key": "scope"}), 201
    )["scope_id"]
    checked(
        await client.post(
            "/v1/access/bindings/create",
            json={
                "subject": {"type": AGENT.type, "id": AGENT.id},
                "resource": {"type": "scope", "scope_id": scope},
                "role": "scope.contributor",
                "idempotency_key": "agent-contribution",
            },
        ),
        201,
    )
    checked(
        await client.put(
            f"/v1/scopes/{scope}/profile-policy",
            json={"generation_enabled": True, "activation_mode": "review_required", "expected_version": 0},
        ),
        200,
    )
    agent = {"Authorization": f"Bearer {AGENT.id}"}
    checked(
        await client.post(
            f"/v1/scopes/{scope}/sources",
            headers=agent,
            json={"content": "Preserve the attested owner."},
        ),
        201,
    )
    flushed = checked(await client.post("/v1/profile/flush", headers=agent, json={"scope_id": scope}), 200)
    assert flushed["status"] == "review_pending"
    candidate = checked(
        await client.post(
            "/v1/candidates/get",
            json={"scope_id": scope, "candidate_id": flushed["candidate_id"]},
        ),
        200,
    )
    return scope, candidate


class _StaticProfileGenerator:
    async def generate(self, _value: Any) -> str:
        return "# Profile\n\n- Preserve the attested owner."


async def _agent_candidate(client: httpx.AsyncClient, family: str) -> tuple[str, dict[str, Any]]:
    if family == "profile":
        return await _agent_profile_candidate(client)
    return await _agent_experience_candidate(client)


@pytest.mark.parametrize("store", ["local", "external"])
@pytest.mark.parametrize("migration_owner", [AGENT, ADMIN])
def test_migration_after_failed_approval_owner_write_keeps_the_attested_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: str, migration_owner: PrincipalRef
) -> None:
    """A failed result-owner write never leaves an ownerless approval result for migration to take."""

    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'approval-retry.db'}")
        access_database = (
            None if store == "local" else SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'approval-access.db'}")
        )
        bootstrap = create_server_app(settings=_settings(database, "disabled"))
        async with bootstrap.router.lifespan_context(bootstrap):
            pass
        async with _enforced_server(database, tmp_path, access_database=access_database) as (client, access):
            scope, candidate = await _agent_experience_candidate(client)
            failures: list[str] = []
            if store == "local":
                # Same-database owner writes join the approval transaction.
                original_establish = AccessControlService.establish_artifact_owner

                async def fail_first_approval_owner(service, resource, owner, *, idempotency_key, context):
                    if idempotency_key.startswith("candidate-artifact-owner") and not failures:
                        failures.append(idempotency_key)
                        raise AccessUnavailableError("owner_store_unavailable")
                    return await original_establish(
                        service, resource, owner, idempotency_key=idempotency_key, context=context
                    )

                monkeypatch.setattr(AccessControlService, "establish_artifact_owner", fail_first_approval_owner)
            else:
                # External owner writes are staged with the approval and delivered after it commits.
                relationships = access.relationships
                assert relationships is not None
                original_relation = relationships.establish_artifact_owner

                async def fail_first_owner_delivery(relation):
                    if relation.idempotency_key.startswith("candidate-artifact-owner") and not failures:
                        failures.append(relation.idempotency_key)
                        raise AccessUnavailableError("owner_store_unavailable")
                    return await original_relation(relation)

                monkeypatch.setattr(relationships, "establish_artifact_owner", fail_first_owner_delivery)
            approve = {
                "scope_id": scope,
                "candidate_id": candidate["candidate_id"],
                "expected_version": candidate["version"],
            }
            checked(await client.post("/v1/candidates/approve", json=approve), 503)
            assert failures
            applied = checked(
                await client.post(
                    "/v1/access/ownership/apply",
                    json={"scope_ids": [scope], "owner": {"type": migration_owner.type, "id": migration_owner.id}},
                ),
                200,
            )
            assert applied["applied"] == []
            if store == "external":
                # The staged owner protects the committed result until it is delivered.
                assert [item["conflict_code"] for item in applied["conflicts"]] == ["owner-recovery-pending"]

            approved = checked(await client.post("/v1/candidates/approve", json=approve), 200)
            result = approved["result_artifact"]
            relation = await access.artifact_owner(
                ResourceRef.artifact(scope, family=result["family"], artifact_id=result["artifact_id"])
            )
            assert relation is not None and relation.owner == AGENT

    asyncio.run(scenario())


@pytest.mark.parametrize("family", ["experience", "profile"])
@pytest.mark.parametrize("store", ["local", "external"])
def test_migration_racing_an_approval_keeps_the_attested_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: str, family: str
) -> None:
    """Online migration must not take ownership of the Artifact a concurrent approval publishes (#2456)."""

    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'approval-race.db'}")
        access_database = (
            None if store == "local" else SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'approval-access.db'}")
        )
        bootstrap = create_server_app(settings=_settings(database, "disabled"))
        async with bootstrap.router.lifespan_context(bootstrap):
            pass
        async with _enforced_server(
            database,
            tmp_path,
            access_database=access_database,
            profile_generator=_StaticProfileGenerator(),
        ) as (client, access):
            scope, candidate = await _agent_candidate(client, family)
            migration = {"scope_ids": [scope], "owner": {"type": ADMIN.type, "id": ADMIN.id}}
            raced: list[dict[str, Any]] = []

            async def migrate() -> None:
                if not raced:
                    raced.append(checked(await client.post("/v1/access/ownership/apply", json=migration), 200))

            original_establish = AccessControlService.establish_artifact_owner

            async def migrate_before_approval_owner(service, resource, owner, *, idempotency_key, context):
                # Run the administrator's migration at the moment approval writes the result owner.
                if idempotency_key.startswith("candidate-artifact-owner"):
                    await migrate()
                return await original_establish(
                    service, resource, owner, idempotency_key=idempotency_key, context=context
                )

            monkeypatch.setattr(AccessControlService, "establish_artifact_owner", migrate_before_approval_owner)
            if store == "external":
                relationships = access.relationships
                assert relationships is not None
                original_relation = relationships.establish_artifact_owner

                async def migrate_before_owner_delivery(relation):
                    # A staged owner reaches the external store after the approval commits; race that gap too.
                    if relation.idempotency_key.startswith("candidate-artifact-owner"):
                        await migrate()
                    return await original_relation(relation)

                monkeypatch.setattr(relationships, "establish_artifact_owner", migrate_before_owner_delivery)
            approved = checked(
                await client.post(
                    "/v1/candidates/approve",
                    json={
                        "scope_id": scope,
                        "candidate_id": candidate["candidate_id"],
                        "expected_version": candidate["version"],
                    },
                ),
                200,
            )
            assert raced
            result = approved["result_artifact"]
            resource = ResourceRef.artifact(scope, family=result["family"], artifact_id=result["artifact_id"])
            relation = await access.artifact_owner(resource)
            assert relation is not None and relation.owner == AGENT
            after = checked(await client.post("/v1/access/ownership/apply", json=migration), 200)
            for report in (*raced, after):
                assert resource.artifact_id not in [item.get("artifact_id") for item in report["applied"]]

    asyncio.run(scenario())


@pytest.mark.parametrize("store", ["local", "external"])
@pytest.mark.parametrize(("migration_owner", "retry_status"), [(AGENT, 200), (ADMIN, 409)])
def test_approval_retry_after_migrating_an_ownerless_result_accepts_only_the_attested_owner(
    tmp_path: Path, store: str, migration_owner: PrincipalRef, retry_status: int
) -> None:
    """An approval committed while Access was disabled has no result owner until migration records one."""

    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'ownerless-approval.db'}")
        access_database = (
            None if store == "local" else SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'ownerless-access.db'}")
        )
        bootstrap = create_server_app(settings=_settings(database, "disabled"))
        async with bootstrap.router.lifespan_context(bootstrap):
            pass
        async with _enforced_server(database, tmp_path, access_database=access_database) as (client, _):
            scope, candidate = await _agent_experience_candidate(client)
        approve = {
            "scope_id": scope,
            "candidate_id": candidate["candidate_id"],
            "expected_version": candidate["version"],
        }
        disabled = create_server_app(settings=_settings(database, "disabled"))
        async with (
            disabled.router.lifespan_context(disabled),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=disabled), base_url="http://test") as client,
        ):
            result = checked(await client.post("/v1/candidates/approve", json=approve), 200)["result_artifact"]
        resource = ResourceRef.artifact(scope, family=result["family"], artifact_id=result["artifact_id"])
        async with _enforced_server(database, tmp_path, access_database=access_database) as (client, access):
            assert await access.artifact_owner(resource) is None
            applied = checked(
                await client.post(
                    "/v1/access/ownership/apply",
                    json={"scope_ids": [scope], "owner": {"type": migration_owner.type, "id": migration_owner.id}},
                ),
                200,
            )
            assert resource.artifact_id in [item["artifact_id"] for item in applied["applied"]]

            retry = await client.post("/v1/candidates/approve", json=approve)
            assert retry.status_code == retry_status, retry.json()
            if retry_status == 409:
                assert retry.json()["error"]["code"] == "artifact-owner"
            relation = await access.artifact_owner(resource)
            assert relation is not None and relation.owner == migration_owner

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["relationship", "audit"])
def test_external_approval_retry_replays_intent_without_duplicate_owner_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Replaying a persisted external approval owner intent must not append a second owner audit."""

    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'external-approval-audit.db'}")
        access_database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'external-approval-access.db'}")
        bootstrap = create_server_app(settings=_settings(database, "disabled"))
        async with bootstrap.router.lifespan_context(bootstrap):
            pass
        async with _enforced_server(database, tmp_path, access_database=access_database) as (client, access):
            scope, candidate = await _agent_experience_candidate(client)
            approve = {
                "scope_id": scope,
                "candidate_id": candidate["candidate_id"],
                "expected_version": candidate["version"],
            }
            if failure == "relationship":
                relationships = access.relationships
                assert relationships is not None
                original_relation = relationships.establish_artifact_owner

                async def fail_relation(relation):
                    if relation.idempotency_key.startswith("candidate-artifact-owner"):
                        raise AccessUnavailableError("owner_store_unavailable")
                    return await original_relation(relation)

                patch_target, patch_attr, patch_value = relationships, "establish_artifact_owner", fail_relation
            else:
                original_audit = access.audit.append_audit_once

                async def fail_audit(event):
                    if event.reason_code == "artifact-owner-established":
                        raise AccessUnavailableError("audit_store_unavailable")
                    return await original_audit(event)

                patch_target, patch_attr, patch_value = access.audit, "append_audit_once", fail_audit

            with monkeypatch.context() as patch:
                patch.setattr(patch_target, patch_attr, patch_value)
                failed = await client.post(
                    "/v1/candidates/approve",
                    json=approve,
                    headers={"X-PowerContext-Request-ID": "original-approval-request"},
                )
                assert failed.status_code == 503, failed.text
                original_request_id = failed.headers["X-PowerContext-Request-ID"]

            retried = checked(
                await client.post(
                    "/v1/candidates/approve",
                    json=approve,
                    headers={"X-PowerContext-Request-ID": "retry-approval-request"},
                ),
                200,
            )
            result = retried["result_artifact"]
            resource = ResourceRef.artifact(scope, family=result["family"], artifact_id=result["artifact_id"])
            relation = await access.artifact_owner(resource)
            assert relation is not None and relation.owner == AGENT
            audit = await access.audit.list_audit(resource=resource, limit=100)
            owners = [event for event in audit if event.reason_code == "artifact-owner-established"]
            assert len(owners) == 1
            assert owners[0].principal == AGENT
            assert owners[0].request_id == original_request_id

            repeated = checked(
                await client.post(
                    "/v1/candidates/approve",
                    json=approve,
                    headers={"X-PowerContext-Request-ID": "repeat-approval-request"},
                ),
                200,
            )
            assert repeated["result_artifact"] == result
            after = await access.audit.list_audit(resource=resource, limit=100)
            assert [event for event in after if event.reason_code == "artifact-owner-established"] == owners

    asyncio.run(scenario())


def test_approval_retry_completes_fallback_ownership_audit_after_audit_failure(tmp_path: Path) -> None:
    """Fallback owner recovery must still record its audit event after an audit-store outage."""

    class _FlakyAuditStore:
        def __init__(self, wrapped: Any) -> None:
            self._wrapped = wrapped
            self.fail_owner_audit = True

        def __getattr__(self, name: str) -> Any:
            return getattr(self._wrapped, name)

        async def append_audit(self, event: Any) -> Any:
            if self.fail_owner_audit and event.reason_code == "artifact-owner-established":
                raise AccessUnavailableError("audit_store_unavailable")
            return await self._wrapped.append_audit(event)

        async def list_audit(self, *args: Any, **kwargs: Any) -> Any:
            return await self._wrapped.list_audit(*args, **kwargs)

    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'ownerless-audit-retry.db'}")
        bootstrap = create_server_app(settings=_settings(database, "disabled"))
        async with bootstrap.router.lifespan_context(bootstrap):
            pass
        async with _enforced_server(database, tmp_path) as (client, _):
            scope, candidate = await _agent_experience_candidate(client)
        approve = {
            "scope_id": scope,
            "candidate_id": candidate["candidate_id"],
            "expected_version": candidate["version"],
        }
        disabled = create_server_app(settings=_settings(database, "disabled"))
        async with (
            disabled.router.lifespan_context(disabled),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=disabled), base_url="http://test") as client,
        ):
            result = checked(await client.post("/v1/candidates/approve", json=approve), 200)["result_artifact"]
        resource = ResourceRef.artifact(scope, family=result["family"], artifact_id=result["artifact_id"])

        async with open_builtin_access_control(
            database, bootstrap_administrators=(ADMIN,), deployment_id=DEPLOYMENT
        ) as access:
            flaky_audit = _FlakyAuditStore(access.audit)
            access.audit = flaky_audit
            app = create_server_app(
                settings=_settings(database, "enforced"),
                access_control=access,
                authentication_provider=_Authentication(),
            )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
            ):
                assert await access.artifact_owner(resource) is None
                checked(await client.post("/v1/candidates/approve", json=approve), 503)
                relation = await access.artifact_owner(resource)
                assert relation is not None and relation.owner == AGENT
                before = await access.audit.list_audit(resource=resource, limit=100)
                assert [event for event in before if event.reason_code == "artifact-owner-established"] == []

                flaky_audit.fail_owner_audit = False
                checked(await client.post("/v1/candidates/approve", json=approve), 200)
                relation = await access.artifact_owner(resource)
                assert relation is not None and relation.owner == AGENT
                after = await access.audit.list_audit(resource=resource, limit=100)
                owner_events = [event for event in after if event.reason_code == "artifact-owner-established"]
                assert len(owner_events) == 1
                assert owner_events[0].principal == AGENT

    asyncio.run(scenario())


class _PostCommitApplication:
    """Delegate to BuiltinRuntime without joining its transaction for owner writes."""

    def __init__(self, runtime: Any) -> None:
        self._runtime = runtime

    def __getattr__(self, name: str) -> Any:
        return getattr(self._runtime, name)


@pytest.mark.parametrize(("migration_owner", "retry_status"), [(AGENT, 201), (ADMIN, 409)])
def test_publication_retry_after_migration_accepts_only_the_publisher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, migration_owner: PrincipalRef, retry_status: int
) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'publication-retry.db'}")
        bootstrap = create_server_app(settings=_settings(database, "disabled"))
        async with bootstrap.router.lifespan_context(bootstrap):
            pass
        async with open_builtin_access_control(
            database, bootstrap_administrators=(ADMIN,), deployment_id=DEPLOYMENT
        ) as access:
            auth = _Authentication()
            backing = create_server_app(
                settings=_settings(database, "enforced"),
                authentication_provider=auth,
                access_control=access,
            )
            async with backing.router.lifespan_context(backing):
                app = create_app(
                    application=_PostCommitApplication(backing.state.application),
                    access_control=access,
                    access_mode="enforced",
                    authentication_provider=auth,
                    middleware=(Middleware(AuthenticationMiddleware, provider=auth),),
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    source_scope = checked(
                        await client.post(
                            "/v1/scopes",
                            json={"title": "Source", "summary": "Source", "idempotency_key": "pub-source"},
                        ),
                        201,
                    )["scope_id"]
                    target_scope = checked(
                        await client.post(
                            "/v1/scopes",
                            json={"title": "Target", "summary": "Target", "idempotency_key": "pub-target"},
                        ),
                        201,
                    )["scope_id"]
                    for scope_id, role, key in (
                        (source_scope, "scope.admin", "agent-source-admin"),
                        (source_scope, "scope.contributor", "agent-source-contributor"),
                        (target_scope, "scope.admin", "agent-target-admin"),
                    ):
                        checked(
                            await client.post(
                                "/v1/access/bindings/create",
                                json={
                                    "subject": {"type": AGENT.type, "id": AGENT.id},
                                    "resource": {"type": "scope", "scope_id": scope_id},
                                    "role": role,
                                    "idempotency_key": key,
                                },
                            ),
                            201,
                        )
                    agent = {"Authorization": f"Bearer {AGENT.id}"}
                    checked(
                        await client.post(
                            "/v1/sources/content",
                            headers=agent,
                            json={"scope_id": source_scope, "source_id": "evidence", "content": "Verified."},
                        ),
                        202,
                    )
                    original = checked(
                        await client.post(
                            f"/v1/scopes/{source_scope}/artifacts",
                            headers=agent,
                            json={
                                "family": "handoff",
                                "content": {
                                    "schema": "powercontext.handoff.v1",
                                    "objective": "Completed task.",
                                    "state": [
                                        {
                                            "text": "Verified task state.",
                                            "citations": [
                                                {
                                                    "kind": "source",
                                                    "source_ref": {"name": "content", "source_id": "evidence"},
                                                }
                                            ],
                                        }
                                    ],
                                    "disposition": "complete",
                                    "next_action": None,
                                    "omissions": [],
                                },
                            },
                        ),
                        201,
                    )
                    original_establish = access.establish_artifact_owner
                    failed: list[ResourceRef] = []

                    async def fail_first_publication_owner(resource, owner, *, idempotency_key, context):
                        if resource.scope_id == target_scope and not failed:
                            failed.append(resource)
                            raise AccessUnavailableError("owner_store_unavailable")
                        return await original_establish(
                            resource, owner, idempotency_key=idempotency_key, context=context
                        )

                    monkeypatch.setattr(access, "establish_artifact_owner", fail_first_publication_owner)
                    publish = {
                        "source": {
                            "scope_id": source_scope,
                            "artifact": {
                                "family": "handoff",
                                "artifact_id": "handoff",
                                "revision": original["revision"],
                            },
                        },
                        "target_scope_id": target_scope,
                        "idempotency_key": "publish-handoff-1",
                    }
                    checked(await client.post("/v1/artifact-publications", headers=agent, json=publish), 503)
                    [resource] = failed
                    assert resource.artifact_id is not None
                    artifact_id = resource.artifact_id
                    applied = checked(
                        await client.post(
                            "/v1/access/ownership/apply",
                            json={
                                "scope_ids": [target_scope],
                                "owner": {"type": migration_owner.type, "id": migration_owner.id},
                            },
                        ),
                        200,
                    )
                    assert [item["artifact_id"] for item in applied["applied"]] == [artifact_id]

                    retry = await client.post("/v1/artifact-publications", headers=agent, json=publish)
                    assert retry.status_code == retry_status, retry.json()
                    if retry_status == 201:
                        assert retry.json()["target"]["artifact"]["artifact_id"] == artifact_id
                    else:
                        assert retry.json()["error"]["code"] == "artifact-owner"
                    relation = await access.artifact_owner(resource)
                    assert relation is not None
                    assert relation.owner == migration_owner
                    assert relation.idempotency_key == bounded_idempotency_key(
                        "handoff-owner", target_scope, artifact_id
                    )

    asyncio.run(scenario())


def test_publication_retry_completes_legacy_owner_audit_after_audit_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _IndependentAuditStore:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.fail_owner_audits = False

        async def append_audit(self, event: Any) -> Any:
            if self.fail_owner_audits and event.reason_code == "artifact-owner-established":
                raise AccessUnavailableError("audit_store_unavailable")
            return await self._inner.append_audit(event)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'legacy-audit-retry.db'}")
        bootstrap = create_server_app(settings=_settings(database, "disabled"))
        async with bootstrap.router.lifespan_context(bootstrap):
            pass
        async with open_builtin_access_control(
            database, bootstrap_administrators=(ADMIN,), deployment_id=DEPLOYMENT
        ) as access:
            audit_store = _IndependentAuditStore(access.audit)
            monkeypatch.setattr(access, "audit", audit_store)
            auth = _Authentication()
            backing = create_server_app(
                settings=_settings(database, "enforced"),
                authentication_provider=auth,
                access_control=access,
            )
            async with backing.router.lifespan_context(backing):
                app = create_app(
                    application=_PostCommitApplication(backing.state.application),
                    access_control=access,
                    access_mode="enforced",
                    authentication_provider=auth,
                    middleware=(Middleware(AuthenticationMiddleware, provider=auth),),
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    source_scope = checked(
                        await client.post(
                            "/v1/scopes",
                            json={"title": "Source", "summary": "Source", "idempotency_key": "legacy-pub-source"},
                        ),
                        201,
                    )["scope_id"]
                    target_scope = checked(
                        await client.post(
                            "/v1/scopes",
                            json={"title": "Target", "summary": "Target", "idempotency_key": "legacy-pub-target"},
                        ),
                        201,
                    )["scope_id"]
                    for scope_id, role, key in (
                        (source_scope, "scope.admin", "legacy-agent-source-admin"),
                        (source_scope, "scope.contributor", "legacy-agent-source-contributor"),
                        (target_scope, "scope.admin", "legacy-agent-target-admin"),
                    ):
                        checked(
                            await client.post(
                                "/v1/access/bindings/create",
                                json={
                                    "subject": {"type": AGENT.type, "id": AGENT.id},
                                    "resource": {"type": "scope", "scope_id": scope_id},
                                    "role": role,
                                    "idempotency_key": key,
                                },
                            ),
                            201,
                        )
                    agent = {"Authorization": f"Bearer {AGENT.id}"}
                    checked(
                        await client.post(
                            "/v1/sources/content",
                            headers=agent,
                            json={"scope_id": source_scope, "source_id": "evidence", "content": "Verified."},
                        ),
                        202,
                    )
                    original = checked(
                        await client.post(
                            f"/v1/scopes/{source_scope}/artifacts",
                            headers=agent,
                            json={
                                "family": "handoff",
                                "content": {
                                    "schema": "powercontext.handoff.v1",
                                    "objective": "Completed task.",
                                    "state": [
                                        {
                                            "text": "Verified task state.",
                                            "citations": [
                                                {
                                                    "kind": "source",
                                                    "source_ref": {"name": "content", "source_id": "evidence"},
                                                }
                                            ],
                                        }
                                    ],
                                    "disposition": "complete",
                                    "next_action": None,
                                    "omissions": [],
                                },
                            },
                        ),
                        201,
                    )
                    publish = {
                        "source": {
                            "scope_id": source_scope,
                            "artifact": {
                                "family": "handoff",
                                "artifact_id": "handoff",
                                "revision": original["revision"],
                            },
                        },
                        "target_scope_id": target_scope,
                        "idempotency_key": "publish-legacy-audit-1",
                    }
                    original_establish = access.establish_artifact_owner
                    legacy_resources: list[ResourceRef] = []

                    async def write_with_legacy_key(resource, owner, *, idempotency_key, context):
                        if resource.scope_id == target_scope:
                            legacy_resources.append(resource)
                            idempotency_key = f"artifact-publication-owner:{resource.artifact_id}"
                        return await original_establish(
                            resource, owner, idempotency_key=idempotency_key, context=context
                        )

                    # Simulate a pre-upgrade post-commit publication whose owner relation persisted
                    # under the legacy key before the independent audit store failed.
                    audit_store.fail_owner_audits = True
                    with monkeypatch.context() as legacy_patch:
                        legacy_patch.setattr(access, "establish_artifact_owner", write_with_legacy_key)
                        checked(await client.post("/v1/artifact-publications", headers=agent, json=publish), 503)

                    [resource] = legacy_resources
                    assert resource.artifact_id is not None
                    legacy_key = f"artifact-publication-owner:{resource.artifact_id}"
                    stored = await access.artifact_owner(resource)
                    assert stored is not None
                    assert stored.owner == AGENT
                    assert stored.idempotency_key == legacy_key
                    initial_audits = [
                        item
                        for item in await access.audit.list_audit(resource=resource, limit=100)
                        if item.reason_code == "artifact-owner-established"
                    ]
                    assert initial_audits == []

                    # Retrying after upgrade while the audit store is still down must fail with 503.
                    checked(await client.post("/v1/artifact-publications", headers=agent, json=publish), 503)
                    still_missing = [
                        item
                        for item in await access.audit.list_audit(resource=resource, limit=100)
                        if item.reason_code == "artifact-owner-established"
                    ]
                    assert still_missing == []

                    # Once the audit store recovers, retrying must record the missing audit before returning 201.
                    audit_store.fail_owner_audits = False
                    recovered = checked(
                        await client.post("/v1/artifact-publications", headers=agent, json=publish), 201
                    )
                    assert recovered["target"]["artifact"]["artifact_id"] == resource.artifact_id
                    assert await access.artifact_owner(resource) == stored
                    completed_audits = [
                        item
                        for item in await access.audit.list_audit(resource=resource, limit=100)
                        if item.reason_code == "artifact-owner-established"
                    ]
                    assert len(completed_audits) == 1
                    assert completed_audits[0].principal == AGENT
                    assert completed_audits[0].target == AGENT
                    assert completed_audits[0].resource == resource

    asyncio.run(scenario())


def test_apply_reports_conflicting_ownership_without_failing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'conflict.db'}")
        app = create_server_app(
            settings=_settings(database, "disabled"),
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            scope, artifact_path, _ = await _create_legacy_data(client)
        artifact_id = artifact_path.rsplit("/", 1)[-1]

        async with open_builtin_access_control(
            database, bootstrap_administrators=(ADMIN,), deployment_id=DEPLOYMENT
        ) as access:
            app = create_server_app(
                settings=_settings(database, "enforced"),
                authentication_provider=_Authentication(),
                access_control=access,
            )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
            ):
                application = app.state.application
                original_establish = access.establish_artifact_owner
                attempts = 0

                async def conflicting_establish(resource, owner, *, idempotency_key, context):
                    nonlocal attempts
                    if resource.artifact_id == artifact_id:
                        attempts += 1
                        raise AccessConflictError("artifact-owner")
                    return await original_establish(resource, owner, idempotency_key=idempotency_key, context=context)

                monkeypatch.setattr(access, "establish_artifact_owner", conflicting_establish)
                result = await apply_ownership_migration(
                    application,
                    access,
                    [scope],
                    owner=ADMIN,
                )
                assert attempts == 1
                assert len(result.conflicts) == 1
                gap = result.conflicts[0].gap
                assert isinstance(gap, ArtifactOwnershipGap)
                assert gap.artifact_id == artifact_id
                assert result.conflicts[0].detail == "artifact-owner"
                assert result.applied

    asyncio.run(scenario())
