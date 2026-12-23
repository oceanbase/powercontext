# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Exercise shared session and credential policy through real HTTP clients."""

import asyncio
import json
import os
from pathlib import Path
from secrets import token_urlsafe

import httpx
import pytest

from tests.e2e.account_client import EMAIL, browser_client, register_owner
from tests.e2e.plugin_server import running_server

TOKEN = {"name": "CI", "permission_profile": "read", "resource_mode": "all_authorized"}


async def _login(browser: httpx.AsyncClient, password: str, *, email: str = EMAIL) -> str:
    response = await browser.post("/v1/auth/login", json={"email": email, "password": password})
    response.raise_for_status()
    browser.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return response.json()["account"]["id"]


@pytest.mark.anyio
@pytest.mark.skipif(
    os.environ.get("POWERCONTEXT_TEST_ACCOUNT_EXPIRY") != "1",
    reason="Set POWERCONTEXT_TEST_ACCOUNT_EXPIRY=1 to wait for the real ten-minute reauthentication window",
)
async def test_stale_password_change_requires_reauthentication_without_charging_attempts(tmp_path: Path) -> None:
    password = token_urlsafe(32)
    replacement = token_urlsafe(32)
    async with (
        running_server(tmp_path, public_cli=True) as operator,
        browser_client(operator) as browser,
        browser_client(operator) as other,
    ):
        account = await register_owner(operator, browser, password)
        assert await _login(other, password) == account
        await asyncio.sleep(601)
        for path, payload in (
            ("/v1/my/tokens", TOKEN),
            ("/v1/my/tokens/revoke-all", None),
            ("/v1/my/sessions/revoke-others", None),
        ):
            stale = await browser.post(path, json=payload)
            assert stale.status_code == 403 and stale.json()["error"]["code"] == "reauthentication_required"

        change = {"current_password": password, "new_password": replacement}
        for candidate in [token_urlsafe(32)] + [password] * 5:
            stale = await browser.put("/v1/auth/password", json={**change, "current_password": candidate})
            assert stale.status_code == 403 and stale.json()["error"]["code"] == "reauthentication_required"

        assert (await browser.post("/v1/auth/reauthenticate", json={"password": password})).status_code == 204
        assert (await browser.post("/v1/my/tokens", json=TOKEN)).status_code == 201
        assert (await other.post("/v1/my/tokens", json=TOKEN)).status_code == 403
        assert (await browser.put("/v1/auth/password", json=change)).status_code == 204
        assert (await other.get("/v1/auth/session")).status_code == 401
        assert await _login(other, replacement) == account


@pytest.fixture
async def replicas(tmp_path: Path):
    peer = tmp_path / "peer"
    peer.mkdir()
    env = {
        "POWERCONTEXT_SERVER_DATABASE": json.dumps({
            "kind": "sqlite",
            "url": f"sqlite+aiosqlite:///{tmp_path / 'accounts.sqlite'}",
        })
    }
    async with (
        running_server(tmp_path, public_cli=True, extra_env=env) as first,
        running_server(peer, public_cli=True, extra_env=env) as second,
        browser_client(first) as desktop,
        browser_client(second) as mobile,
    ):
        password = " " + token_urlsafe(24) + " "
        account = await register_owner(first, desktop, password)
        yield second, desktop, mobile, account, password


@pytest.mark.anyio
async def test_personal_token_replay_across_lifetime_policy_change(tmp_path: Path) -> None:
    password = token_urlsafe(32)
    payload = {**TOKEN, "idempotency_key": token_urlsafe(16), "expires_in_days": 60}
    async with running_server(tmp_path, public_cli=True) as operator, browser_client(operator) as browser:
        account = await register_owner(operator, browser, password)
        original = await browser.post("/v1/my/tokens", json=payload)
        assert original.status_code == 201
        assert original.headers["cache-control"] == "no-store"
        metadata = original.json()
        assert metadata.pop("token").startswith("pc_pat_")

    policy = {"POWERCONTEXT_SERVER_ACCOUNT_SECURITY": json.dumps({"max_token_days": 30})}
    async with (
        running_server(tmp_path, public_cli=True, extra_env=policy) as operator,
        browser_client(operator) as browser,
    ):
        assert await _login(browser, password) == account
        replay = await browser.post("/v1/my/tokens", json=payload)
        assert replay.status_code == 201 and replay.json() == metadata
        conflict = await browser.post("/v1/my/tokens", json={**payload, "name": "Other"})
        assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "idempotency_conflict"
        fresh = await browser.post("/v1/my/tokens", json={**payload, "idempotency_key": token_urlsafe(16)})
        assert fresh.status_code == 400 and fresh.json()["error"]["code"] == "invalid_token_lifetime"
        assert (await browser.delete("/v1/my/tokens/" + metadata["token_id"])).status_code == 204
        revoked = await browser.post("/v1/my/tokens", json=payload)
        assert revoked.status_code == 201 and revoked.json()["revoked_at"] is not None
        assert revoked.json()["token_id"] == metadata["token_id"] and "token" not in revoked.json()
        assert (await browser.get("/v1/my/tokens")).json() == [revoked.json()]


