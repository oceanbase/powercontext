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
import html
import json
import re
import sqlite3
from contextlib import AsyncExitStack, asynccontextmanager, closing
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

import aiosqlite
import httpx
import pytest
from pydantic import SecretStr

from powercontext.builtin.authz import AccessDeniedError
from powercontext.builtin.authz.composition import open_builtin_access_control
from powercontext.builtin.authz.models import PrincipalRef
from powercontext.builtin.authz.worker import WorkerSecuritySpec, open_worker_security
from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.supervision import ArtifactProcessingLeaseRepository
from powercontext.builtin.portability import BundleCompatibilityError
from powercontext.builtin.runtime import BuiltinConfig, CaptureSource, RuntimeConfig, open_builtin_runtime
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment
from powercontext.builtin.runtime.processing_execution import ScopeInvocation
from powercontext.client import PowerContextClient
from powercontext.server.authentication import AuthenticationRejectedError, AuthenticationResult, ProviderReadiness
from powercontext.server.factory import create_server_app
from powercontext.server.organization.accounts import OrganizationAccount
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, ServerSettings
from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE, running_server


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
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


_BOOTSTRAP = {"name": "Example", "slug": "example", "email": "owner@example.test"}


async def _register(client, code: str, token: str) -> httpx.Response:
    return await client.post(
        "/v1/org-registration", json={"invitation_code": code, "token_digest": sha256(token.encode()).hexdigest()}
    )


async def _bootstrap_admin(client, operator: dict[str, str]) -> tuple[dict[str, str], str]:
    invitation = await client.post("/v1/org-bootstrap", headers=operator, json=_BOOTSTRAP)
    assert invitation.status_code == 200, invitation.text
    token = token_urlsafe(32)
    registration = await _register(client, invitation.json()["invitation_code"], token)
    assert registration.status_code == 200, registration.text
    return _headers(token), registration.json()["personal_scope_id"]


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


