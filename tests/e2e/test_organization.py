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


"""Organization management and Scope access across Server replicas."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import AsyncExitStack, asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic
from typing import Any
from uuid import uuid4

import aiosqlite
import httpx
import pytest

from powercontext.builtin.authz import AccessDeniedError
from powercontext.builtin.authz.composition import open_builtin_access_control
from powercontext.builtin.authz.models import PrincipalRef
from powercontext.builtin.authz.worker import WorkerSecuritySpec, open_worker_security
from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.portability import BundleCompatibilityError
from powercontext.builtin.runtime import (
    BuiltinConfig,
    CaptureSource,
    RuntimeConfig,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment
from powercontext.builtin.runtime.processing_execution import ScopeInvocation
from powercontext.client import PowerContextClient
from powercontext.server.authentication import AuthenticationRejectedError, AuthenticationResult, ProviderReadiness
from powercontext.server.factory import create_server_app
from powercontext.server.organization.accounts import OrganizationAccount
from powercontext.server.settings import AccessControlConfig, ServerSettings
from powercontext_integration_lifecycle.bootstrap_state import BootstrapState
from powercontext_integration_lifecycle.diagnostics import DiagnosticThrottle
from powercontext_integration_lifecycle.host_profile import HostProfile
from powercontext_integration_lifecycle.scope_binding import (
    ScopeBindingSettings,
    resolve_scope_id,
    session_binding_key,
    workspace_binding_key,
)
from tests.e2e.dream_server import dream_result, submit_revision
from tests.e2e.dream_server import dream_server as _dream_server
from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE, create_scope, wait_for
from tests.e2e.plugin_server import running_server as _running_server
from tests.e2e.server_storage import prepare_server_database
from tests.processing_claims import claim_intent


class Accounts:
    def __init__(self) -> None:
        self.registered = {"admin", "mei", "outsider"}
        self.services: set[str] = set()

    async def authenticate(self, request):
        account_id = request.headers.get("authorization", "").removeprefix("Bearer ")
        if account_id in self.services:
            return AuthenticationResult(PrincipalRef(type="service", id=account_id))
        if account_id not in self.registered:
            raise AuthenticationRejectedError
        return AuthenticationResult(PrincipalRef(type="user", id=account_id))

    async def readiness(self):
        return ProviderReadiness(ready=True)

    async def account(self, principal):
        if principal.id in self.registered:
            return OrganizationAccount(principal, f"{principal.id}@example.test", principal.id)
        return None

    async def find_account(self, email):
        account_id, _, _ = email.partition("@")
        return await self.account(PrincipalRef(type="user", id=account_id))


def _headers(account: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {account}"}


@asynccontextmanager
async def _replica(settings, accounts, *, experience_generator=None, skill_generator=None):
    app = create_server_app(
        settings=settings,
        authentication_provider=accounts,
        experience_generator=experience_generator,
        skill_generator=skill_generator,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test", event_hooks={"request": [_browser_request]}
        ) as client,
    ):
        yield client


_BOOTSTRAP = {"name": "Example", "slug": "example", "email": "owner@example.test"}


async def _browser_request(request: httpx.Request) -> None:
    # The test client defaults to an operator Bearer. A browser sends only its
    # session cookie and uses the destination replica's own origin.
    if "cookie" in request.headers and "x-csrf-token" in request.headers:
        request.headers.pop("authorization", None)
        request.headers["Origin"] = str(request.url.copy_with(path="", query=None)).rstrip("/")


@asynccontextmanager
async def running_server(*args, **kwargs):
    async with _running_server(*args, **kwargs) as client:
        client.event_hooks["request"].append(_browser_request)
        yield client


@asynccontextmanager
async def dream_server(*args, **kwargs):
    async with _dream_server(*args, **kwargs) as (client, model):
        client.event_hooks["request"].append(_browser_request)
        yield client, model


async def _register(client, code: str, password: str) -> httpx.Response:
    result = await client.post("/v1/org-registration", json={"invitation_code": code, "password": password})
    # Multiple independent users share a test transport, never a cookie jar.
    client.cookies.clear()
    return result


async def _session_headers(client, response: httpx.Response) -> dict[str, str]:
    client.cookies.clear()
    assert response.status_code in (200, 204), response.text
    ((name, secret),) = response.cookies.items()
    assert secret.startswith("pc_sess_")
    headers = {"Cookie": f"{name}={secret}", "X-CSRF-Token": ""}
    info = await client.get("/v1/auth/session", headers=headers)
    assert info.status_code == 200, info.text
    headers["X-CSRF-Token"] = info.json()["csrf_token"]
    return headers


async def _personal_token(
    client, account, profile="workspace", *, scopes: tuple[str, ...] | None = None
) -> dict[str, str]:
    response = await client.post(
        "/v1/my/tokens",
        headers=account,
        json={
            "name": profile,
            "permission_profile": profile,
            "resource_mode": "all_authorized" if scopes is None else "selected",
            "scope_ids": scopes or (),
        },
    )
    assert response.status_code == 201, response.text
    return _headers(response.json()["token"])


async def _bootstrap_admin(client, operator: dict[str, str]) -> tuple[dict[str, str], str]:
    invitation = await client.post("/v1/org-bootstrap", headers=operator, json=_BOOTSTRAP)
    assert invitation.status_code == 200, invitation.text
    registration = await _register(client, invitation.json()["invitation_code"], token_urlsafe(32))
    return await _session_headers(client, registration), registration.json()["personal_scope_id"]


async def _grant_server_role(client, operator, account, role: str, deployment_id: str) -> None:
    identity = await client.get("/v1/access/me", headers=account)
    assert identity.status_code == 200, identity.text
    account_id = identity.json()["principal"]["id"]
    grant = await client.post(
        "/v1/access/bindings/create",
        headers=operator,
        json={
            "subject": {"type": "user", "id": account_id},
            "resource": {"type": "server", "deployment_id": deployment_id},
            "role": role,
            "idempotency_key": f"{role}:{account_id}",
        },
    )
    assert grant.status_code == 201, grant.text


async def _grant(
    client, admin: dict[str, str], scope_id: str, target: str, role: str = "scope.viewer", *, key: str | None = None
) -> httpx.Response:
    return await client.post(
        "/v1/access/bindings/create",
        headers=admin,
        json={
            "subject": {"type": "user", "id": target},
            "resource": {"type": "scope", "scope_id": scope_id},
            "role": role,
            "idempotency_key": key or f"{scope_id}:{target}:{role}",
        },
    )


@pytest.mark.anyio
async def test_server_run_registers_shared_database_accounts_using_only_an_invitation(tmp_path: Path):
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    database_path = tmp_path / "shared.sqlite"
    first_dir.mkdir()
    second_dir.mkdir()
    environment = {
        "POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true",
        "POWERCONTEXT_SERVER_DATABASE": json.dumps({
            "kind": "sqlite",
            "url": f"sqlite+aiosqlite:///{database_path}",
        }),
    }
    async with (
        running_server(first_dir, extra_env=environment) as first,
        running_server(second_dir, extra_env=environment) as second,
    ):
        bootstrap = {"name": "Example", "slug": "example", "email": "admin@example.test"}
        invitation = await first.post("/v1/org-bootstrap", json=bootstrap)
        assert invitation.status_code == 200, invitation.text
        replay = await second.post("/v1/org-bootstrap", json=bootstrap)
        assert replay.json() == invitation.json()
        admin_code = invitation.json()["invitation_code"]
        invalid = await _register(second, admin_code, "short")
        assert invalid.status_code == 400, invalid.text
        other = await first.post("/v1/org-bootstrap", json={**bootstrap, "email": "other@example.test"})
        assert other.status_code == 200, other.text

        password = token_urlsafe(32)
        async with PowerContextClient(str(second.base_url)) as client:
            admin_session = await client.register_organization_account(admin_code, password=password)
            assert (await client.get_scope(admin_session.personal_scope_id)).scope_id == admin_session.personal_scope_id
        logged_in = await first.post("/v1/auth/login", json={"email": bootstrap["email"], "password": password})
        admin = await _session_headers(first, logged_in)
        roster = await first.get("/v1/orgs/example/members", headers=admin)
        assert roster.status_code == 200, roster.text
        assert [member["member_kind"] for member in roster.json()] == ["admin"]
        static_identity = (await first.get("/v1/access/me")).json()["principal"]
        account_identity = (await first.get("/v1/access/me", headers=admin)).json()["principal"]
        assert (static_identity["type"], static_identity["id"]) == ("service", "server-token")
        assert (account_identity["type"], account_identity["id"]) == ("user", roster.json()[0]["account_id"])
        assert (await first.get("/v1/orgs/example/members")).status_code == 403
        assert (await first.get(f"/v1/scopes/{admin_session.personal_scope_id}")).status_code == 403
        assert (await first.post("/v1/org-bootstrap", headers=admin, json=bootstrap)).status_code == 401
        admin_pat = await _personal_token(first, admin)
        assert (await first.post("/v1/org-bootstrap", headers=admin_pat, json=bootstrap)).status_code == 403
        assert (await first.post("/v1/org-bootstrap", json=bootstrap)).status_code == 409
        assert (await _register(first, other.json()["invitation_code"], token_urlsafe(32))).status_code == 409

        invitation = await first.post(
            "/v1/orgs/example/members/invite",
            headers=admin,
            json={"email": "mei@example.test", "org_member_kind": "collaborator"},
        )
        assert invitation.status_code == 200, invitation.text
        code = invitation.json()["invitation_code"]
        member_password = token_urlsafe(32)
        results = await asyncio.gather(
            _register(first, code, member_password), _register(second, code, member_password)
        )
        original, replay = sorted(results, key=lambda r: r.status_code)
        assert (original.status_code, replay.status_code) == (200, 409)
        assert not replay.cookies
        session = original.json()
        assert session["personal_scope_id"] != admin_session.personal_scope_id
        assert (await _register(second, code, token_urlsafe(32))).status_code == 409
        original_session = await _session_headers(first, original)

        # A lost signup response is recovered by login, even on the other replica.
        credentials = {"email": "mei@example.test", "password": member_password}
        member = await _session_headers(second, await second.post("/v1/auth/login", json=credentials))
        assert member["Cookie"] != original_session["Cookie"]
        current = await second.get("/v1/my/org-session", headers=member)
        assert current.status_code == 200, current.text
        assert current.json() == session

        own_scope = session["personal_scope_id"]
        options = await second.get("/dashboard/scope-options", params={"current": own_scope}, headers=member)
        assert options.status_code == 200, options.text
        assert options.json()["current"]["scope_id"] == own_scope
        private_options = await second.get(
            "/dashboard/scope-options", params={"current": admin_session.personal_scope_id}, headers=member
        )
        assert private_options.status_code == 200, private_options.text
        assert private_options.json()["current"] is None
        assert admin_session.personal_scope_id not in private_options.text
        for secret in (
            member["Cookie"].split("=", 1)[1],
            member_password,
            sha256(member_password.encode()).hexdigest(),
        ):
            assert (await second.get("/v1/my/org-session", headers=_headers(secret))).status_code == 401

        rotation_path = "/v1/auth/password"
        malformed = await first.put(
            rotation_path,
            headers={**member, "Content-Type": "application/json"},
            content=b'{"current_password":',
        )
        assert malformed.status_code == 400, malformed.text
        assert (await first.put(rotation_path, headers=member, json={})).status_code == 400
        candidate = {"current_password": member_password, "new_password": token_urlsafe(32)}
        assert (await first.put(rotation_path, json=candidate)).status_code == 403
        # The deployment Bearer reaches routing even for paths that do not accept session cookies.
        assert (await first.put("/v1/my/account-token", json={})).status_code == 404

        principal = (await second.get("/v1/access/me", headers=member)).json()["principal"]
        pat = await _personal_token(first, member)
        assert (await second.get("/v1/access/me", headers=pat)).json()["principal"] == principal
        assert (await second.get("/v1/my/org-session", headers=pat)).status_code == 403
        async with PowerContextClient(
            str(first.base_url), token=pat["Authorization"].removeprefix("Bearer ")
        ) as client:
            assert (await client.get_access_principal()).principal.id == principal["id"]

        candidates = (token_urlsafe(32), token_urlsafe(32))
        results = await asyncio.gather(
            *(
                replica.put(
                    rotation_path,
                    headers=member,
                    json={"current_password": member_password, "new_password": password, "revoke_tokens": True},
                )
                for replica, password in zip((first, second), candidates, strict=True)
            )
        )
        (winner,) = (index for index, response in enumerate(results) if response.status_code == 204)
        assert results[1 - winner].status_code == 401, results[1 - winner].text
        replacement = await _session_headers((first, second)[winner], results[winner])
        for replica in (first, second):
            for stale in (original_session, member, pat):
                assert (await replica.get("/v1/access/me", headers=stale)).status_code == 401
            updated = await replica.get("/v1/my/org-session", headers=replacement)
            assert updated.status_code == 200, updated.text
            assert updated.json() == session
            scope = await replica.get(f"/v1/scopes/{own_scope}", headers=replacement)
            assert scope.status_code == 200, scope.text
        assert (await first.post("/v1/auth/login", json=credentials)).status_code == 401
        credentials["password"] = candidates[winner]
        assert (await second.post("/v1/auth/login", json=credentials)).status_code == 200


@pytest.mark.anyio
async def test_server_run_enables_organization_management_with_existing_bearer_auth(tmp_path: Path):
    identity_file = tmp_path / "identities.json"
    identities = [
        {
            "credential_id": "admin",
            "token_digest": sha256(ADMIN_AUTHORIZATION_VALUE.encode()).hexdigest(),
            "subject": {"type": "user", "id": "admin"},
        },
        {
            "credential_id": "mei",
            "token_digest": sha256(b"mei").hexdigest(),
            "subject": {"type": "user", "id": "mei"},
            "verified_email": "Mei@example.test",
        },
    ]
    identity_file.write_text(json.dumps({"identities": identities}), encoding="utf-8")
    identity_file.chmod(0o600)
    environment = {
        "POWERCONTEXT_SERVER_AUTH_TOKEN": None,
        "POWERCONTEXT_SERVER_AUTH_IDENTITIES_FILE": str(identity_file),
        "POWERCONTEXT_SERVER_AUTH_ADMINISTRATORS": '["user:admin"]',
    }
    async with running_server(tmp_path, extra_env=environment) as client:
        admin, admin_scope_id = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))

        invite = "/v1/orgs/example/members/invite"
        invitation = await client.post(
            invite, headers=admin, json={"email": "mei@example.test", "org_member_kind": "collaborator"}
        )
        assert invitation.status_code == 200, invitation.text
        assert invitation.json() == {"invitation_code": None}

        accept = await client.post("/v1/my/org-membership-requests/example/accept", headers=_headers("mei"))
        assert accept.status_code == 204, accept.text
        session = await client.get("/v1/my/org-session", headers=_headers("mei"))
        assert session.status_code == 200, session.text
        assert session.json()["personal_scope_id"] != admin_scope_id

        new_member = {"email": "chen@example.test", "org_member_kind": "collaborator"}
        denied = await client.post(invite, headers=_headers("mei"), json=new_member)
        assert denied.status_code == 403, denied.text
        invitation = await client.post(invite, headers=admin, json=new_member)
        assert invitation.status_code == 200, invitation.text
        assert invitation.headers["cache-control"] == "no-store"
        code = invitation.json()["invitation_code"]
        assert isinstance(code, str) and code
        assert (await _register(client, code, "short")).status_code == 400

        identities.append({
            "credential_id": "chen",
            "token_digest": sha256(b"chen").hexdigest(),
            "subject": {"type": "user", "id": "chen"},
            "verified_email": "chen@example.test",
        })
        identity_file.write_text(json.dumps({"identities": identities}), encoding="utf-8")
        assert (await _register(client, code, token_urlsafe(32))).status_code == 409
        existing = await client.post(invite, headers=admin, json=new_member)
        assert existing.json() == {"invitation_code": None}
        assert (
            await client.post("/v1/my/org-membership-requests/example/accept", headers=_headers("chen"))
        ).status_code == 204


@pytest.mark.anyio
async def test_two_servers_share_organization_onboarding_and_current_scope_permissions(tmp_path):
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'organizations.sqlite'}"),
        access=AccessControlConfig(mode="enforced"),
    )
    await asyncio.to_thread(prepare_server_storage, settings)
    await _exercise_two_replicas(settings)


async def _exercise_two_replicas(settings: ServerSettings) -> None:
    accounts = Accounts()
    async with open_builtin_access_control(
        settings.database,
        server_administrators=(PrincipalRef(type="user", id="admin"),),
        deployment_id=settings.access.deployment_id,
    ):
        pass
    operator, mei = map(_headers, ("admin", "mei"))
    admin_password = token_urlsafe(32)
    async with AsyncExitStack() as stack:
        first = await stack.enter_async_context(_replica(settings, accounts))
        second = await stack.enter_async_context(_replica(settings, accounts))
        legacy_app = create_server_app(settings=settings.model_copy(update={"access": AccessControlConfig()}))
        await stack.enter_async_context(legacy_app.router.lifespan_context(legacy_app))
        legacy = await stack.enter_async_context(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=legacy_app), base_url="http://test")
        )
        assert (await legacy.get("/v1/scopes")).status_code == 200
        old_default = (await first.get("/v1/scopes/default", headers=operator)).json()["scope_id"]
        first_code, second_code = await asyncio.gather(
            first.post("/v1/org-bootstrap", headers=operator, json=_BOOTSTRAP),
            second.post("/v1/org-bootstrap", headers=operator, json=_BOOTSTRAP),
        )
        assert first_code.status_code == second_code.status_code == 200
        assert first_code.json() == second_code.json()
        assert (await legacy.get("/v1/scopes")).status_code == 200
        code = first_code.json()["invitation_code"]
        results = await asyncio.gather(
            _register(first, code, admin_password),
            _register(second, code, admin_password),
        )
        info, replay = sorted(results, key=lambda r: r.status_code)
        assert info.status_code == 200, info.text
        assert replay.status_code == 409, replay.text
        admin = await _session_headers(first, info)
        assert (await legacy.get("/v1/scopes")).status_code == 503
        custom_standalone = await first.post(
            "/v1/scopes",
            headers=operator,
            json={
                "title": "Standalone",
                "summary": "User-managed metadata",
                "idempotency_key": "standalone",
                "external_references": [{"kind": "organization-scope-owner", "value": "dept42"}],
            },
        )
        assert custom_standalone.status_code == 201, custom_standalone.text
        custom_standalone_id = custom_standalone.json()["scope_id"]
        assert (await _grant(first, operator, custom_standalone_id, "admin")).status_code == 201
        custom_read = await second.get(f"/v1/scopes/{custom_standalone_id}", headers=operator)
        assert custom_read.status_code == 200, custom_read.text
        assert custom_read.json()["external_references"] == [{"kind": "organization-scope-owner", "value": "dept42"}]
        assert (await second.get("/v1/my/org-session", headers=admin)).json() == info.json()
        assert (await second.get("/v1/scopes/default", headers=operator)).json()["scope_id"] == old_default
        assert (await second.post("/v1/org-registration", json={})).status_code == 400
        assert (await _register(second, "bad", token_urlsafe(32))).status_code == 403
        await _grant_server_role(first, operator, admin, "server.observer", settings.access.deployment_id)

        base = "/v1/orgs/example"
        assert (await first.get(base)).status_code == 401
        assert (
            await first.post(
                f"{base}/members/invite",
                headers=admin,
                json={"email": "mei@example.test", "org_member_kind": "collaborator"},
            )
        ).status_code == 200
        assert (await second.get("/v1/my/org-membership-requests", headers=mei)).json()[0]["org_slug"] == "example"
        accept = "/v1/my/org-membership-requests/example/accept"
        assert (await second.post(accept, headers=_headers("outsider"))).status_code == 404
        outcomes = await asyncio.gather(first.post(accept, headers=mei), second.post(accept, headers=mei))
        assert [response.status_code for response in outcomes] == [204, 204]
        (member,) = (await second.get("/v1/my/orgs", headers=mei)).json()
        member_id = member["id"]
        roster = await second.get(f"{base}/members", headers=admin)
        assert roster.status_code == 200, roster.text
        profiles = {row["id"]: row for row in roster.json()}
        assert {row["account_email"] for row in profiles.values()} == {_BOOTSTRAP["email"], "mei@example.test"}
        assert profiles[member_id]["account_name"] == "mei"
        assert profiles[member_id]["account_id"] == member["account_id"]

        for path in ("teams", "projects"):
            created = await first.post(f"{base}/{path}", headers=admin, json={"name": path})
            assert created.status_code == 201, created.text
            assert (await second.get(f"{base}/{path}", headers=admin)).json() == [created.json()]
        (team,) = (await first.get(f"{base}/teams", headers=admin)).json()
        (project,) = (await first.get(f"{base}/projects", headers=admin)).json()
        team_scope = team["scope_id"]
        project_scope = project["scope_id"]
        assert (await _grant(first, admin, team_scope, "mei")).status_code == 403
        assert (await _grant(first, admin, project_scope, "outsider")).status_code == 403
        viewer_grant = await _grant(first, admin, project_scope, "mei")
        assert viewer_grant.status_code == 201, viewer_grant.text
        for scope_id in (team_scope, project_scope):
            resource = {"type": "scope", "scope_id": scope_id}
            for path, payload in (
                ("/v1/access/bindings/list", {"management_resource": resource}),
                ("/v1/access/audit/list", {"resource": resource}),
            ):
                assert (await second.post(path, headers=operator, json=payload)).status_code == 403
                # Team creation grants binding governance, not access to team audit data.
                expected = 403 if scope_id == team_scope and path == "/v1/access/audit/list" else 200
                assert (await second.post(path, headers=admin, json=payload)).status_code == expected
        assert (
            await second.post("/v1/access/ownership/plan", headers=operator, json={"scope_ids": [project_scope]})
        ).status_code == 403
        binding = viewer_grant.json()
        assert (
            await second.post(
                "/v1/access/bindings/revoke",
                headers=operator,
                json={
                    "binding_id": binding["binding_id"],
                    "expected_version": binding["version"],
                    "idempotency_key": "deployment-admin-project-revoke",
                },
            )
        ).status_code == 403
        assert (
            await first.put(f"{base}/members/{member_id}/team", headers=admin, json={"team_id": team["team_id"]})
        ).status_code == 204
        assert (await _grant(first, admin, team_scope, "mei")).status_code == 201
        assert (await second.get(f"/v1/scopes/{team_scope}", headers=mei)).status_code == 200
        assert (await second.get(f"/v1/scopes/{project_scope}", headers=admin)).status_code == 200
        assert (await second.get(f"{base}/projects", headers=mei)).json() == [project]
        resources = await second.post(
            "/v1/access/resources/list", headers=mei, json={"resource_type": "scope", "action": "scope.read"}
        )
        assert resources.status_code == 200, resources.text
        owned = {row["scope_id"] for row in resources.json()["items"]}
        (personal,) = owned - {team_scope, project_scope}
        assert (await second.get("/v1/my/org-session", headers=mei)).json() == {
            "org_slug": "example",
            "personal_scope_id": personal,
        }
        assert (await second.get(f"/v1/scopes/{personal}", headers=admin)).status_code == 403
        catalog = await second.get("/v1/scopes", headers=admin)
        assert catalog.status_code == 200, catalog.text
        listed = {scope["scope_id"] for scope in catalog.json()["items"]}
        assert {old_default, info.json()["personal_scope_id"]} <= listed
        assert project_scope in listed
        assert listed.isdisjoint({personal, team_scope})
        page = await second.get("/v1/scopes", params={"limit": len(listed)}, headers=admin)
        assert page.status_code == 200, page.text
        assert [scope["scope_id"] for scope in page.json()["items"]] == sorted(listed)
        assert page.json()["next_cursor"] is None
        stats = await second.post("/v1/stats", headers=admin, json={"selection": {"mode": "all"}})
        assert stats.status_code == 200, stats.text
        assert set(stats.json()["scope_ids"]) == listed

        standalone = await first.post(
            "/v1/scopes",
            headers=operator,
            json={
                "title": "Standalone",
                "summary": "A standalone Scope with a team reference",
                "context_references": [team_scope],
                "idempotency_key": "standalone-with-team-reference",
            },
        )
        assert standalone.status_code == 201, standalone.text
        standalone_id = standalone.json()["scope_id"]
        assert (await _grant(first, operator, standalone_id, "mei")).status_code == 201
        prepare = {"scope_id": standalone_id, "query": "team memory", "max_bytes": 8000}
        assert (await second.post("/v1/context/prepare", headers=mei, json=prepare)).status_code == 200

        assert (
            await first.put(f"{base}/members/{member_id}/team", headers=admin, json={"team_id": None})
        ).status_code == 204
        assert (await second.get(f"/v1/scopes/{team_scope}", headers=mei)).status_code == 403
        assert (await second.post("/v1/context/prepare", headers=mei, json=prepare)).status_code == 403
        assert (await second.get(f"/v1/scopes/{standalone_id}", headers=mei)).status_code == 200
        assert (await second.get(f"/v1/scopes/{project_scope}", headers=mei)).status_code == 200
        assert (await first.delete(f"{base}/members/{member_id}", headers=admin)).status_code == 204
        assert (await second.get(f"/v1/scopes/{project_scope}", headers=mei)).status_code == 403
        assert (await second.get(f"/v1/scopes/{personal}", headers=mei)).status_code == 403
        assert (await second.get("/v1/my/orgs", headers=mei)).json() == []

        invite = f"{base}/members/invite"
        new_member = {"email": "chen@example.test", "org_member_kind": "collaborator"}
        invitation = await first.post(invite, headers=admin, json=new_member)
        assert invitation.status_code == 200, invitation.text
        code = invitation.json()["invitation_code"]
        retry = await second.post(invite, headers=admin, json=new_member)
        assert retry.json() == {"invitation_code": code}
        chen_password = token_urlsafe(32)
        signup = await _register(second, code, chen_password)
        assert signup.status_code == 200, signup.text
        chen = await _session_headers(second, signup)
        assert (await _register(first, code, chen_password)).status_code == 409
        assert (await _register(first, code, token_urlsafe(32))).status_code == 409

    async with _replica(settings, accounts) as restarted:
        assert (await restarted.get(f"{base}/projects", headers=admin)).json() == [project]
        assert (
            await restarted.get(f"/v1/scopes/{signup.json()['personal_scope_id']}", headers=chen)
        ).status_code == 200


async def _seed_organization_admin(settings: ServerSettings) -> None:
    await asyncio.to_thread(prepare_server_storage, settings)
    async with open_builtin_access_control(
        settings.database,
        server_administrators=(PrincipalRef(type="user", id="admin"),),
        deployment_id=settings.access.deployment_id,
    ):
        pass


async def _join_organization(client, admin, email="member@example.test", kind="collaborator"):
    invitation = await client.post(
        "/v1/orgs/example/members/invite", headers=admin, json={"email": email, "org_member_kind": kind}
    )
    assert invitation.status_code == 200, invitation.text
    registration = await _register(client, invitation.json()["invitation_code"], token_urlsafe(32))
    headers = await _session_headers(client, registration)
    (member,) = (await client.get("/v1/my/orgs", headers=headers)).json()
    return headers, member


async def _create_entity(client, admin, kind="projects", name="Search"):
    result = await client.post(f"/v1/orgs/example/{kind}", headers=admin, json={"name": name})
    assert result.status_code == 201, result.text
    return result.json()


async def _bindings(client, actor, scope, **filters):
    return await client.post(
        "/v1/access/bindings/list",
        headers=actor,
        json={"management_resource": {"type": "scope", "scope_id": scope}, "state": "active", **filters},
    )


async def _revoke(client, actor, binding):
    return await client.post(
        "/v1/access/bindings/revoke",
        headers=actor,
        json={
            "binding_id": binding["binding_id"],
            "expected_version": binding["version"],
            "idempotency_key": f"revoke-{binding['binding_id']}",
        },
    )


@pytest.mark.anyio
async def test_project_creator_can_contribute_without_exposing_content_to_other_admins(tmp_path):
    async with running_server(tmp_path) as client:
        creator, personal = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        admin, member = await _join_organization(client, creator, kind="admin")
        scope = (await _create_entity(client, creator))["scope_id"]
        source = {"scope_id": scope, "source_id": "first", "content": "Project notes"}
        assert (await client.get(f"/v1/scopes/{scope}", headers=creator)).status_code == 200
        created = await client.post("/v1/sources/content", headers=await _personal_token(client, creator), json=source)
        assert created.status_code == 202, created.text
        assert (
            await client.post(
                "/v1/sources/content",
                headers=await _personal_token(client, admin),
                json={**source, "source_id": "other"},
            )
        ).status_code == 403
        for restricted in (scope, personal):
            assert (await client.get(f"/v1/scopes/{restricted}", headers=admin)).status_code == 403
        services = await _bindings(client, admin, personal)
        assert services.status_code == 200, services.text
        assert services.json() == {"items": [], "next_cursor": None}
        assert (await _grant(client, admin, personal, member["account_id"])).status_code == 403
        assert (await _bindings(client, admin, scope)).status_code == 200
        # A deployment credential manages independent Scopes, not the organization's resources.
        standalone = await client.post(
            "/v1/scopes",
            json={"title": "Independent", "summary": "Unmanaged", "idempotency_key": "independent"},
        )
        assert standalone.status_code == 201, standalone.text
        independent = standalone.json()["scope_id"]
        operator = _headers(ADMIN_AUTHORIZATION_VALUE)
        assert (await _bindings(client, operator, independent)).status_code == 200
        assert (await _bindings(client, operator, scope)).status_code == 403
        assert (await _bindings(client, admin, independent)).status_code == 403
        check = await client.post(
            "/v1/access/check",
            headers=admin,
            json={
                "match": "all",
                "requirements": [{"resource": {"type": "scope", "scope_id": scope}, "action": "scope.admin"}],
            },
        )
        assert check.status_code == 200 and not check.json()["allowed"], check.text


@pytest.mark.anyio
async def test_organization_admin_can_recover_project_without_a_permanent_binding(tmp_path):
    async with running_server(tmp_path) as client:
        creator, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        admin, member = await _join_organization(client, creator)
        delegate, target = await _join_organization(client, creator, "delegate@example.test")
        scope = (await _create_entity(client, creator))["scope_id"]
        assert (await _bindings(client, admin, scope)).status_code == 403
        path = f"/v1/orgs/example/members/{member['id']}/edit"
        assert (await client.post(path, headers=creator, json={"member_kind": "admin"})).status_code == 204
        bindings = await _bindings(client, admin, scope)
        assert bindings.status_code == 200, bindings.text
        (initial,) = [item for item in bindings.json()["items"] if item["role"] == "scope.admin"]
        deadline = datetime.now(UTC) + timedelta(seconds=5)
        replaced = await client.post(
            "/v1/access/bindings/replace",
            headers=admin,
            json={
                "binding_id": initial["binding_id"],
                "expected_version": initial["version"],
                "replacement": {
                    "subject": {"type": "user", "id": target["account_id"]},
                    "expires_at": deadline.isoformat(),
                },
                "idempotency_key": "temporary-delegation",
            },
        )
        assert replaced.status_code == 200, replaced.text
        assert (await _bindings(client, delegate, scope)).status_code == 200
        await asyncio.sleep(max(0, (deadline - datetime.now(UTC)).total_seconds()))
        assert (await _bindings(client, delegate, scope)).status_code == 403
        permanent = await _grant(client, admin, scope, target["account_id"], "scope.admin")
        assert permanent.status_code == 201, permanent.text
        assert (await client.post(path, headers=creator, json={"member_kind": "collaborator"})).status_code == 204
        assert (await _bindings(client, admin, scope)).status_code == 403
        assert (await _bindings(client, delegate, scope)).status_code == 200
        assert (await client.post(path, headers=admin, json={"member_kind": "admin"})).status_code == 403
        assert (await client.post(path, headers=creator, json={"member_kind": "admin"})).status_code == 204
        assert (await _revoke(client, admin, permanent.json())).status_code == 200
        assert (await _bindings(client, delegate, scope)).status_code == 403
        assert (await client.get(f"/v1/scopes/{scope}", headers=admin)).status_code == 403


@pytest.mark.anyio
async def test_delegated_project_admin_can_grant_only_in_that_project(tmp_path):
    async with running_server(tmp_path) as client:
        admin, personal = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        delegate, member = await _join_organization(client, admin)
        reader, target = await _join_organization(client, admin, "reader@example.test")
        scope = (await _create_entity(client, admin))["scope_id"]
        other = (await _create_entity(client, admin, name="Other"))["scope_id"]
        delegated = await _grant(client, admin, scope, member["account_id"], "scope.admin")
        assert delegated.status_code == 201, delegated.text
        granted = await _grant(client, delegate, scope, target["account_id"])
        assert granted.status_code == 201, granted.text
        assert (await client.get(f"/v1/scopes/{scope}", headers=reader)).status_code == 200
        assert (await client.get(f"/v1/scopes/{scope}", headers=delegate)).status_code == 403
        assert (await client.get("/v1/orgs/example/members", headers=delegate)).status_code == 403
        for restricted in (other, personal):
            assert (await _grant(client, delegate, restricted, target["account_id"])).status_code == 403
        assert (await _revoke(client, delegate, granted.json())).status_code == 200
        assert (await client.get(f"/v1/scopes/{scope}", headers=reader)).status_code == 403
        assert (await _revoke(client, admin, delegated.json())).status_code == 200
        assert (await _bindings(client, delegate, scope)).status_code == 403


@pytest.mark.anyio
async def test_team_switch_revokes_old_grants_without_changing_project_access(tmp_path):
    async with running_server(tmp_path) as client:
        creator, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        user, member = await _join_organization(client, creator)
        team = await _create_entity(client, creator, "teams")
        other = await _create_entity(client, creator, "teams", "Other")
        project = (await _create_entity(client, creator))["scope_id"]
        scope = team["scope_id"]
        path = f"/v1/orgs/example/members/{member['id']}/team"
        account = member["account_id"]
        assert (await client.get(f"/v1/scopes/{scope}", headers=creator)).status_code == 403
        assert (await _grant(client, creator, scope, account, "scope.admin")).status_code == 403
        assert (await client.put(path, headers=creator, json={"team_id": team["team_id"]})).status_code == 204
        assert (await _grant(client, creator, scope, account)).status_code == 201
        assert (await _grant(client, creator, project, account)).status_code == 201
        assert (await _grant(client, creator, scope, account, "scope.admin")).status_code == 201
        assert (await client.put(path, headers=creator, json={"team_id": team["team_id"]})).status_code == 204
        assert (await client.get(f"/v1/scopes/{scope}", headers=user)).status_code == 200
        assert (await _bindings(client, user, scope)).status_code == 200
        for team_id in (other["team_id"], team["team_id"]):
            assert (await client.put(path, headers=creator, json={"team_id": team_id})).status_code == 204
            assert (await client.get(f"/v1/scopes/{scope}", headers=user)).status_code == 403
            assert (await _bindings(client, user, scope)).status_code == 403
            assert (await client.get(f"/v1/scopes/{project}", headers=user)).status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["teams", "projects"])
async def test_managed_artifact_owner_needs_current_scope_access(tmp_path, kind):
    async with running_server(tmp_path) as client:
        admin, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        author, member = await _join_organization(client, admin)
        account = member["account_id"]
        entity = await _create_entity(client, admin, kind)
        scope = entity["scope_id"]
        team_path = f"/v1/orgs/example/members/{member['id']}/team"
        if kind == "teams":
            assert (await client.put(team_path, headers=admin, json={"team_id": entity["team_id"]})).status_code == 204
        grant = await _grant(client, admin, scope, account, "scope.contributor")
        assert grant.status_code == 201
        created = await client.post(
            "/v1/memory/remember",
            headers=await _personal_token(client, author),
            json={"scope_id": scope, "kind": "preference", "text": "Use SQL."},
        )
        assert created.status_code == 200, created.text
        artifact_id = created.json()["records"][0]["artifact"]["artifact_id"]
        path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}"
        identity = {"family": "atomic-memory", "artifact_id": artifact_id}
        resource = {"type": "artifact", "scope_id": scope, "identity": identity}
        tags = await client.get(f"{path}/tags", headers=author)
        assert tags.status_code == 200
        headers = {**author, "If-Match": tags.headers["ETag"]}

        async def check(action):
            result = await client.post(
                "/v1/access/check",
                headers=author,
                json={"match": "all", "requirements": [{"action": action, "resource": resource}]},
            )
            assert result.status_code == 200, result.text
            return result.json()["allowed"]

        async def listed(action):
            result = await client.post(
                "/v1/access/resources/list",
                headers=author,
                json={"action": action, "resource_type": "artifact", "family": "atomic-memory"},
            )
            assert result.status_code == 200, result.text
            return any(item["scope_id"] == scope and item["identity"] == identity for item in result.json()["items"])

        assert await check("artifact.write") and await listed("artifact.write")
        if kind == "teams":
            other = await _create_entity(client, admin, "teams", "Other")
            assert (await client.put(team_path, headers=admin, json={"team_id": other["team_id"]})).status_code == 204
            assert (await client.get(path, headers=author)).status_code == 403
            assert (await client.put(team_path, headers=admin, json={"team_id": entity["team_id"]})).status_code == 204
        else:
            assert (await _revoke(client, admin, grant.json())).status_code == 200
            assert (await _grant(client, admin, scope, account, "scope.admin")).status_code == 201
            assert (await _bindings(client, author, scope)).status_code == 200

        assert (await client.get(f"/v1/scopes/{scope}", headers=author)).status_code == 403
        assert (await client.get(path, headers=author)).status_code == 403
        assert not await check("artifact.read") and not await listed("artifact.read")
        assert not await check("artifact.write") and not await listed("artifact.write")
        denied = await client.put(f"{path}/tags", headers=headers, json={"tags": ["blocked"]})
        assert denied.status_code == 403, denied.text

        if kind == "projects":
            shared = await client.post(
                "/v1/access/bindings/create",
                headers=admin,
                json={
                    "subject": {"type": "user", "id": account},
                    "resource": resource,
                    "role": "artifact.viewer",
                    "idempotency_key": "explicit-share",
                },
            )
            assert shared.status_code == 201, shared.text
        else:
            assert (await _grant(client, admin, scope, account)).status_code == 201
            assert not await check("artifact.share")
        assert (await client.get(path, headers=author)).status_code == 200
        assert await check("artifact.read") and await listed("artifact.read")
        assert not await check("artifact.write") and not await listed("artifact.write")
        denied = await client.put(f"{path}/tags", headers=headers, json={"tags": ["blocked"]})
        assert denied.status_code == 403, denied.text

        restored = await _grant(client, admin, scope, account, "scope.contributor", key="restore-contributor")
        assert restored.status_code == 201, restored.text
        updated = await client.put(f"{path}/tags", headers=headers, json={"tags": ["restored"]})
        assert updated.status_code == 200, updated.text
        assert (await client.get(f"{path}/tags", headers=author)).json()["tags"] == ["restored"]


@pytest.mark.anyio
async def test_standalone_artifact_ownership_survives_scope_grant_revocation(tmp_path):
    async with running_server(tmp_path) as client:
        operator = _headers(ADMIN_AUTHORIZATION_VALUE)
        admin, _ = await _bootstrap_admin(client, operator)
        author, member = await _join_organization(client, admin)
        scope = await create_scope(client, "Independent")
        grant = await _grant(client, operator, scope, member["account_id"], "scope.contributor")
        assert grant.status_code == 201, grant.text
        created = await client.post(
            "/v1/memory/remember",
            headers=await _personal_token(client, author),
            json={"scope_id": scope, "kind": "preference", "text": "Use SQL."},
        )
        assert created.status_code == 200, created.text
        artifact_id = created.json()["records"][0]["artifact"]["artifact_id"]
        assert (await _revoke(client, operator, grant.json())).status_code == 200
        assert (await client.get(f"/v1/scopes/{scope}", headers=author)).status_code == 403
        path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/tags"
        tags = await client.get(path, headers=author)
        assert tags.status_code == 200, tags.text
        updated = await client.put(
            path, headers={**author, "If-Match": tags.headers["ETag"]}, json={"tags": ["independent"]}
        )
        assert updated.status_code == 200, updated.text


@pytest.mark.anyio
async def test_roster_discloses_personal_scope_ids_only_to_active_organization_admins(tmp_path):
    async with running_server(tmp_path) as client:
        operator = _headers(ADMIN_AUTHORIZATION_VALUE)
        admin, admin_scope = await _bootstrap_admin(client, operator)
        member, membership = await _join_organization(client, admin)
        personal = (await client.get("/v1/my/org-session", headers=member)).json()["personal_scope_id"]
        members = "/v1/orgs/example/members"
        invitation = await client.post(
            f"{members}/invite", headers=admin, json={"email": "pending@example.test", "org_member_kind": "admin"}
        )
        assert invitation.status_code == 200, invitation.text
        for actor in (operator, member):
            denied = await client.get(members, headers=actor)
            assert denied.status_code == 403 and admin_scope not in denied.text and personal not in denied.text
        for actor in (admin, member):
            (own,) = (await client.get("/v1/my/orgs", headers=actor)).json()
            assert "personal_scope_id" not in own

        edit = f"{members}/{membership['id']}/edit"
        assert (await client.post(edit, headers=admin, json={"member_kind": "admin"})).status_code == 204
        roster = await client.get(members, headers=member)
        assert roster.status_code == 200, roster.text
        assert roster.headers["cache-control"] == "no-store"
        by_email = {row["account_email"]: row["personal_scope_id"] for row in roster.json()}
        assert by_email == {
            _BOOTSTRAP["email"]: admin_scope,
            "member@example.test": personal,
            "pending@example.test": None,
        }
        assert (await client.get(f"/v1/scopes/{admin_scope}", headers=member)).status_code == 403
        assert (await client.post(edit, headers=admin, json={"member_kind": "collaborator"})).status_code == 204
        assert (await client.get(members, headers=member)).status_code == 403
        assert (await _bindings(client, member, admin_scope)).status_code == 403


@pytest.mark.anyio
async def test_removed_creator_rejoins_without_old_access_and_admin_can_manage_both_scopes(tmp_path):
    async with running_server(tmp_path) as client:
        creator, old_personal = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        admin, successor = await _join_organization(client, creator, kind="admin")
        (owner,) = (await client.get("/v1/my/orgs", headers=creator)).json()
        project = (await _create_entity(client, creator))["scope_id"]
        team = (await _create_entity(client, creator, "teams"))["scope_id"]
        members = "/v1/orgs/example/members"
        previous_pat = await _personal_token(client, creator)
        assert (await client.get(f"/v1/scopes/{project}", headers=previous_pat)).status_code == 200
        removed = await client.delete(f"{members}/{owner['id']}", headers=admin)
        assert removed.status_code == 204, removed.text
        (remaining,) = (await client.get(members, headers=admin)).json()
        assert remaining["id"] == successor["id"]
        assert (await client.get(f"/v1/scopes/{project}", headers=previous_pat)).status_code == 401
        assert (await client.delete(f"{members}/{successor['id']}", headers=admin)).status_code == 403
        assert (
            await client.post(f"{members}/{successor['id']}/edit", headers=admin, json={"member_kind": "collaborator"})
        ).status_code == 403
        for scope in (project, team):
            assert (await _bindings(client, admin, scope)).status_code == 200
            assert (await client.get(f"/v1/scopes/{scope}", headers=admin)).status_code == 403
        invite = await client.post(
            f"{members}/invite", headers=admin, json={"email": _BOOTSTRAP["email"], "org_member_kind": "collaborator"}
        )
        assert invite.status_code == 200, invite.text
        accepted = await client.post("/v1/my/org-membership-requests/example/accept", headers=creator)
        assert accepted.status_code == 204, accepted.text
        session = await client.get("/v1/my/org-session", headers=creator)
        assert session.status_code == 200 and session.json()["personal_scope_id"] != old_personal
        roster = await client.get(members, headers=admin)
        assert old_personal not in roster.text
        (rejoined,) = [row for row in roster.json() if row["account_id"] == owner["account_id"]]
        assert rejoined["personal_scope_id"] == session.json()["personal_scope_id"]
        for scope in (project, team, old_personal):
            assert (await _bindings(client, creator, scope)).status_code == 403
            assert (await client.get(f"/v1/scopes/{scope}", headers=creator)).status_code == 403
        assert (await _grant(client, admin, project, owner["account_id"])).status_code == 201
        assert (await client.get(f"/v1/scopes/{project}", headers=creator)).status_code == 200
        assert (await client.get(f"/v1/scopes/{project}", headers=previous_pat)).status_code == 401
        assert (
            await client.get(f"/v1/scopes/{project}", headers=await _personal_token(client, creator))
        ).status_code == 200


@pytest.mark.anyio
async def test_project_discovery_does_not_wait_for_audit_writes(tmp_path: Path):
    database_path = tmp_path / "shared.sqlite"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database_path}", busy_timeout_ms=1_000),
        access=AccessControlConfig(mode="enforced"),
    )
    await _seed_organization_admin(settings)
    accounts = Accounts()
    mei = _headers("mei")
    projects_path = "/v1/orgs/example/projects"
    async with _replica(settings, accounts) as first, _replica(settings, accounts) as second:
        admin, _ = await _bootstrap_admin(first, _headers("admin"))
        invite = await first.post(
            "/v1/orgs/example/members/invite",
            headers=admin,
            json={"email": "mei@example.test", "org_member_kind": "collaborator"},
        )
        assert invite.status_code == 200, invite.text
        accepted = await second.post("/v1/my/org-membership-requests/example/accept", headers=mei)
        assert accepted.status_code == 204, accepted.text
        visible = await first.post(projects_path, headers=admin, json={"name": "Visible"})
        hidden = await first.post(projects_path, headers=admin, json={"name": "Hidden"})
        assert visible.status_code == hidden.status_code == 201
        management_only = await first.post(
            "/v1/access/bindings/create",
            headers=admin,
            json={
                "subject": {"type": "user", "id": "mei"},
                "resource": {"type": "scope", "scope_id": hidden.json()["scope_id"]},
                "role": "scope.admin",
                "idempotency_key": "project-management-without-read",
            },
        )
        assert management_only.status_code == 201, management_only.text
        scope_id = visible.json()["scope_id"]
        grant = await _grant(first, admin, scope_id, "mei")
        assert grant.status_code == 201, grant.text

        async with aiosqlite.connect(database_path) as writer:
            await writer.execute("BEGIN IMMEDIATE")
            responses = await asyncio.gather(
                *(client.get(projects_path, headers=mei) for client in (first, second) for _ in range(4))
            )
            await writer.rollback()
        for response in responses:
            assert response.status_code == 200, response.text
            assert response.json() == [visible.json()]

        scope_read = await second.get(f"/v1/scopes/{scope_id}", headers=mei)
        assert scope_read.status_code == 200, scope_read.text
        audit = await first.post(
            "/v1/access/audit/list",
            headers=admin,
            json={"resource": {"type": "scope", "scope_id": scope_id}, "action": "scope.read"},
        )
        assert audit.status_code == 200, audit.text
        (event,) = audit.json()["items"]
        assert event["allowed"] is True

        binding = grant.json()
        revoked = await first.post(
            "/v1/access/bindings/revoke",
            headers=admin,
            json={
                "binding_id": binding["binding_id"],
                "expected_version": binding["version"],
                "idempotency_key": "revoke-visible-project",
            },
        )
        assert revoked.status_code == 200, revoked.text
        after_revoke = await second.get(projects_path, headers=mei)
        assert after_revoke.status_code == 200, after_revoke.text
        assert after_revoke.json() == []


@pytest.mark.anyio
async def test_managed_scope_background_processing_requires_current_service_grant(tmp_path: Path):
    worker_id = "worker"
    accounts = Accounts()
    accounts.services.add(worker_id)
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'background.sqlite'}")
    settings = ServerSettings(
        database=config,
        access=AccessControlConfig(
            mode="enforced",
            background_principal_id=worker_id,
        ),
    )
    await _seed_organization_admin(settings)
    operator, mei = _headers("admin"), _headers("mei")
    async with _replica(settings, accounts) as client, SQLiteProfile.open(config, tables=()) as profile:
        admin, _ = await _bootstrap_admin(client, operator)
        base = "/v1/orgs/example"
        await client.post(
            f"{base}/members/invite",
            headers=admin,
            json={"email": "mei@example.test", "org_member_kind": "collaborator"},
        )
        assert (await client.post("/v1/my/org-membership-requests/example/accept", headers=mei)).status_code == 204
        scope_id = (await client.get("/v1/my/org-session", headers=mei)).json()["personal_scope_id"]
        (member,) = (await client.get("/v1/my/orgs", headers=mei)).json()
        project = await client.post(f"{base}/projects", headers=admin, json={"name": "Search"})
        assert project.status_code == 201, project.text
        project_scope = project.json()["scope_id"]
        binding_name = FAMILY_BINDINGS["memory"]
        async with profile.database.transaction() as connection:
            pending = await ArtifactProcessingIntentRepository().request(connection, scope_id, binding_name)
            await claim_intent(connection, scope_id, binding_name, worker_id)
        assignment = ArtifactProcessingWorkAssignment(
            binding_name=binding_name,
            scope_id=scope_id,
            artifact_family="memory",
            claimed_request_generation=pending.requested_generation,
            worker_id=worker_id,
        )
        with pytest.raises(AccessDeniedError):
            async with profile.database.transaction() as connection:
                await ScopeInvocation(assignment).start(connection)

        spec = WorkerSecuritySpec(
            principal=PrincipalRef(type="service", id=worker_id),
            deployment_id=settings.access.deployment_id,
        )
        other_spec = WorkerSecuritySpec(
            principal=PrincipalRef(type="service", id="other-worker"),
            deployment_id=settings.access.deployment_id,
        )
        async with (
            open_worker_security(spec.model_dump(mode="json"), profile.database) as worker,
            open_worker_security(other_spec.model_dump(mode="json"), profile.database) as other_worker,
        ):
            assert worker is not None and other_worker is not None
            with pytest.raises(AccessDeniedError):
                await other_worker.authorize_scope(scope_id)
            await worker.authorize_scope(scope_id)
            assert (await client.get(f"/v1/scopes/{scope_id}", headers=_headers(worker_id))).status_code == 403
            assert (await client.delete(f"{base}/members/{member['id']}", headers=admin)).status_code == 204
            async with profile.database.transaction() as connection:
                await worker.authorize_transaction(connection, scope_id)

            await worker.authorize_scope(project_scope)
            bindings = await client.post(
                "/v1/access/bindings/list",
                headers=admin,
                json={"management_resource": {"type": "scope", "scope_id": project_scope}},
            )
            assert bindings.status_code == 200, bindings.text
            binding = next(
                item
                for item in bindings.json()["items"]
                if item["subject"] == {"type": "service", "id": worker_id, "description": None}
            )
            revoked = await client.post(
                "/v1/access/bindings/revoke",
                headers=admin,
                json={
                    "binding_id": binding["binding_id"],
                    "expected_version": binding["version"],
                    "idempotency_key": "background-revoke",
                },
            )
            assert revoked.is_success, revoked.text
            with pytest.raises(AccessDeniedError):
                await worker.authorize_scope(project_scope)
            regranted = await client.post(
                "/v1/access/bindings/create",
                headers=admin,
                json={
                    "subject": {"type": "service", "id": worker_id},
                    "resource": {"type": "scope", "scope_id": project_scope},
                    "role": "scope.contributor",
                    "idempotency_key": "background-regrant",
                },
            )
            assert regranted.status_code == 201, regranted.text
            await worker.authorize_scope(project_scope)


@pytest.mark.anyio
async def test_managed_scope_auto_approval_tracks_service_grant_across_replicas(tmp_path: Path):
    from tests.e2e.test_reviewed_generation import _ExperienceGenerator, _SkillGenerator

    reviewer_id = "automatic-reviewer"
    accounts = Accounts()
    member = _headers("mei")
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'approval.sqlite'}"),
        access=AccessControlConfig(mode="enforced", background_principal_id=reviewer_id),
        runtime=RuntimeConfig(artifact_processing_families=()),
    )
    await _seed_organization_admin(settings)

    async def grant(client, subject: PrincipalRef, role: str):
        response = await client.post(
            "/v1/access/bindings/create",
            headers=admin,
            json={
                "subject": {"type": subject.type, "id": subject.id},
                "resource": {"type": "scope", "scope_id": scope_id},
                "role": role,
                "idempotency_key": f"{subject.id}:{role}",
            },
        )
        assert response.status_code == 201, response.text
        return response.json()

    async def generate_experience(client, source_id: str):
        capture = await client.post(
            "/v1/sources/content",
            headers=member,
            json={"scope_id": scope_id, "source_id": source_id, "content": f"Evidence for {source_id}"},
        )
        assert capture.status_code == 202, capture.text
        generated = await client.post(
            "/v1/experience/generate",
            headers=member,
            json={"scope_id": scope_id, "source_refs": [capture.json()["source"]], "artifact_refs": []},
        )
        assert generated.status_code == 200, generated.text
        return generated.json()["candidate"]

    async with _replica(settings, accounts, experience_generator=_ExperienceGenerator()) as first:
        admin, _ = await _bootstrap_admin(first, _headers("admin"))
        invited = await first.post(
            "/v1/orgs/example/members/invite",
            headers=admin,
            json={"email": "mei@example.test", "org_member_kind": "collaborator"},
        )
        assert invited.status_code == 200, invited.text
        accepted = await first.post("/v1/my/org-membership-requests/example/accept", headers=member)
        assert accepted.status_code == 204, accepted.text
        project = await first.post("/v1/orgs/example/projects", headers=admin, json={"name": "Review"})
        assert project.status_code == 201, project.text
        scope_id = project.json()["scope_id"]
        member_principal = PrincipalRef(type="user", id="mei")
        await grant(first, member_principal, "scope.contributor")
        await grant(first, member_principal, "scope.reviewer")
        seed = await generate_experience(first, "seed")
        approved = await first.post(
            "/v1/candidates/approve",
            headers=member,
            json={"scope_id": scope_id, "candidate_id": seed["candidate_id"], "expected_version": seed["version"]},
        )
        assert approved.status_code == 200, approved.text
        published_experience = approved.json()["result_artifact"]

    async def check_generation(client, phase: str, *, auto_approved: bool):
        experience = await generate_experience(client, phase)
        skill = await client.post(
            "/v1/skill/generate",
            headers=member,
            json={
                "scope_id": scope_id,
                "origin": "experience",
                "source_refs": experience["source_refs"],
                "artifact_refs": [published_experience],
            },
        )
        assert skill.status_code == 200, skill.text
        for candidate in (experience, skill.json()["candidate"]):
            if auto_approved:
                assert candidate["status"] == "approved"
                assert candidate["auto_approved_by"] == f"service:{reviewer_id}"
                assert candidate["result_artifact"]["revision"] == 1
            else:
                assert candidate["status"] == "pending"
                assert candidate.get("auto_approved_by") is None
                assert candidate.get("result_artifact") is None

    settings = settings.model_copy(
        update={
            "runtime": RuntimeConfig(
                artifact_processing_families=(),
                experience_auto_approve_scopes=(scope_id,),
                skill_auto_approve_scopes=(scope_id,),
            )
        }
    )
    async with (
        _replica(settings, accounts) as first,
        _replica(
            settings, accounts, experience_generator=_ExperienceGenerator(), skill_generator=_SkillGenerator()
        ) as second,
    ):
        await check_generation(second, "before-grant", auto_approved=False)
        binding = await grant(first, PrincipalRef(type="service", id=reviewer_id), "scope.reviewer")
        await check_generation(second, "after-grant", auto_approved=True)
        revoked = await first.post(
            "/v1/access/bindings/revoke",
            headers=admin,
            json={
                "binding_id": binding["binding_id"],
                "expected_version": binding["version"],
                "idempotency_key": "revoke-reviewer",
            },
        )
        assert revoked.status_code == 200, revoked.text
        await check_generation(second, "after-revoke", auto_approved=False)


@pytest.mark.anyio
async def test_managed_scope_archive_requires_same_organization_and_owner(tmp_path: Path):
    source_path = tmp_path / "source.sqlite"
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{source_path}")
    settings = ServerSettings(database=config, access=AccessControlConfig(mode="enforced"))
    await _seed_organization_admin(settings)
    async with _replica(settings, Accounts()) as client:
        operator = _headers("admin")
        admin, _ = await _bootstrap_admin(client, operator)
        parent = await client.post(
            "/v1/scopes",
            headers=operator,
            json={"title": "Independent", "summary": "Standalone Scope", "idempotency_key": "independent"},
        )
        assert parent.status_code == 201, parent.text
        created = await client.post("/v1/orgs/example/projects", headers=admin, json={"name": "Search"})
        assert created.status_code == 201, created.text
        scope_id = created.json()["scope_id"]
        child = {"title": "Study", "summary": "Independent work", "parent_scope_id": scope_id}
        attached = await client.post("/v1/scopes", headers=operator, json={**child, "idempotency_key": "study"})
        assert attached.status_code == 422, attached.text
        moved = await client.put(
            f"/v1/scopes/{parent.json()['scope_id']}", headers=operator, json={**child, "expected_version": 1}
        )
        assert moved.status_code == 422, moved.text
        rejected = await client.put(
            f"/v1/scopes/{scope_id}",
            headers=admin,
            json={
                "expected_version": 1,
                "title": "Search",
                "summary": "Updated project summary",
                "parent_scope_id": parent.json()["scope_id"],
            },
        )
        assert rejected.status_code == 422, rejected.text
        edited = await client.put(
            f"/v1/scopes/{scope_id}",
            headers=admin,
            json={"expected_version": 1, "title": "Search", "summary": "Updated project summary"},
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["external_references"] == []

    def copy_target(name: str) -> Path:
        target = tmp_path / f"{name}.sqlite"
        with closing(sqlite3.connect(source_path)) as source, closing(sqlite3.connect(target)) as destination:
            source.backup(destination)
        return target

    matching = copy_target("matching")
    different_owner = copy_target("different-owner")
    with closing(sqlite3.connect(different_owner)) as target, target:
        new_id = uuid4().hex
        target.execute("UPDATE pc_projects SET project_id = ? WHERE scope_id = ?", (new_id, scope_id))
        target.execute("UPDATE pc_organization_scope_owners SET owner_id = ? WHERE scope_id = ?", (new_id, scope_id))
        assert not target.execute("PRAGMA foreign_key_check").fetchall()
    different_org = copy_target("different-org")
    with closing(sqlite3.connect(different_org)) as target, target:
        new_id = uuid4().hex
        target.execute("UPDATE pc_organizations SET org_id = ?", (new_id,))
        target.execute("UPDATE pc_projects SET org_id = ?", (new_id,))
        target.execute("UPDATE pc_organization_members SET org_id = ?", (new_id,))
        target.execute("UPDATE pc_organization_scope_owners SET org_id = ?", (new_id,))
        assert not target.execute("PRAGMA foreign_key_check").fetchall()

    async def authorize(scopes: tuple[str, ...]) -> None:
        assert scopes == (scope_id,)

    archive_path = tmp_path / "project.pcb"
    capture = CaptureSource(source_id="search-design", content="Search decisions.", metadata={})
    async with open_builtin_runtime(BuiltinConfig(database=config)) as source:
        await source.sources.for_scope(scope_id).capture(capture)
        expected = await source.records.for_scope(scope_id).get_source("content", capture.source_id)
        assert source.archive is not None
        await source.archive.export((scope_id,), archive_path, authorize=authorize)

    def runtime_config(path: Path) -> BuiltinConfig:
        return BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))

    async with open_builtin_runtime(runtime_config(matching), _archive_recovery=True) as target:
        assert target.archive is not None
        validation = await target.archive.validate(archive_path)
        assert validation.compatible and validation.records_by_type["scope_organization_owner"] == 1
        assert (await target.archive.restore(archive_path)).projections_ready
        assert (await target.archive.restore(archive_path)).inserted == 0
        assert await target.records.for_scope(scope_id).get_source("content", capture.source_id) == expected

    for rejected in (different_owner, different_org, tmp_path / "no-organization.sqlite"):
        async with open_builtin_runtime(runtime_config(rejected), _archive_recovery=True) as target:
            assert target.archive is not None
            for operation in (target.archive.validate, target.archive.restore):
                with pytest.raises(BundleCompatibilityError, match="organization ownership must match"):
                    await operation(archive_path)


@pytest.mark.anyio
@pytest.mark.parametrize("manager", ["owner", "admin"])
async def test_personal_service_grant_can_be_replaced_after_rotation(tmp_path, manager):
    setting = "POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID"
    async with running_server(tmp_path, extra_env={setting: "former"}) as client:
        admin, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        owner, _ = await _join_organization(client, admin)
        peer, _ = await _join_organization(client, admin, "peer@example.test")
        scope = (await client.get("/v1/my/org-session", headers=owner)).json()["personal_scope_id"]

    async with running_server(tmp_path, extra_env={setting: "current"}) as client:
        (old,) = (await _bindings(client, admin, scope)).json()["items"]
        assert old["subject"]["id"] == "former"
        actor = owner if manager == "owner" else admin
        path = "/v1/access/bindings/replace"
        current = {"type": "service", "id": "current"}
        request = {
            "binding_id": old["binding_id"],
            "expected_version": old["version"],
            "replacement": {"subject": current},
            "idempotency_key": "rotate-service",
        }
        assert (await client.post(path, headers=peer, json=request)).status_code == 403
        unrelated = {"subject": {"type": "service", "id": "unconfigured"}}
        denied = await client.post(
            path, headers=actor, json={**request, "replacement": unrelated, "idempotency_key": "wrong-service"}
        )
        assert denied.status_code == 403

        rotated = await client.post(path, headers=actor, json=request)
        assert rotated.status_code == 200, rotated.text
        assert rotated.json()["previous"]["state"] == "revoked"
        (active,) = (await _bindings(client, admin, scope)).json()["items"]
        assert active["binding_id"] == rotated.json()["current"]["binding_id"]
        assert active["subject"]["id"] == "current" and active["role"] == "scope.contributor"
        assert (await client.get(f"/v1/scopes/{scope}", headers=admin)).status_code == 403


@pytest.mark.anyio
async def test_personal_service_grants_can_be_retired_after_rotation(tmp_path):
    async with dream_server(tmp_path, worker="former", schedule=True) as (client, _):
        admin, own_scope = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        owner, _ = await _join_organization(client, admin)
        peer, peer_member = await _join_organization(client, admin, "peer@example.test")
        scope = (await client.get("/v1/my/org-session", headers=owner)).json()["personal_scope_id"]

    former = {"type": "service", "id": "former"}
    async with dream_server(tmp_path, worker="current", schedule=True) as (client, _):
        resource = {"type": "scope", "scope_id": scope}
        grant = {
            "resource": resource,
            "subject": {"type": "service", "id": "current"},
            "role": "scope.contributor",
            "idempotency_key": "grant-current",
        }
        created = await client.post("/v1/access/bindings/create", headers=owner, json=grant)
        assert created.status_code == 201, created.text
        # An admin sees their own membership grants but only service grants on another owner's Scope.
        own_items = (await _bindings(client, admin, own_scope)).json()["items"]
        assert {item["subject"]["type"] for item in own_items} == {"user", "service"}
        assert (await _bindings(client, peer, scope)).status_code == 403
        first = await _bindings(client, admin, scope, limit=1)
        assert first.status_code == 200, first.text
        (one,) = first.json()["items"]
        cursor = first.json()["next_cursor"]
        assert cursor
        changed = await _bindings(client, admin, scope, limit=1, cursor=cursor, subject=former)
        assert changed.status_code == 422, changed.text
        assert (await _bindings(client, owner, scope, limit=1, cursor=cursor)).status_code == 422
        second = await _bindings(client, admin, scope, limit=1, cursor=cursor)
        assert second.status_code == 200, second.text
        (two,) = second.json()["items"]
        assert second.json()["next_cursor"] is None
        assert {(item["subject"]["type"], item["subject"]["id"]) for item in (one, two)} == {
            ("service", "former"),
            ("service", "current"),
        }

        items = (await _bindings(client, owner, scope)).json()["items"]
        old = next(item for item in items if item["subject"]["id"] == "former")

        # A cursor issued during a temporary promotion cannot outlive the admin role.
        edit = f"/v1/orgs/example/members/{peer_member['id']}/edit"
        assert (await client.post(edit, headers=admin, json={"member_kind": "admin"})).status_code == 204
        page = await _bindings(client, peer, scope, limit=1)
        peer_cursor = page.json()["next_cursor"]
        assert peer_cursor
        assert (await client.post(edit, headers=admin, json={"member_kind": "collaborator"})).status_code == 204
        assert (await _bindings(client, peer, scope, limit=1, cursor=peer_cursor)).status_code == 403
        assert (await _revoke(client, peer, old)).status_code == 403

        stale = await _revoke(client, owner, {**old, "version": old["version"] + 1})
        assert stale.status_code == 409, stale.text
        revoked = await _revoke(client, owner, old)
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["state"] == "revoked"
        replay = await _revoke(client, owner, old)
        assert replay.status_code == 200 and replay.json() == revoked.json(), replay.text
        denied = await client.post(
            "/v1/access/bindings/create",
            headers=owner,
            json={**grant, "subject": former, "idempotency_key": "restore-former"},
        )
        assert denied.status_code == 403, denied.text
        denied = await client.post(
            "/v1/access/bindings/replace",
            headers=owner,
            json={
                "binding_id": created.json()["binding_id"],
                "expected_version": created.json()["version"],
                "replacement": {"subject": former},
                "idempotency_key": "replace-with-former",
            },
        )
        assert denied.status_code == 403, denied.text
        active = await _bindings(client, admin, scope)
        assert [item["binding_id"] for item in active.json()["items"]] == [created.json()["binding_id"]]
        retired = await _bindings(client, admin, scope, state="revoked")
        assert retired.json()["items"] == [revoked.json()]

        roster = await client.get("/v1/orgs/example/members", headers=admin)
        assert roster.status_code == 200, roster.text
        (target,) = [row for row in roster.json() if row["id"] == peer_member["id"]]
        peer_scope = target["personal_scope_id"]
        assert (await client.get(f"/v1/scopes/{peer_scope}", headers=admin)).status_code == 403
        listed = await _bindings(client, admin, peer_scope)
        assert listed.status_code == 200, listed.text
        (old_peer,) = listed.json()["items"]
        assert (old_peer["subject"]["type"], old_peer["subject"]["id"]) == ("service", "former")
        assert (await _revoke(client, admin, old_peer)).status_code == 200
        assert (await _bindings(client, admin, peer_scope)).json()["items"] == []

    async with dream_server(tmp_path, worker="former", schedule=True) as (client, _):
        items = (await _bindings(client, owner, scope)).json()["items"]
        assert [item["subject"]["id"] for item in items if item["subject"]["type"] == "service"] == ["current"]
        source = {"scope_id": scope, "source_id": "after-rotation", "content": "Remember a new preference."}
        assert (
            await client.post("/v1/sources/content", headers=await _personal_token(client, owner), json=source)
        ).status_code == 202
        await _assert_automatic_memory_denied(client, owner, scope)


@pytest.mark.anyio
async def test_read_token_follows_observer_grant_for_capabilities(tmp_path: Path):
    async with running_server(tmp_path, public_cli=True) as client:
        operator = _headers(ADMIN_AUTHORIZATION_VALUE)
        admin, _ = await _bootstrap_admin(client, operator)
        reader = await _personal_token(client, admin, "read")
        extended = "/v1/capabilities?include_vector_backfill=true"
        assert (await client.get(extended, headers=reader)).status_code == 403

        await _grant_server_role(client, operator, admin, "server.observer", "powercontext")
        default = await client.get("/v1/capabilities", headers=reader)
        assert default.status_code == 200 and "vector_backfill" not in default.json()
        details = await client.get(extended, headers=reader)
        assert details.status_code == 200 and "vector_backfill" in details.json()


@pytest.mark.anyio
async def test_selected_project_token_constrains_an_admin_with_both_project_grants(tmp_path: Path):
    async with running_server(tmp_path, public_cli=True) as client:
        operator = _headers(ADMIN_AUTHORIZATION_VALUE)
        admin, _ = await _bootstrap_admin(client, operator)
        await _grant_server_role(client, operator, admin, "server.observer", "powercontext")
        a = (await _create_entity(client, admin, name="Alpha"))["scope_id"]
        b = (await _create_entity(client, admin, name="Beta"))["scope_id"]
        selected = await _personal_token(client, admin, scopes=(a,))
        both = await _personal_token(client, admin)
        for scope in (a, b):
            saved = await client.post(
                "/v1/memory/remember",
                headers=both,
                json={"scope_id": scope, "kind": "preference", "text": "Use SQL."},
            )
            assert saved.status_code == 200, saved.text
        assert (await client.get(f"/v1/scopes/{b}", headers=both)).status_code == 200
        assert (await client.get(f"/v1/scopes/{b}", headers=selected)).status_code == 403
        for route, payload in (
            ("memory/remember", {"scope_id": b, "kind": "fact", "text": "Use Python."}),
            ("memory/search", {"scope_id": b, "query": "SQL"}),
            ("stats", {"selection": {"mode": "exact", "scope_ids": [a, b]}}),
            ("access/bindings/list", {"management_resource": {"type": "scope", "scope_id": a}}),
            ("orgs/example/projects", {"name": "Hidden"}),
        ):
            denied = await client.post("/v1/" + route, headers=selected, json=payload)
            assert denied.status_code == 403, denied.text
        search = await client.post("/v1/memory/search", headers=selected, json={"scope_id": a, "query": "SQL"})
        assert search.status_code == 200 and "Use SQL." in search.text, search.text
        peer = await _personal_token(client, admin, scopes=(b,))
        pages = await asyncio.gather(
            *(client.get("/v1/scopes", params={"limit": 1}, headers=t) for t in (selected, peer))
        )
        for visible, expected in zip(pages, (a, b), strict=True):
            assert visible.status_code == 200, visible.text
            assert [item["scope_id"] for item in visible.json()["items"]] == [expected]
            assert visible.json()["next_cursor"] is None
        discovery = await client.post(
            "/v1/access/resources/list",
            headers=selected,
            json={"action": "artifact.read", "resource_type": "artifact", "family": "atomic-memory", "limit": 1},
        )
        assert discovery.status_code == 200, discovery.text
        assert discovery.json()["total"] == 1 and discovery.json()["items"][0]["scope_id"] == a


@pytest.mark.anyio
async def test_personal_token_filters_scope_references_before_handoff_report_digest(tmp_path):
    import rfc8785

    async with running_server(tmp_path, public_cli=True) as client:
        operator = _headers(ADMIN_AUTHORIZATION_VALUE)
        admin, _ = await _bootstrap_admin(client, operator)
        account = (await client.get("/v1/access/me", headers=admin)).json()["principal"]["id"]
        parent = await create_scope(client, "parent")
        created = await client.post(
            "/v1/scopes",
            json={
                "title": "Child",
                "summary": "Project details",
                "parent_scope_id": parent,
                "context_references": [parent],
                "idempotency_key": "child",
            },
        )
        assert created.status_code == 201, created.text
        child = created.json()["scope_id"]
        assert (await _grant(client, operator, child, account)).status_code == 201
        grant = await _grant(client, operator, parent, account)
        assert grant.status_code == 201
        selected = await _personal_token(client, admin, "read", scopes=(child,))
        both = await _personal_token(client, admin, "read")

        async def check(actor, expected_parent):
            detail = await client.get(f"/v1/scopes/{child}", headers=actor)
            assert detail.status_code == 200, detail.text
            result = await client.post(
                "/v1/handoff-reports/get",
                headers=actor,
                json={"selection": {"mode": "exact", "scope_ids": [child]}},
            )
            assert result.status_code == 200, result.text
            report = result.json()["report"]
            assert report["scope_ids"] == [child]
            assert report["scopes"][0]["scope"] == detail.json()
            assert detail.json()["parent_scope_id"] == expected_parent
            assert detail.json()["context_references"] == ([parent] if expected_parent else [])
            digest = report.pop("report_digest")
            assert digest == result.headers["X-PowerContext-Report-Digest"]
            generated = datetime.fromisoformat(report["generated_at"])
            report["generated_at"] = generated.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
            assert digest == "sha256:" + sha256(rfc8785.dumps(report)).hexdigest()

        await check(both, parent)
        assert (await client.get(f"/v1/scopes/{parent}", headers=selected)).status_code == 403
        await check(selected, None)
        assert (await _revoke(client, operator, grant.json())).status_code == 200
        await check(both, None)


@pytest.mark.anyio
async def test_scoped_resource_pages_recheck_grants_and_bind_cursors_to_one_token(tmp_path):
    async with running_server(tmp_path, public_cli=True) as client:
        operator = _headers(ADMIN_AUTHORIZATION_VALUE)
        admin, _ = await _bootstrap_admin(client, operator)
        account = (await client.get("/v1/access/me", headers=admin)).json()["principal"]["id"]
        grants = {}
        for key in ("alpha", "beta", "gamma"):
            scope = await create_scope(client, key)
            grant = await _grant(client, operator, scope, account)
            assert grant.status_code == 201
            grants[scope] = grant.json()
        selected = tuple(grants)[::2]
        token = await _personal_token(client, admin, "read", scopes=selected)
        peer = await _personal_token(client, admin, "read", scopes=selected)
        path = "/v1/access/resources/list"
        query = {"action": "scope.read", "resource_type": "scope", "limit": 1}
        first = await client.post(path, headers=token, json=query)
        assert first.status_code == 200, first.text
        assert first.json()["total"] == 2 and first.json()["next_cursor"]
        more = {**query, "cursor": first.json()["next_cursor"]}
        assert (await client.post(path, headers=peer, json=more)).status_code == 422
        second = await client.post(path, headers=token, json=more)
        assert second.status_code == 200, second.text
        assert second.json()["total"] == 2 and second.json()["next_cursor"] is None
        (a,) = first.json()["items"]
        (b,) = second.json()["items"]
        assert {a["scope_id"], b["scope_id"]} == set(selected)
        assert (await _revoke(client, operator, grants[b["scope_id"]])).status_code == 200
        stale = await client.post(path, headers=token, json=more)
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "access_cursor_stale", stale.text
        fresh = await client.post(path, headers=token, json=query)
        assert fresh.json() == {"items": [a], "total": 1, "next_cursor": None}


@asynccontextmanager
async def _experience_server(tmp_path, *, reviewer=None, scope=None):
    from fastapi import FastAPI

    from tests.e2e.dream_server import structured_response
    from tests.e2e.zcode_acceptance.runner import serve

    app = FastAPI()

    @app.post("/v1/responses")
    def respond(body: dict[str, Any]):
        return structured_response(
            body["model"],
            {
                "proposal": {
                    "situation": "A client contract changed.",
                    "action": "Regenerate the client.",
                    "outcome": "The contract tests passed.",
                    "lesson": "Regenerate clients before validating contracts.",
                }
            },
        )

    runtime: dict[str, Any] = {"artifact_processing_families": []}
    env = {}
    if reviewer is not None:
        env["POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID"] = reviewer
        runtime["experience_auto_approve_scopes"] = [scope]
    with serve(app) as endpoint:
        env.update({
            "POWERCONTEXT_SERVER_RUNTIME": json.dumps(runtime),
            "POWERCONTEXT_SERVER_INFERENCE": json.dumps({
                "generation_model": "openai:gpt-4o-mini",
                "generation_base_url": f"{endpoint}/v1",
                "generation_api_key": "test-key",
            }),
        })
        async with running_server(tmp_path, extra_env=env, public_cli=True) as client:
            yield client


@pytest.mark.anyio
async def test_personal_token_generation_uses_independent_service_review_authority(tmp_path):
    service = "automatic-reviewer"
    env = {"POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID": service}
    async with running_server(tmp_path, extra_env=env, public_cli=True) as client:
        admin, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        scope = (await _create_entity(client, admin))["scope_id"]
        token = await _personal_token(client, admin, "contribute", scopes=(scope,))

    async with _experience_server(tmp_path, reviewer=service, scope=scope) as client:

        async def generate(phase):
            created = await client.post(
                "/v1/sources/content",
                headers=token,
                json={"scope_id": scope, "source_id": phase, "content": "Client regeneration passed."},
            )
            assert created.status_code == 202, created.text
            result = await client.post(
                "/v1/experience/generate",
                headers=token,
                json={"scope_id": scope, "source_refs": [created.json()["source"]], "artifact_refs": []},
            )
            assert result.status_code == 200, result.text
            return result.json()["candidate"]

        binding = await client.post(
            "/v1/access/bindings/create",
            headers=admin,
            json={
                "subject": {"type": "service", "id": service},
                "resource": {"type": "scope", "scope_id": scope},
                "role": "scope.reviewer",
                "idempotency_key": "review-automation",
            },
        )
        assert binding.status_code == 201, binding.text
        published = await generate("with-review-authority")
        assert published["status"] == "approved", published
        assert published["auto_approved_by"] == f"service:{service}"
        assert published["result_artifact"]["revision"] == 1
        assert (await _revoke(client, admin, binding.json())).status_code == 200
        pending = await generate("after-review-revocation")
        assert pending["status"] == "pending"
        assert not pending.get("auto_approved_by")
        manual = await client.post(
            "/v1/candidates/approve",
            headers=token,
            json={
                "scope_id": scope,
                "candidate_id": pending["candidate_id"],
                "expected_version": pending["version"],
            },
        )
        assert manual.status_code == 403, manual.text


@pytest.mark.anyio
async def test_prepared_context_is_bound_to_one_personal_token_even_for_the_same_member(tmp_path: Path):
    from tests.e2e.test_context_check_authorization import _prepare, _send

    protection = {
        "mode": "enforcing",
        "forbidden_values": ["synthetic-forbidden-value"],
        "targets": {
            "model": {
                "endpoint": "https://model.example/v1/chat/completions",
                "model": "test",
                "protocol": "openai-chat",
                "context_window_tokens": 65536,
                "max_output_tokens": 64,
                "validated_utf8_token_bound": True,
            }
        },
    }
    env = {"POWERCONTEXT_SERVER_INFERENCE": json.dumps({"protection": protection})}
    async with running_server(tmp_path, extra_env=env, public_cli=True) as client:
        admin, scope = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        first, second = await _personal_token(client, admin), await _personal_token(client, admin)
        saved = await client.post(
            "/v1/memory/remember",
            headers=first,
            json={"scope_id": scope, "kind": "preference", "text": "Alpha uses isolated deployment."},
        )
        assert saved.status_code == 200, saved.text
        prepared = await _prepare(client, scope, headers=first)
        assert prepared.status_code == 200, prepared.text
        envelope = prepared.json()
        payload = _send(scope, envelope["context"]["content"], envelope["reuse"]["binding"])
        for token, expected in ((second, "withhold"), (first, "allow")):
            checked = await client.post("/v1/context/check", headers=token, json=payload)
            assert checked.status_code == 200, checked.text
            assert checked.json()["decision"] == expected


@pytest.mark.anyio
async def test_candidate_review_requires_both_token_profile_and_current_scope_grant(tmp_path: Path):
    async with _experience_server(tmp_path) as client:
        admin, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        account, member = await _join_organization(client, admin)
        scope = (await _create_entity(client, admin))["scope_id"]
        grant = await _grant(client, admin, scope, member["account_id"], "scope.contributor")
        assert grant.status_code == 201, grant.text

        writer = await _personal_token(client, account, "contribute", scopes=(scope,))
        reviewer = await _personal_token(client, account, "review", scopes=(scope,))
        source = {"scope_id": scope, "source_id": "proof", "content": "A reviewable change."}
        assert (await client.post("/v1/sources/content", headers=reviewer, json=source)).status_code == 403
        capture = await client.post("/v1/sources/content", headers=writer, json=source)
        assert capture.status_code == 202, capture.text
        generated = await client.post(
            "/v1/experience/generate",
            headers=writer,
            json={"scope_id": scope, "source_refs": [capture.json()["source"]], "artifact_refs": []},
        )
        assert generated.status_code == 200, generated.text
        candidate = generated.json()["candidate"]
        decision = {
            "scope_id": scope,
            "candidate_id": candidate["candidate_id"],
            "expected_version": candidate["version"],
        }
        approve = "/v1/candidates/approve"
        assert (await client.post(approve, headers=reviewer, json=decision)).status_code == 403
        grant = await _grant(client, admin, scope, member["account_id"], "scope.reviewer")
        assert grant.status_code == 201, grant.text
        assert (await client.post(approve, headers=writer, json=decision)).status_code == 403
        approved = await client.post(approve, headers=reviewer, json=decision)
        assert approved.status_code == 200, approved.text
        assert approved.json()["result_artifact"]


@pytest.mark.anyio
async def test_personal_scope_review_and_background_service_governance(tmp_path: Path):
    from tests.e2e.test_reviewed_generation import _ExperienceGenerator

    worker_id = "worker"
    accounts = Accounts()
    accounts.services.update({worker_id, "other-worker"})
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'personal-governance.sqlite'}")
    settings = ServerSettings(
        database=config,
        access=AccessControlConfig(mode="enforced", background_principal_id=worker_id),
        runtime=RuntimeConfig(artifact_processing_families=()),
    )
    await _seed_organization_admin(settings)
    operator, mei = _headers("admin"), _headers("mei")
    async with _replica(settings, accounts, experience_generator=_ExperienceGenerator()) as client:
        admin, _ = await _bootstrap_admin(client, operator)
        assert (
            await client.post(
                "/v1/orgs/example/members/invite",
                headers=admin,
                json={"email": "mei@example.test", "org_member_kind": "collaborator"},
            )
        ).status_code == 200
        assert (await client.post("/v1/my/org-membership-requests/example/accept", headers=mei)).status_code == 204
        personal_scope = (await client.get("/v1/my/org-session", headers=mei)).json()["personal_scope_id"]

        # Personal Scope owner gets both scope.contributor and scope.reviewer and can approve own candidates.
        capture = await client.post(
            "/v1/sources/content",
            headers=mei,
            json={"scope_id": personal_scope, "source_id": "personal-note", "content": "Personal insight."},
        )
        assert capture.status_code == 202, capture.text
        generated = await client.post(
            "/v1/experience/generate",
            headers=mei,
            json={"scope_id": personal_scope, "source_refs": [capture.json()["source"]], "artifact_refs": []},
        )
        assert generated.status_code == 200, generated.text
        candidate = generated.json()["candidate"]
        approved = await client.post(
            "/v1/candidates/approve",
            headers=mei,
            json={
                "scope_id": personal_scope,
                "candidate_id": candidate["candidate_id"],
                "expected_version": candidate["version"],
            },
        )
        assert approved.status_code == 200, approved.text

        # The owner's contributor grant shares the service's role but stays private.
        assert (await client.get(f"/v1/scopes/{personal_scope}", headers=admin)).status_code == 403
        services = await _bindings(client, admin, personal_scope, role="scope.contributor")
        assert services.status_code == 200, services.text
        (service,) = services.json()["items"]
        assert (service["subject"]["type"], service["subject"]["id"]) == ("service", worker_id)
        assert (
            await client.post(
                "/v1/access/bindings/list",
                headers=admin,
                json={
                    "management_resource": {"type": "scope", "scope_id": personal_scope},
                    "subject": {"type": "user", "id": "mei"},
                },
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/access/bindings/create",
                headers=admin,
                json={
                    "subject": {"type": "user", "id": "outsider"},
                    "resource": {"type": "scope", "scope_id": personal_scope},
                    "role": "scope.viewer",
                    "idempotency_key": "personal-human-deny",
                },
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/access/bindings/create",
                headers=admin,
                json={
                    "subject": {"type": "service", "id": "other-worker"},
                    "resource": {"type": "scope", "scope_id": personal_scope},
                    "role": "scope.contributor",
                    "idempotency_key": "personal-other-service-deny",
                },
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/access/bindings/create",
                headers=admin,
                json={
                    "subject": {"type": "service", "id": worker_id},
                    "resource": {"type": "scope", "scope_id": personal_scope},
                    "role": "scope.reviewer",
                    "idempotency_key": "personal-bg-wrong-role-deny",
                },
            )
        ).status_code == 403

        # Both actors can manage the currently configured background service.
        for actor, prefix in ((admin, "admin"), (mei, "owner")):
            listed = await client.post(
                "/v1/access/bindings/list",
                headers=actor,
                json={
                    "management_resource": {"type": "scope", "scope_id": personal_scope},
                    "subject": {"type": "service", "id": worker_id},
                },
            )
            assert listed.status_code == 200, listed.text
            active = [item for item in listed.json()["items"] if item["state"] == "active"]
            assert len(active) == 1
            bg_binding = active[0]
            assert bg_binding["role"] == "scope.contributor"

            replaced = await client.post(
                "/v1/access/bindings/replace",
                headers=actor,
                json={
                    "binding_id": bg_binding["binding_id"],
                    "expected_version": bg_binding["version"],
                    "replacement": {
                        "subject": {"type": "service", "id": worker_id},
                        "reason": f"{prefix} rotate background grant",
                    },
                    "idempotency_key": f"{prefix}-bg-replace",
                },
            )
            assert replaced.status_code == 200, replaced.text
            current = replaced.json()["current"]

            revoked = await client.post(
                "/v1/access/bindings/revoke",
                headers=actor,
                json={
                    "binding_id": current["binding_id"],
                    "expected_version": current["version"],
                    "idempotency_key": f"{prefix}-bg-revoke",
                },
            )
            assert revoked.status_code == 200, revoked.text

            regranted = await client.post(
                "/v1/access/bindings/create",
                headers=actor,
                json={
                    "subject": {"type": "service", "id": worker_id},
                    "resource": {"type": "scope", "scope_id": personal_scope},
                    "role": "scope.contributor",
                    "idempotency_key": f"{prefix}-bg-regrant",
                },
            )
            assert regranted.status_code == 201, regranted.text

        # An owner can see the membership grant, but an admin cannot transfer it to the service.
        items = (await _bindings(client, mei, personal_scope)).json()["items"]
        member_binding = next(
            item for item in items if item["subject"]["id"] == "mei" and item["role"] == "scope.contributor"
        )
        assert (await _revoke(client, admin, member_binding)).status_code == 403
        assert (
            await client.post(
                "/v1/access/bindings/replace",
                headers=admin,
                json={
                    "binding_id": member_binding["binding_id"],
                    "expected_version": member_binding["version"],
                    "replacement": {"subject": {"type": "service", "id": worker_id}},
                    "idempotency_key": "admin-hijack-member-personal",
                },
            )
        ).status_code == 403


@pytest.mark.anyio
async def test_demoted_creator_keeps_explicit_project_access_and_handoff_delegation_stays_scoped(tmp_path: Path):
    async with running_server(tmp_path) as client:
        admin, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        base = "/v1/orgs/example"
        mei, _ = await _join_organization(client, admin, "mei@example.test", kind="admin")
        lin, sender = await _join_organization(client, admin, "lin@example.test")
        (admin_member,) = (await client.get("/v1/my/orgs", headers=admin)).json()
        admin_member_id = admin_member["id"]

        project_scope = (await _create_entity(client, admin))["scope_id"]

        demotion = await client.post(
            f"{base}/members/{admin_member_id}/edit",
            headers=mei,
            json={"member_kind": "collaborator"},
        )
        assert demotion.status_code == 204, demotion.text
        assert (await client.get(f"{base}/members", headers=admin)).status_code == 403
        assert (await _bindings(client, admin, project_scope)).status_code == 200

        owner_id = admin_member["account_id"]
        for role in ("scope.contributor", "scope.delegator"):
            grant = await _grant(client, mei, project_scope, sender["account_id"], role)
            assert grant.status_code == 201, grant.text
        sender_pat = await _personal_token(client, lin)
        handoff_src = await client.post(
            "/v1/sources/content",
            headers=sender_pat,
            json={"scope_id": project_scope, "source_id": "handoff-src", "content": "Verified milestone evidence."},
        )
        assert handoff_src.status_code == 202, handoff_src.text
        citation = {"kind": "source", "source_ref": {"name": "content", "source_id": "handoff-src"}}
        committed_handoff = await client.post(
            "/v1/handoff/commit",
            headers=sender_pat,
            json={
                "scope_id": project_scope,
                "handoff": {
                    "schema": "powercontext.prepared-handoff.v1",
                    "scope_id": project_scope,
                    "base": None,
                    "content": {
                        "schema": "powercontext.handoff.v1",
                        "objective": "Share verified milestone.",
                        "state": [{"text": "Milestone prepared.", "citations": [citation]}],
                        "disposition": "continuable",
                        "next_action": {"text": "Continue from milestone.", "citations": [citation]},
                        "omissions": [],
                    },
                },
            },
        )
        assert committed_handoff.status_code == 200, committed_handoff.text
        handoff_id = committed_handoff.json()["reference"]["artifact_id"]
        handoff_resource = {
            "type": "artifact",
            "scope_id": project_scope,
            "identity": {"family": "handoff", "artifact_id": handoff_id},
        }
        check = await client.post(
            "/v1/access/check",
            headers=lin,
            json={
                "match": "all",
                "requirements": [
                    {"action": "scope.delegate", "resource": {"type": "scope", "scope_id": project_scope}},
                    {"action": "artifact.share", "resource": handoff_resource},
                ],
            },
        )
        assert check.status_code == 200 and check.json()["allowed"] is True, check.text

        shared = await client.post(
            "/v1/access/bindings/create",
            headers=lin,
            json={
                "subject": {"type": "user", "id": owner_id},
                "resource": handoff_resource,
                "role": "handoff.receiver",
                "idempotency_key": "lin-share-handoff",
            },
        )
        assert shared.status_code == 201, shared.text
        # Organization-only authority does not cover Artifact bindings.
        listed = await _bindings(client, mei, project_scope)
        assert listed.status_code == 200, listed.text
        assert shared.json()["binding_id"] not in {item["binding_id"] for item in listed.json()["items"]}
        assert (await _revoke(client, mei, shared.json())).status_code == 403
        assert (await _revoke(client, lin, shared.json())).status_code == 200

        # Non-participant outsider and Scope-level grants remain denied for collaborator Lin.
        assert (
            await client.post(
                "/v1/access/bindings/create",
                headers=lin,
                json={
                    "subject": {"type": "user", "id": "outsider"},
                    "resource": handoff_resource,
                    "role": "handoff.receiver",
                    "idempotency_key": "lin-share-outsider",
                },
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/access/bindings/create",
                headers=lin,
                json={
                    "subject": {"type": "user", "id": owner_id},
                    "resource": {"type": "scope", "scope_id": project_scope},
                    "role": "scope.contributor",
                    "idempotency_key": "lin-scope-grant-deny",
                },
            )
        ).status_code == 403


@pytest.mark.anyio
async def test_membership_changes_require_the_exact_member_id(migration_backend):
    settings = ServerSettings(database=migration_backend.config, access=AccessControlConfig(mode="enforced"))
    await asyncio.to_thread(
        prepare_server_database, settings, evidence_dir=migration_backend.directory / "migration-evidence"
    )
    await _seed_organization_admin(settings)
    async with _replica(settings, Accounts()) as client:
        admin, _ = await _bootstrap_admin(client, _headers("admin"))
        peer, member = await _join_organization(client, admin, kind="admin")
        target = f"/v1/orgs/example/members/{member['id']}"
        change = {"member_kind": "collaborator"}

        # PAD SPACE collations can match a different identifier with trailing spaces.
        assert (await client.post(f"{target}%20/edit", headers=admin, json=change)).status_code == 404
        assert (await client.delete(f"{target}%20", headers=admin)).status_code == 404
        assert (await client.get("/v1/orgs/example/members", headers=peer)).status_code == 200
        assert (await client.post(f"{target}/edit", headers=admin, json=change)).status_code == 204
        assert (await client.delete(target, headers=admin)).status_code == 204


@pytest.mark.anyio
async def test_personal_dream_uses_owner_without_a_configured_service(tmp_path):
    async with dream_server(tmp_path) as (client, _):
        admin, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        owner, _ = await _join_organization(client, admin)
        scope = (await client.get("/v1/my/org-session", headers=owner)).json()["personal_scope_id"]
        run_id, payload = await submit_revision(client, scope, await _personal_token(client, owner))
        result = await dream_result(client, scope, owner, run_id)
        assert result["status"] == "succeeded", result
        assert (await client.post(f"/v1/scopes/{scope}/dream", headers=admin, json=payload)).status_code == 403


@pytest.mark.anyio
async def test_team_dream_and_automatic_memory_processing_use_distinct_permissions(tmp_path):
    async with dream_server(tmp_path, worker="processor", schedule=True) as (client, model):
        admin, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        author, member = await _join_organization(client, admin)
        team = await _create_entity(client, admin, "teams", "Team")
        scope = team["scope_id"]
        path = f"/v1/orgs/example/members/{member['id']}/team"
        assert (await client.put(path, headers=admin, json={"team_id": team["team_id"]})).status_code == 204
        assert (await _grant(client, admin, scope, member["account_id"], "scope.contributor")).status_code == 201
        grants = (await _bindings(client, admin, scope)).json()["items"]
        worker = next(item for item in grants if item["subject"]["id"] == "processor")
        assert (await _revoke(client, admin, worker)).status_code == 200
        # Queue five requests so the fourth attempt triggers fairness with a blocked Source.
        model.resume.clear()
        first, payload = await submit_revision(client, scope, await _personal_token(client, author))
        assert await asyncio.to_thread(model.started.wait, 60)
        runs = [first]
        for index in range(4):
            request = {**payload, "idempotency_key": f"followup-{index}"}
            response = await client.post(f"/v1/scopes/{scope}/dream", headers=author, json=request)
            assert response.status_code == 202, response.text
            runs.append(response.json()["run_id"])
        assert len(set(runs)) == 5
        source = {"scope_id": scope, "source_id": "automatic", "content": "Remember a new preference."}
        assert (
            await client.post("/v1/sources/content", headers=await _personal_token(client, author), json=source)
        ).status_code == 202
        model.resume.set()
        for run_id in runs:
            result = await dream_result(client, scope, author, run_id)
            assert result["status"] == "succeeded", result

        await _assert_automatic_memory_denied(client, author, scope)


async def _assert_automatic_memory_denied(client, actor, scope):
    async def status():
        response = await client.get(
            f"/v1/scopes/{scope}/processing-status", params={"family": "atomic-memory"}, headers=actor
        )
        assert response.status_code == 200, response.text
        return response.json()

    failed = await wait_for(status, lambda state: bool((state.get("executor") or {}).get("last_error_code")))
    assert failed["executor"]["last_error_code"] == "access_denied", failed


@pytest.mark.anyio
@pytest.mark.parametrize("revoked", ["token", "grant"])
async def test_queued_dream_checks_each_requester_before_generation(tmp_path, revoked):
    async with dream_server(tmp_path, worker="processor", public_cli=True) as (client, provider):
        admin, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        author, member = await _join_organization(client, admin)
        scope = (await _create_entity(client, admin))["scope_id"]
        grant = await _grant(client, admin, scope, member["account_id"], "scope.contributor")
        assert grant.status_code == 201
        token = await _personal_token(client, author, "contribute", scopes=(scope,))
        path = f"/v1/scopes/{scope}/dream"
        # Delay the external Responses endpoint until another request is visibly queued.
        provider.resume.clear()
        first, payload = await submit_revision(client, scope, await _personal_token(client, admin))

        async def read_first():
            response = await client.get(f"{path}/{first}", headers=admin)
            assert response.status_code == 200, response.text
            return response.json()

        await wait_for(read_first, lambda run: run["status"] == "running")
        queued, original = await submit_revision(client, scope, token, key="author")
        followup = await client.post(path, headers=admin, json={**payload, "idempotency_key": "followup"})
        assert followup.status_code == 202, followup.text
        waiting = await client.get(f"{path}/{queued}", headers=admin)
        assert waiting.status_code == 200 and waiting.json()["status"] == "queued", waiting.text
        if revoked == "grant":
            assert (await _revoke(client, admin, grant.json())).status_code == 200
        else:
            (issued,) = (await client.get("/v1/my/tokens", headers=author)).json()
            assert (await client.delete("/v1/my/tokens/" + issued["token_id"], headers=author)).status_code == 204
            rejected = await client.post(path, headers=token, json={**original, "idempotency_key": "after-revocation"})
            assert rejected.status_code == 401
        provider.resume.set()

        assert (await dream_result(client, scope, admin, first))["status"] == "succeeded"
        result = await dream_result(client, scope, admin, queued)
        if revoked == "grant":
            assert result["status"] == "failed" and result["error"] == "access_revoked", result
            assert result["usage"]["model_calls"] == 0 and result["candidate"] is None
        else:
            assert result["status"] == "succeeded", result
            assert result["scope_id"] == scope and result["target"] == original["target"]
        result = await dream_result(client, scope, admin, followup.json()["run_id"])
        assert result["status"] == "succeeded", result


@pytest.mark.anyio
@pytest.mark.parametrize("revoked", ["service", "author", "membership"])
async def test_project_dream_rechecks_original_requester_before_commit(tmp_path, revoked):
    async with dream_server(tmp_path, worker="processor") as (client, model):
        admin, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        author, member = await _join_organization(client, admin)
        scope = (await _create_entity(client, admin))["scope_id"]
        grant = await _grant(client, admin, scope, member["account_id"], "scope.contributor")
        assert grant.status_code == 201
        model.resume.clear()
        run_id, _ = await submit_revision(client, scope, await _personal_token(client, author), correction=True)
        assert await asyncio.to_thread(model.started.wait, 60)
        if revoked == "membership":
            assert (await client.delete(f"/v1/orgs/example/members/{member['id']}", headers=admin)).status_code == 204
        else:
            binding = grant.json()
            if revoked == "service":
                grants = (await _bindings(client, admin, scope)).json()["items"]
                binding = next(item for item in grants if item["subject"]["id"] == "processor")
            assert (await _revoke(client, admin, binding)).status_code == 200
        model.resume.set()
        result = await dream_result(client, scope, admin, run_id)
        if revoked == "service":
            assert result["status"] == "succeeded" and result["candidate"], result
        else:
            assert (result["status"], result["error"], result["candidate"]) == ("failed", "access_revoked", None), (
                result
            )
            assert (await client.get(f"/v1/scopes/{scope}/dream/{run_id}", headers=author)).status_code == 403


@pytest.mark.anyio
async def test_ownership_plan_checks_restricted_projects_at_the_end_of_large_requests(tmp_path, monkeypatch):
    connect = sqlite3.connect

    def limited_connection(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        return connection

    monkeypatch.setattr(sqlite3, "connect", limited_connection)
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'many-scopes.sqlite'}"),
        access=AccessControlConfig(mode="enforced"),
    )
    await _seed_organization_admin(settings)
    operator = _headers("admin")
    async with _replica(settings, Accounts()) as client:
        admin, _ = await _bootstrap_admin(client, operator)
        project = await _create_entity(client, admin)
        default = (await client.get("/v1/scopes/default", headers=operator)).json()["scope_id"]
        plan = "/v1/access/ownership/plan"
        allowed = await client.post(plan, headers=operator, json={"scope_ids": [default]})
        assert allowed.status_code == 200, allowed.text

        scope_ids = [default, *(f"legacy-{index}" for index in range(1000)), project["scope_id"]]
        denied = await client.post(plan, headers=operator, json={"scope_ids": scope_ids})
        assert denied.status_code == 403, denied.text


_BINDING_URL = "/v1/scope-bindings"
_WORKSPACE = {"integration": "shared", "kind": "workspace", "external_id": "checkout"}
_SESSION = {"integration": "codex", "kind": "session", "external_id": "conversation"}


async def _resolve_host_scope(client, actor, *keys, explicit=None):
    return await client.post(
        f"{_BINDING_URL}/resolve",
        headers=actor,
        json={"explicit_scope_id": explicit, "binding_keys": list(keys), "allow_default": False},
    )


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["personal", "static", "deployment-admin"])
async def test_host_bindings_preserve_legacy_admin_workflow_before_and_after_signup(tmp_path, mode):
    operator = _headers(ADMIN_AUTHORIZATION_VALUE)
    env = {}
    if mode == "personal":
        env = {
            "POWERCONTEXT_SERVER_AUTH_ENABLED": "false",
            "POWERCONTEXT_SERVER_AUTH_TOKEN": None,
            "POWERCONTEXT_SERVER_ACCESS_MODE": "disabled",
        }
    identities = {} if mode == "deployment-admin" else None
    async with running_server(tmp_path, identities=identities, extra_env=env) as client:
        if mode == "personal":
            client.headers.pop("Authorization")
            operator = {}
        default = (await client.get("/v1/scopes/default")).json()["scope_id"]
        other = await create_scope(client, "Existing")
        workspace = {"key": _WORKSPACE, "scope_id": other}
        session = {"key": _SESSION, "scope_id": default}
        for binding in (workspace, session):
            assert (await client.put(_BINDING_URL, json=binding)).status_code == 200

        async def verify_legacy():
            for keys, target in [([_WORKSPACE], other), ([_SESSION, _WORKSPACE], default)]:
                resolved = await _resolve_host_scope(client, operator, *keys)
                assert resolved.status_code == 200, resolved.text
                assert resolved.json()["scope_id"] == target
            assert (await client.post(f"{_BINDING_URL}/resolve", json={})).json()["scope_id"] == default

        await verify_legacy()
        if mode == "static":
            admin, personal = await _bootstrap_admin(client, operator)
            assert personal != default
            await verify_legacy()
            assert (await _resolve_host_scope(client, operator, explicit=personal)).status_code == 403
            assert (await _resolve_host_scope(client, admin, _WORKSPACE)).status_code == 403
            account = (await client.get("/v1/access/me", headers=admin)).json()["principal"]["id"]
            assert (await _grant(client, operator, other, account)).status_code == 201
            assert (await _resolve_host_scope(client, admin, _WORKSPACE)).status_code == 200
            assert (await _resolve_host_scope(client, admin, _SESSION, _WORKSPACE)).status_code == 403
        assert (await client.put(_BINDING_URL, json={**workspace, "scope_id": default})).status_code == 200
        for key in (_WORKSPACE, _SESSION):
            cleared = await client.post(f"{_BINDING_URL}/clear", json={"key": key})
            assert cleared.json() == {"cleared": True}
            assert (await _resolve_host_scope(client, operator, key)).status_code == 404


@pytest.mark.anyio
async def test_personal_owner_manages_host_bindings_without_sharing_private_content(tmp_path):
    async with running_server(tmp_path) as client:
        admin, own = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        user, member = await _join_organization(client, admin)
        personal = (await client.get("/v1/my/org-session", headers=user)).json()["personal_scope_id"]
        resolved = await _resolve_host_scope(client, user, explicit=personal)
        assert resolved.status_code == 200, resolved.text
        assert resolved.json()["scope_id"] == personal
        assert (await _resolve_host_scope(client, admin, explicit=personal)).status_code == 403
        assert (
            await _grant(
                client, user, personal, (await client.get("/v1/access/me", headers=admin)).json()["principal"]["id"]
            )
        ).status_code == 403
        assert (await client.get("/v1/server-info", headers=user)).status_code == 401
        assert (await client.get("/v1/server-info", headers=await _personal_token(client, user))).status_code == 403
        assert (await _resolve_host_scope(client, user, explicit="missing")).status_code == 403
        assert (await client.put("/v1/scopes/default", headers=user, json={"scope_id": personal})).status_code == 403
        authorized = (await _bindings(client, user, personal)).json()["items"]
        grants = [item for item in authorized if item["subject"]["id"] == member["account_id"]]
        assert {item["role"] for item in grants} == {"scope.admin", "scope.contributor", "scope.reviewer"}
        for item in grants:
            assert (await _revoke(client, user, item)).status_code == 403
        for key in (_WORKSPACE, _SESSION):
            binding = {"key": key, "scope_id": personal}
            assert (await client.put(_BINDING_URL, headers=user, json=binding)).status_code == 200
            assert (
                await client.put(_BINDING_URL, headers=admin, json={"key": key, "scope_id": own})
            ).status_code == 403
            assert (await client.post(f"{_BINDING_URL}/clear", headers=admin, json={"key": key})).status_code == 403
            assert (await _resolve_host_scope(client, user, key)).json()["scope_id"] == personal
            assert (await client.post(f"{_BINDING_URL}/clear", headers=user, json={"key": key})).json()["cleared"]
        stale = {"key": _SESSION, "scope_id": personal}
        assert (await client.put(_BINDING_URL, headers=user, json=stale)).status_code == 200
        assert (await client.put(_BINDING_URL, json=stale)).status_code == 403
        assert (await client.delete(f"/v1/orgs/example/members/{member['id']}", headers=admin)).status_code == 204
        assert (await client.post(f"{_BINDING_URL}/clear", headers=user, json={"key": _SESSION})).status_code == 403
        assert (await _resolve_host_scope(client, _headers(ADMIN_AUTHORIZATION_VALUE), _SESSION)).status_code == 403
        assert (await client.post(f"{_BINDING_URL}/clear", json={"key": _SESSION})).json() == {"cleared": True}
        assert (await _resolve_host_scope(client, user, explicit=personal)).status_code == 403


@pytest.mark.anyio
async def test_host_binding_management_requires_both_targets_and_current_team(tmp_path):
    async with running_server(tmp_path) as client:
        owner, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        manager, _ = await _join_organization(client, owner, "manager@example.test", kind="admin")
        actor, member = await _join_organization(client, owner)
        team = await _create_entity(client, owner, "teams", "Team")
        project = (await _create_entity(client, owner))["scope_id"]
        path = f"/v1/orgs/example/members/{member['id']}/team"
        assert (await client.put(path, headers=owner, json={"team_id": team["team_id"]})).status_code == 204
        for scope in (project, team["scope_id"]):
            assert (await _grant(client, owner, scope, member["account_id"])).status_code == 201
        old = {"key": _WORKSPACE, "scope_id": project}
        new = {"key": _WORKSPACE, "scope_id": team["scope_id"]}
        assert (await client.put(_BINDING_URL, headers=manager, json=old)).status_code == 200
        assert (await _resolve_host_scope(client, manager, _WORKSPACE)).status_code == 403
        assert (await _resolve_host_scope(client, actor, _WORKSPACE)).json()["scope_id"] == project
        assert (await client.put(_BINDING_URL, headers=actor, json=new)).status_code == 403
        assert (await _grant(client, owner, team["scope_id"], member["account_id"], "scope.admin")).status_code == 201
        assert (await client.put(_BINDING_URL, headers=actor, json=new)).status_code == 403
        assert (await _resolve_host_scope(client, actor, _WORKSPACE)).json()["scope_id"] == project
        grant = await _grant(client, owner, project, member["account_id"], "scope.admin")
        assert grant.status_code == 201
        assert (await client.put(_BINDING_URL, headers=actor, json=new)).status_code == 200
        assert (await _revoke(client, owner, grant.json())).status_code == 200
        assert (await client.put(_BINDING_URL, headers=actor, json=old)).status_code == 403
        assert (await _resolve_host_scope(client, actor, _WORKSPACE)).json()["scope_id"] == team["scope_id"]
        assert (await client.put(path, headers=owner, json={"team_id": None})).status_code == 204
        assert (await _resolve_host_scope(client, actor, _WORKSPACE)).status_code == 403
        clear = f"{_BINDING_URL}/clear"
        assert (await client.post(clear, headers=actor, json={"key": _WORKSPACE})).status_code == 403
        assert (await client.post(clear, headers=manager, json={"key": _WORKSPACE})).json()["cleared"]


@pytest.mark.anyio
async def test_automatic_pin_keeps_readable_workspace_usable_without_granting_write(tmp_path):
    host = HostProfile(
        "codex",
        "test-agent",
        "powercontext.codex",
        "prompt_id",
        DiagnosticThrottle("test.json"),
        BootstrapState("PC_BOOTSTRAP", "PC_DATA"),
    )
    async with running_server(tmp_path) as client:
        operator = _headers(ADMIN_AUTHORIZATION_VALUE)
        owner, _ = await _bootstrap_admin(client, operator)
        reader, member = await _join_organization(client, owner)
        scope = await create_scope(client, "Existing")
        workspace = {"key": workspace_binding_key(host, str(tmp_path)), "scope_id": scope}
        assert (await client.put(_BINDING_URL, json=workspace)).status_code == 200
        assert (await _grant(client, operator, scope, member["account_id"])).status_code == 201

        async def resolve(actor):
            settings = ScopeBindingSettings(str(client.base_url).rstrip("/"), actor["Authorization"], None, 5)
            return await asyncio.to_thread(
                resolve_scope_id,
                host,
                str(tmp_path),
                session_id="active",
                settings=settings,
                deadline=monotonic() + 10,
                persist_session=True,
            )

        key = session_binding_key(host, "active")
        assert await resolve(await _personal_token(client, reader)) == scope
        assert (await _resolve_host_scope(client, operator, key)).status_code == 404
        empty = await client.post(f"{_BINDING_URL}/clear", headers=reader, json={"key": key})
        assert empty.json() == {"cleared": False}
        assert (await client.put(_BINDING_URL, headers=reader, json={"key": key, "scope_id": scope})).status_code == 403
        assert await resolve(operator) == scope
        assert (await _resolve_host_scope(client, reader, key)).json()["scope_id"] == scope


@pytest.mark.anyio
async def test_binding_race_cannot_overwrite_another_owners_target(tmp_path):
    replica_dir = tmp_path / "replica"
    replica_dir.mkdir()
    shared = {
        "POWERCONTEXT_SERVER_DATABASE": json.dumps({
            "kind": "sqlite",
            "url": f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}",
        })
    }
    async with (
        running_server(tmp_path, extra_env=shared) as client,
        running_server(replica_dir, extra_env=shared) as replica,
    ):
        first, own = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        second, _ = await _join_organization(client, first)
        personal = (await client.get("/v1/my/org-session", headers=second)).json()["personal_scope_id"]
        actors = [(client, first, own), (replica, second, personal)]
        results = await asyncio.gather(
            *(
                server.put(_BINDING_URL, headers=actor, json={"key": _SESSION, "scope_id": scope})
                for server, actor, scope in actors
            )
        )
        assert sorted(result.status_code for result in results) == [200, 403]
        for (server, actor, scope), result in zip(actors, results, strict=True):
            resolved = await _resolve_host_scope(server, actor, _SESSION)
            assert resolved.status_code == result.status_code
            if result.is_success:
                assert resolved.json()["scope_id"] == scope


@pytest.mark.anyio
async def test_subject_binding_still_requires_deployment_authority(tmp_path):
    async with running_server(tmp_path) as client:
        operator = _headers(ADMIN_AUTHORIZATION_VALUE)
        admin, _ = await _bootstrap_admin(client, operator)
        account = (await client.get("/v1/access/me", headers=admin)).json()["principal"]["id"]
        scope = await create_scope(client, "Existing")
        for role in ("scope.viewer", "scope.admin"):
            assert (await _grant(client, operator, scope, account, role)).status_code == 201
        key = {"integration": "subject", "kind": "user", "external_id": "shared-source"}
        payload = {"key": key, "scope_id": scope}
        assert (await client.put(_BINDING_URL, headers=admin, json=payload)).status_code == 403
        assert (await client.put(_BINDING_URL, json=payload)).status_code == 200
        assert (await _resolve_host_scope(client, admin, _SESSION, key)).status_code == 403
        clear = f"{_BINDING_URL}/clear"
        assert (await client.post(clear, headers=admin, json={"key": key})).status_code == 403
        assert (await _resolve_host_scope(client, operator, key)).json()["scope_id"] == scope
        assert (await client.post(clear, json={"key": key})).json() == {"cleared": True}