@pytest.mark.anyio
async def test_two_sessions_and_three_personal_tokens_are_independently_revocable(replicas) -> None:
    operator, desktop, mobile, account, password = replicas
    assert await _login(mobile, password, email=f" {EMAIL.upper()} ") == account
    sessions = (await desktop.get("/v1/my/sessions")).json()
    assert len(sessions) == 2 and sum(item["current"] for item in sessions) == 1
    scope = (await mobile.get("/v1/my/org-session")).json()["personal_scope_id"]
    project = await desktop.post("/v1/orgs/example/projects", json={"name": "Project"})
    assert project.status_code == 201
    other = project.json()["scope_id"]
    request = {
        **TOKEN,
        "resource_mode": "selected",
        "scope_ids": [scope, other, scope],
        "idempotency_key": token_urlsafe(16),
    }
    responses = await asyncio.gather(
        desktop.post("/v1/my/tokens", json=request),
        mobile.post("/v1/my/tokens", json={**request, "scope_ids": [other, scope]}),
    )
    assert all(response.status_code == 201 for response in responses)
    assert responses[0].json()["token_id"] == responses[1].json()["token_id"]
    (first,) = [r.json() for r in responses if "token" in r.json()]
    extra = await asyncio.gather(
        desktop.post("/v1/my/tokens", json={**TOKEN, "name": "Agent"}),
        mobile.post("/v1/my/tokens", json={**TOKEN, "name": "MCP"}),
    )
    assert all(response.status_code == 201 for response in extra)
    tokens = [first, *(response.json() for response in extra)]
    credentials = [{"Authorization": "Bearer " + issued["token"]} for issued in tokens]
    listing = await desktop.get("/v1/my/tokens")
    assert len(listing.json()) == 3 and all(
        "token" not in item and "secret_digest" not in item for item in listing.json()
    )
    expected = (await desktop.get("/v1/access/me")).json()["principal"]
    assert (expected["type"], expected["id"]) == ("user", account)
    assert (await mobile.get("/v1/access/me")).json()["principal"] == expected
    for headers in credentials:
        assert (await operator.get("/v1/access/me", headers=headers)).json()["principal"] == expected
    assert (await desktop.get("/v1/my/tokens", headers=credentials[0])).status_code == 403
    copied_cookie = {"Authorization": "Bearer " + desktop.cookies["pc_session"]}
    assert (await desktop.get("/v1/access/me", headers=copied_cookie)).status_code == 401
    duplicates = [("Authorization", headers["Authorization"]) for headers in credentials[:2]]
    assert (await desktop.get("/v1/access/me", headers=duplicates)).status_code == 401
    invite = await desktop.post("/v1/orgs/example/members/invite", headers=credentials[0], json={})
    assert invite.status_code == 403

    assert (await mobile.delete("/v1/my/tokens/" + first["token_id"])).status_code == 204
    assert (await desktop.get("/v1/access/me", headers=credentials[0])).status_code == 401
    for headers in credentials[1:]:
        assert (await desktop.get(f"/v1/scopes/{scope}", headers=headers)).status_code == 200
    assert (await desktop.post("/v1/my/tokens/revoke-all")).status_code == 204
    for headers in credentials[1:]:
        assert (await mobile.get("/v1/access/me", headers=headers)).status_code == 401

    # Keep the original browser's cookie even though the peer clears its own jar on logout.
    async with browser_client(operator) as peer:
        peer.cookies.update(desktop.cookies)
        assert (await peer.post("/v1/auth/logout")).status_code == 403
        peer.headers["X-CSRF-Token"] = mobile.headers["X-CSRF-Token"]
        assert (await peer.post("/v1/auth/logout")).status_code == 403
        peer.headers["X-CSRF-Token"] = desktop.headers["X-CSRF-Token"]
        assert (await peer.post("/v1/auth/logout", headers={"Origin": "https://other.test"})).status_code == 403
        assert (await peer.get("/v1/auth/session")).status_code == 200
        assert (await peer.post("/v1/auth/logout")).status_code == 204
        assert not peer.cookies
    assert (await desktop.get("/v1/auth/session")).status_code == 401
    assert (await mobile.get("/v1/auth/session")).status_code == 200
    assert await _login(desktop, password) == account
    assert (await desktop.post("/v1/my/sessions/revoke-others")).status_code == 204
    assert (await mobile.get("/v1/auth/session")).status_code == 401
    assert (await desktop.get("/v1/auth/session")).status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["change", "reset"])