async def _grant(client, admin: dict[str, str], scope_id: str, target: str) -> httpx.Response:
    return await client.post(
        "/v1/access/bindings/create",
        headers=admin,
        json={
            "subject": {"type": "user", "id": target},
            "resource": {"type": "scope", "scope_id": scope_id},
            "role": "scope.viewer",
            "idempotency_key": f"{scope_id}:{target}",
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
        conflict = await _register(second, admin_code, ADMIN_AUTHORIZATION_VALUE)
        assert conflict.status_code == 409, conflict.text
        other = await first.post("/v1/org-bootstrap", json={**bootstrap, "email": "other@example.test"})
        assert other.status_code == 200, other.text

        saved_admin: list[str] = []
        async with PowerContextClient(str(second.base_url)) as client:
            non_ascii_credential = "\u00e9"
            with pytest.raises(ValueError, match="visible ASCII"):
                await client.register_organization_account(
                    admin_code, token=non_ascii_credential, save_token=saved_admin.append
                )
            assert not saved_admin
            admin_session = await client.register_organization_account(admin_code, save_token=saved_admin.append)
            assert (await client.get_scope(admin_session.personal_scope_id)).scope_id == admin_session.personal_scope_id
        (admin_token,) = saved_admin
        admin = _headers(admin_token)
        roster = await first.get("/v1/orgs/example/members", headers=admin)
        assert roster.status_code == 200, roster.text
        assert [member["member_kind"] for member in roster.json()] == ["admin"]
        static_identity = (await first.get("/v1/access/me")).json()["principal"]
        account_identity = (await first.get("/v1/access/me", headers=admin)).json()["principal"]
        assert (static_identity["type"], static_identity["id"]) == ("service", "server-token")
        assert (account_identity["type"], account_identity["id"]) == ("user", roster.json()[0]["account_id"])
        assert (await first.get("/v1/orgs/example/members")).status_code == 403
        assert (await first.get(f"/v1/scopes/{admin_session.personal_scope_id}")).status_code == 403
        assert (await first.post("/v1/org-bootstrap", headers=admin, json=bootstrap)).status_code == 403
        assert (await first.post("/v1/org-bootstrap", json=bootstrap)).status_code == 409
        assert (await _register(first, other.json()["invitation_code"], token_urlsafe(32))).status_code == 409

        invitation = await first.post(
            "/v1/orgs/example/members/invite",
            headers=admin,
            json={"email": "mei@example.test", "org_member_kind": "collaborator"},
        )
        assert invitation.status_code == 200, invitation.text
        code = invitation.json()["invitation_code"]
        member_token = token_urlsafe(32)
        body = {"invitation_code": code, "token_digest": sha256(member_token.encode()).hexdigest()}
        original, replay = await asyncio.gather(
            first.post("/v1/org-registration", json=body), second.post("/v1/org-registration", json=body)
        )
        assert [original.status_code, replay.status_code] == [200, 200]
        session = original.json()
        assert replay.json() == session
        assert session["personal_scope_id"] != admin_session.personal_scope_id
        body["token_digest"] = sha256(b"different token").hexdigest()
        rejected = await second.post("/v1/org-registration", json=body)
        assert rejected.status_code == 403, rejected.text
        current = await second.get("/v1/my/org-session", headers=_headers(member_token))
        assert current.status_code == 200, current.text
        assert current.json() == session

        own_scope = session["personal_scope_id"]
        options = await second.get(
            "/dashboard/scope-options", params={"current": own_scope}, headers=_headers(member_token)
        )
        assert options.status_code == 200, options.text
        assert options.json()["current"]["scope_id"] == own_scope
        assert options.json()["current"]["kind"] == "personal"
        assert options.json()["current"] in options.json()["primary"]
        home = await second.get("/dashboard/home", headers=_headers(member_token))
        assert home.status_code == 200, home.text
        assert f'id="scope" name="scope" value="{own_scope}"' in home.text
        private_options = await second.get(
            "/dashboard/scope-options",
            params={"current": admin_session.personal_scope_id},
            headers=_headers(member_token),
        )
        assert private_options.status_code == 200, private_options.text
        assert private_options.json()["current"] is None
        assert admin_session.personal_scope_id not in private_options.text
        assert (
            await second.get("/v1/my/org-session", headers=_headers(sha256(member_token.encode()).hexdigest()))
        ).status_code == 401

        rotation_path = "/v1/my/account-token"
        malformed = await first.put(
            rotation_path,
            headers={**_headers(member_token), "Content-Type": "application/json"},
            content=b'{"token_digest":',
        )
        assert malformed.status_code == 400, malformed.text
        missing_digest = await first.put(rotation_path, headers=_headers(member_token), json={})
        assert missing_digest.status_code == 400, missing_digest.text
        candidate = {"token_digest": sha256(token_urlsafe(32).encode()).hexdigest()}
        assert (await first.put(rotation_path, json=candidate)).status_code == 403
        for existing_token in (ADMIN_AUTHORIZATION_VALUE, admin_token, member_token):
            conflict = {"token_digest": sha256(existing_token.encode()).hexdigest()}
            assert (await first.put(rotation_path, headers=_headers(member_token), json=conflict)).status_code == 409

        principal = (await second.get("/v1/access/me", headers=_headers(member_token))).json()["principal"]
        saved_token: list[str] = []
        async with PowerContextClient(str(first.base_url), token=member_token) as client:
            await client.rotate_organization_account_token(save_token=saved_token.append)
            assert (await client.get_access_principal()).principal.id == principal["id"]
        (rotated_token,) = saved_token
        assert (await second.get("/v1/my/org-session", headers=_headers(member_token))).status_code == 401
        assert (await _register(second, code, member_token)).status_code == 403
        assert (await _register(second, code, rotated_token)).status_code == 403

        candidates = (token_urlsafe(32), token_urlsafe(32))
        results = await asyncio.gather(
            *(
                replica.put(
                    rotation_path,
                    headers=_headers(rotated_token),
                    json={"token_digest": sha256(token.encode()).hexdigest()},
                )
                for replica, token in zip((first, second), candidates, strict=True)
            )
        )
        (winner,) = (index for index, response in enumerate(results) if response.status_code == 204)
        assert results[1 - winner].status_code in {401, 403}
        member_token = candidates[winner]
        for replica in (first, second):
            assert (await replica.get("/v1/my/org-session", headers=_headers(rotated_token))).status_code == 401
            updated = await replica.get("/v1/my/org-session", headers=_headers(member_token))
            assert updated.status_code == 200, updated.text
            assert updated.json() == session
            scope = await replica.get(f"/v1/scopes/{session['personal_scope_id']}", headers=_headers(member_token))
            assert scope.status_code == 200, scope.text

    conflicting_app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database_path}"),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr(member_token)),
        )
    )
    with pytest.raises(ValueError, match="deployment Bearer token conflicts with an organization account"):
        async with conflicting_app.router.lifespan_context(conflicting_app):
            pass