async def test_old_password_cannot_leave_live_sessions_after_a_concurrent_rotation(replicas, operation: str) -> None:
    operator, desktop, mobile, account, password = replicas
    assert await _login(mobile, password) == account
    original = httpx.Cookies(desktop.cookies)
    replacement = token_urlsafe(32)
    if operation == "reset":
        issue = await operator.post(f"/v1/admin/accounts/{account}/password-reset", json={})
        assert issue.status_code == 201
        rotate = desktop.post(
            "/v1/auth/password/reset", json={"code": issue.json()["code"], "new_password": replacement}
        )
    else:
        rotate = desktop.put("/v1/auth/password", json={"current_password": password, "new_password": replacement})

    async with browser_client(operator) as contender:
        credentials = {"email": EMAIL, "password": password}
        login, reauth, rotated = await asyncio.gather(
            contender.post("/v1/auth/login", json=credentials),
            mobile.post("/v1/auth/reauthenticate", json={"password": password}),
            rotate,
        )
        assert rotated.status_code == 204
        # A concurrent login may finish before rotation, but any session it
        # issued for the old password must already be unusable after rotation.
        assert login.status_code in {200, 401}
        assert reauth.status_code in {204, 401}
        if login.status_code == 401:
            assert login.json()["error"]["code"] == "invalid_credentials"
            assert "set-cookie" not in login.headers
        assert (await contender.get("/v1/auth/session")).status_code == 401
        assert (await mobile.get("/v1/auth/session")).status_code == 401
        current = await desktop.get("/v1/auth/session")
        assert current.status_code == (200 if operation == "change" else 401)
        desktop.cookies.clear()
        desktop.cookies.update(original)
        assert (await desktop.get("/v1/auth/session")).status_code == 401
        assert (await contender.post("/v1/auth/login", json=credentials)).status_code == 401
        assert await _login(contender, replacement) == account


@pytest.mark.anyio
async def test_replicas_share_login_backoff_and_success_clears_it(replicas) -> None:
    _, desktop, mobile, account, password = replicas
    path = "/v1/auth/login"
    wrong = {"email": EMAIL.upper(), "password": password.strip()}
    cross_origin = await desktop.post(
        path, json={"email": EMAIL, "password": password}, headers={"Origin": "https://other.test"}
    )
    assert cross_origin.status_code == 403 and "set-cookie" not in cross_origin.headers
    invalid = await desktop.post(path, json={**wrong, "unexpected": password})
    assert (
        invalid.status_code == 400 and password not in invalid.text and invalid.headers["cache-control"] == "no-store"
    )
    unknown = await mobile.post(path, json={**wrong, "email": "unknown@example.test"})
    first = await desktop.post(path, json=wrong)
    assert first.status_code == unknown.status_code == 401 and first.json() == unknown.json()
    attempts = await asyncio.gather(
        *(client.post(path, json=wrong) for client in (desktop, mobile, desktop, mobile, desktop))
    )
    assert sorted(response.status_code for response in attempts) == [401, 401, 401, 401, 429]
    blocked = next(response for response in attempts if response.status_code == 429)
    initial_delay = int(blocked.headers["Retry-After"])
    assert initial_delay > 0
    isolated = await desktop.post(path, json={**wrong, "email": "unknown@example.test"})
    assert isolated.status_code == 401
    await asyncio.sleep(initial_delay)
    retries = await asyncio.gather(mobile.post(path, json=wrong), desktop.post(path, json=wrong))
    assert sorted(response.status_code for response in retries) == [401, 429]
    blocked = next(response for response in retries if response.status_code == 429)
    delay = int(blocked.headers["Retry-After"])
    assert delay > initial_delay
    await asyncio.sleep(delay)
    assert await _login(mobile, password) == account
    assert (await desktop.post(path, json=wrong)).status_code == 401
    assert await _login(desktop, password) == account