@pytest.mark.anyio
async def test_dashboard_switcher_groups_only_readable_managed_scopes(tmp_path: Path):
    async with running_server(tmp_path, extra_env={"POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true"}) as client:
        admin, _ = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        base = "/v1/orgs/example"
        invitation = await client.post(
            f"{base}/members/invite",
            headers=admin,
            json={"email": "member@example.test", "org_member_kind": "collaborator"},
        )
        token = token_urlsafe(32)
        registration = await _register(client, invitation.json()["invitation_code"], token)
        personal = registration.json()["personal_scope_id"]
        headers = _headers(token)
        (member,) = (await client.get("/v1/my/orgs", headers=headers)).json()
        identity = (await client.get("/v1/access/me", headers=headers)).json()["principal"]["id"]
        team = (await client.post(f"{base}/teams", headers=admin, json={"name": "Developers"})).json()
        project = (await client.post(f"{base}/projects", headers=admin, json={"name": "SDK"})).json()
        assigned = await client.put(
            f"{base}/members/{member['id']}/team", headers=admin, json={"team_id": team["team_id"]}
        )
        assert assigned.status_code == 204, assigned.text
        for scope in (team, project):
            grant = await _grant(client, admin, scope["scope_id"], identity)
            assert grant.status_code == 201, grant.text

        # Following an unscoped link must not require access to the deployment default.
        assert (await client.get("/v1/scopes/default", headers=headers)).status_code == 403
        for page in ("runtime", "observability"):
            global_page = await client.get(f"/dashboard/{page}", headers=headers)
            assert global_page.status_code == 200
            link = re.search(r'href="(/dashboard/notes[^"]*)"', global_page.text)
            assert link
            notes = await client.get(html.unescape(link[1]), headers=headers)
            assert notes.status_code == 200
            assert f'id="scope" name="scope" value="{personal}"' in notes.text
        for page in ("home", "methods", "processing", "usage"):
            content = await client.get(f"/dashboard/{page}", headers=headers)
            assert content.status_code == 200
            assert f'id="scope" name="scope" value="{personal}"' in content.text
        for selected in ("", project["scope_id"]):
            explicit = await client.get("/dashboard/notes", params={"scope": selected}, headers=headers)
            assert explicit.status_code == 200
            assert f'id="scope" name="scope" value="{selected}"' in explicit.text

        async def options(group):
            response = await client.get("/dashboard/scope-options", params={"group": group}, headers=headers)
            assert response.status_code == 200, response.text
            return {item["kind"]: item["scope_id"] for item in response.json()["items"]}

        assert await options("primary") == {"personal": personal, "team": team["scope_id"]}
        assert await options("project") == {"project": project["scope_id"]}
        assert await options("independent") == {}
        home = await client.get("/dashboard/home", params={"scope": personal}, headers=headers)
        assert home.status_code == 200, home.text
        assert home.text.count('id="scope-switcher"') == 1
        assert team["scope_id"] not in home.text and project["scope_id"] not in home.text

        # Keep recent projects ahead of the name-ordered set across the page boundary.
        titles = ["SDK", "Zulu", "Gold", "Delta", "Echo", "Bravo", "Alpha", "Foxtrot", "Charlie"]
        projects = {"SDK": project["scope_id"]}
        hidden = (await client.post(f"{base}/projects", headers=admin, json={"name": "Hidden"})).json()["scope_id"]
        for title in titles[1:]:
            added = await client.post(f"{base}/projects", headers=admin, json={"name": title})
            scope_id = added.json()["scope_id"]
            assert (await _grant(client, admin, scope_id, identity)).status_code == 201
            projects[title] = scope_id
        path = "/dashboard/scope-options"
        for recent in ([], ["Zulu", "Echo"]):
            params = {"group": "project", "recent": [projects[title] for title in recent]}
            initial = await client.get(path, params={**params, "group": "initial"}, headers=headers)
            assert initial.headers["cache-control"] == "no-store"
            first = initial.json()
            assert {item["scope_id"] for item in first["primary"]} == {personal, team["scope_id"]}
            assert first["roots"]["items"] == []
            assert len(first["items"]) == 7
            cursor = first["next_cursor"]
            assert cursor
            second = (await client.get(path, params={**params, "cursor": cursor}, headers=headers)).json()
            assert second["next_cursor"] is None
            expected = recent + sorted(set(titles) - set(recent))
            assert [item["scope_id"] for item in first["items"] + second["items"]] == [
                projects[name] for name in expected
            ]
        mismatch = await client.get(path, params={"group": "project", "cursor": cursor}, headers=headers)
        assert mismatch.status_code == 400
        # Browsing should not generate denied reads for every unrelated project in the deployment.
        audit = await client.post(
            "/v1/access/audit/list",
            headers=admin,
            json={"resource": {"type": "scope", "scope_id": hidden}, "action": "scope.read"},
        )
        assert audit.status_code == 200
        assert not audit.json()["items"]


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
        assert (await _register(client, code, ADMIN_AUTHORIZATION_VALUE)).status_code == 409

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
    admin_token = token_urlsafe(32)
    admin = _headers(admin_token)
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
        info, replay = await asyncio.gather(
            _register(first, code, admin_token),
            _register(second, code, admin_token),
        )
        assert info.status_code == 200, info.text
        assert replay.status_code == 200, replay.text
        assert replay.json() == info.json()
        assert (await legacy.get("/v1/scopes")).status_code == 503
        reserved = await first.post(
            "/v1/scopes",
            headers=operator,
            json={
                "title": "Standalone",
                "summary": "User-managed metadata",
                "idempotency_key": "standalone",
                "external_references": [{"kind": "organization-scope-owner", "value": "managed"}],
            },
        )
        assert reserved.status_code == 422, reserved.text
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
                assert (await second.post(path, headers=admin, json=payload)).status_code == 200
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
        assert (await second.get(f"/v1/scopes/{project_scope}", headers=admin)).status_code == 403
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
        assert listed.isdisjoint({personal, team_scope, project_scope})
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
        chen_token = token_urlsafe(32)
        signup = await _register(second, code, chen_token)
        assert signup.status_code == 200, signup.text
        assert (await _register(first, code, chen_token)).json() == signup.json()
        assert (await _register(first, code, token_urlsafe(32))).status_code == 403

    async with _replica(settings, accounts) as restarted:
        assert (await restarted.get(f"{base}/projects", headers=admin)).json() == [project]
        assert (
            await restarted.get(f"/v1/scopes/{signup.json()['personal_scope_id']}", headers=_headers(chen_token))
        ).status_code == 200