@pytest.mark.anyio
async def test_password_change_can_revoke_an_explicitly_non_expiring_token(tmp_path: Path) -> None:
    config = {"POWERCONTEXT_SERVER_ACCOUNT_SECURITY": json.dumps({"allow_non_expiring_tokens": True})}
    password = chr(0x1F511) * 15
    async with (
        running_server(tmp_path, extra_env=config, public_cli=True) as operator,
        browser_client(operator) as browser,
        browser_client(operator) as fresh,
    ):
        account = await register_owner(operator, browser, password)
        assert await _login(fresh, password) == account
        response = await browser.post("/v1/my/tokens", json={**TOKEN, "expires_in_days": 0})
        assert response.status_code == 201 and response.json()["expires_at"] is None
        headers = {"Authorization": "Bearer " + response.json()["token"]}
        assert (await operator.get("/v1/access/me", headers=headers)).status_code == 200

        replacement = chr(0x1F512) * 256
        change = {"current_password": password, "new_password": replacement, "revoke_tokens": True}
        for invalid in (password[:-1], replacement + "!"):
            rejected = await browser.put("/v1/auth/password", json={**change, "new_password": invalid})
            assert rejected.status_code == 400 and invalid not in rejected.text
        assert (await fresh.get("/v1/auth/session")).status_code == 200
        assert (await browser.put("/v1/auth/password", json=change)).status_code == 204
        assert (await operator.get("/v1/access/me", headers=headers)).status_code == 401
        assert (await fresh.get("/v1/auth/session")).status_code == 401
        assert await _login(fresh, replacement) == account


@pytest.mark.anyio
async def test_credential_management_and_idempotency_keys_are_account_local(replicas) -> None:
    operator, owner, member, _, _ = replicas
    members = "/v1/orgs/example/members"
    invite = {"email": "member@example.test", "org_member_kind": "collaborator"}
    invitation = await owner.post(f"{members}/invite", json=invite)
    assert invitation.status_code == 200
    password = token_urlsafe(24)
    registration = await member.post(
        "/v1/org-registration", json={"invitation_code": invitation.json()["invitation_code"], "password": password}
    )
    assert registration.status_code == 200
    session = (await member.get("/v1/auth/session")).json()
    member.headers["X-CSRF-Token"] = session["csrf_token"]
    account = session["account"]["id"]
    data = {**TOKEN, "idempotency_key": token_urlsafe(16)}
    own = await owner.post("/v1/my/tokens", json=data)
    issued = await member.post("/v1/my/tokens", json=data)
    assert own.status_code == issued.status_code == 201
    assert own.json()["token_id"] != issued.json()["token_id"]
    assert (await owner.delete("/v1/my/tokens/" + issued.json()["token_id"])).status_code == 404
    assert (await owner.delete("/v1/my/sessions/" + session["session"]["id"])).status_code == 404
    headers = {"Authorization": "Bearer " + issued.json()["token"]}
    assert (await operator.get("/v1/access/me", headers=headers)).json()["principal"]["id"] == account
    assert (await member.get("/v1/auth/session")).status_code == 200

    roster = (await owner.get(members)).json()
    member_id = next(row["id"] for row in roster if row["account_id"] == account)
    assert (await owner.delete(f"{members}/{member_id}")).status_code == 204
    assert (await owner.get("/v1/access/me", headers=headers)).status_code == 401
    async with browser_client(operator) as fresh:
        assert await _login(fresh, password, email=invite["email"]) == account
        previous = registration.json()["personal_scope_id"]
        assert (await fresh.get(f"/v1/scopes/{previous}")).status_code == 403
        assert (await fresh.post("/v1/my/tokens", json=TOKEN)).status_code == 403
        assert (await owner.post(f"{members}/invite", json=invite)).status_code == 200
        assert (await fresh.post("/v1/my/org-membership-requests/example/accept")).status_code == 204
        replay = await fresh.post("/v1/my/tokens", json=data)
        assert replay.status_code == 201 and replay.json()["token_id"] == issued.json()["token_id"]
        assert replay.json()["revoked_at"] is not None and "token" not in replay.json()
        assert (await owner.get("/v1/access/me", headers=headers)).status_code == 401