async def _seed_organization_admin(settings: ServerSettings) -> None:
    await asyncio.to_thread(prepare_server_storage, settings)
    async with open_builtin_access_control(
        settings.database,
        server_administrators=(PrincipalRef(type="user", id="admin"),),
        deployment_id=settings.access.deployment_id,
    ):
        pass


@pytest.mark.anyio
async def test_organization_admin_must_hand_off_every_managed_scope(tmp_path: Path):
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'handoff.sqlite'}"),
        access=AccessControlConfig(mode="enforced"),
    )
    await _seed_organization_admin(settings)
    base = "/v1/orgs/example"
    successor = _headers("mei")
    async with _replica(settings, Accounts()) as client:
        owner, _ = await _bootstrap_admin(client, _headers("admin"))
        member = (await client.get("/v1/my/orgs", headers=owner)).json()[0]
        target = f"{base}/members/{member['id']}"
        invite = await client.post(
            f"{base}/members/invite", headers=owner, json={"email": "mei@example.test", "org_member_kind": "admin"}
        )
        assert invite.status_code == 200
        assert (
            await client.post("/v1/my/org-membership-requests/example/accept", headers=successor)
        ).status_code == 204
        for kind in ("teams", "projects"):
            created = await client.post(f"{base}/{kind}", headers=owner, json={"name": kind})
            assert created.status_code == 201
            resource = {"type": "scope", "scope_id": created.json()["scope_id"]}
            bindings = await client.post(
                "/v1/access/bindings/list", headers=owner, json={"management_resource": resource}
            )
            admin = next(item for item in bindings.json()["items"] if item["role"] == "scope.admin")
            revoked = await client.post(
                "/v1/access/bindings/revoke",
                headers=owner,
                json={
                    "binding_id": admin["binding_id"],
                    "expected_version": admin["version"],
                    "idempotency_key": f"revoke-{kind}",
                },
            )
            demoted = await client.post(f"{target}/edit", headers=successor, json={"member_kind": "collaborator"})
            removed = await client.delete(target, headers=successor)
            for response in (revoked, demoted, removed):
                assert response.status_code == 409, response.text
                assert response.json()["error"]["code"] == "scope_admin_handoff_required"
            handoff = await client.post(
                "/v1/access/bindings/create",
                headers=owner,
                json={
                    "resource": resource,
                    "subject": {"type": "user", "id": "mei"},
                    "role": "scope.admin",
                    "idempotency_key": f"handoff-{kind}",
                },
            )
            assert handoff.status_code == 201, handoff.text
        assert (await client.delete(target, headers=successor)).status_code == 204
        for kind in ("teams", "projects"):
            (entity,) = (await client.get(f"{base}/{kind}", headers=successor)).json()
            management = {"type": "scope", "scope_id": entity["scope_id"]}
            result = await client.post(
                "/v1/access/bindings/list", headers=successor, json={"management_resource": management}
            )
            assert result.status_code == 200
            assert [entry["subject"]["id"] for entry in result.json()["items"] if entry["state"] == "active"] == ["mei"]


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
            lease = await ArtifactProcessingLeaseRepository().start_single_process_term(connection, "worker")
            pending = await ArtifactProcessingIntentRepository().request(connection, scope_id, binding_name)
        assignment = ArtifactProcessingWorkAssignment(
            binding_name=binding_name,
            scope_id=scope_id,
            artifact_family="memory",
            claimed_request_generation=pending.requested_generation,
            fence=lease.fence("single-process"),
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
        assert edited.json()["external_references"] == [{"kind": "organization-scope-owner", "value": "managed"}]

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
