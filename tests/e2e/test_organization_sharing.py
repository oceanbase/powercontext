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


"""Account sharing across independently administered project and team Scopes."""

import pytest

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.settings import AccessControlConfig, ServerSettings
from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE, wait_for
from tests.e2e.test_organization import (
    Accounts,
    _bootstrap_admin,
    _create_entity,
    _grant,
    _headers,
    _join_organization,
    _personal_token,
    _replica,
    _revoke,
    _seed_organization_admin,
)

ROOT = "/v1/orgs/example"
CONTENT = {"situation": "Retries", "action": "Replay", "outcome": "Duplicate", "lesson": "Use unique keys"}


@pytest.fixture
async def client(tmp_path):
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'sharing.sqlite'}"),
        access=AccessControlConfig(mode="enforced", background_principal_id="processor"),
    )
    await _seed_organization_admin(settings)
    async with _replica(settings, Accounts()) as client:
        yield client


async def create_share(client, actor, source, name="Load tests"):
    payload = {"name": name, "request_id": name, "entries": [{"source_scope_id": source, "family": "experience"}]}
    result = await client.post(f"{ROOT}/shares", headers=actor, json=payload)
    assert result.status_code == 201, result.text
    replay = await client.post(f"{ROOT}/shares", headers=actor, json=payload)
    assert replay.json() == result.json()
    return result.json()


async def offer(client, actor, share, project, version=1):
    recipient = (
        {"kind": "project", "id": project["project_id"]}
        if "project_id" in project
        else {"kind": "team", "id": project["team_id"]}
    )
    result = await client.post(
        f"{ROOT}/shares/{share['share_id']}/grants",
        headers=actor,
        json={
            "recipient": recipient,
            "families": ["experience"],
            "expected_version": version,
            "retain": True,
            "derive_skill": True,
        },
    )
    assert result.status_code == 201, result.text
    return result.json()


async def subscribe(client, actor, grant, enabled=True):
    return await client.put(
        f"{ROOT}/share-grants/{grant['grant_id']}/subscription",
        headers=actor,
        json={"expected_version": grant["version"], "enabled": enabled, "families": ["experience"]},
    )


async def write(client, actor, scope, lesson):
    result = await client.post(
        f"/v1/scopes/{scope}/artifacts",
        headers=actor,
        json={"family": "experience", "content": {**CONTENT, "lesson": lesson}},
    )
    assert result.status_code == 201, result.text
    return result.json()["artifact_id"]


async def copies(client, actor, target, count):
    async def read():
        page = await client.get(f"/v1/scopes/{target}/artifacts/experience", headers=actor)
        assert page.status_code == 200, page.text
        return page.json()["items"]

    results = await wait_for(read, lambda rows: len(rows) >= count, seconds=10)
    assert len(results) == count
    return results


async def revise(client, actor, path, lesson):
    head = await client.get(path, headers=actor)
    result = await client.put(
        path, headers={**actor, "If-Match": head.headers["etag"]}, json={"content": {**CONTENT, "lesson": lesson}}
    )
    assert result.status_code == 200, result.text


@pytest.mark.anyio
async def test_delivery_coalesces_offline_writes_and_updates_one_copy(tmp_path):
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'heads.sqlite'}"),
        access=AccessControlConfig(mode="enforced", background_principal_id="processor"),
    )
    await _seed_organization_admin(settings)
    accounts = Accounts()
    async with _replica(settings, accounts) as client:
        admin, personal = await _bootstrap_admin(client, _headers("admin"))
        orders = await _create_entity(client, admin)
        target = orders["scope_id"]
        artifact = await write(client, admin, personal, "Before subscription")
        await write(client, admin, personal, "Never changed")
        for name in ("First", "Another"):
            grant = await offer(client, admin, await create_share(client, admin, personal, name), orders)
            assert (await subscribe(client, admin, grant)).status_code == 200
    offline = settings.model_copy(update={"access": AccessControlConfig(mode="enforced")})
    path = f"/v1/scopes/{personal}/artifacts/experience/{artifact}"
    async with _replica(offline, accounts) as client:
        await revise(client, admin, path, "Second")
        await revise(client, admin, path, "Third")
        forgotten = await write(client, admin, personal, "Withdrawn")
        base = f"/v1/scopes/{personal}/artifacts/experience/{forgotten}"
        governance = await client.get(base + "/governance", headers=admin)
        assert governance.status_code == 200, governance.text
        result = await client.post(
            base + "/forget", headers=admin, json={"revision": 1, "state_version": governance.json()["state_version"]}
        )
        assert result.status_code == 200, result.text
    async with _replica(settings, accounts) as client:
        (item,) = await copies(client, admin, target, 1)
        key = item["artifact_id"]
        receipt = f"{ROOT}/deliveries/{target}/{key}"
        copy = f"/v1/scopes/{target}/artifacts/experience/{key}"
        first = (await client.get(receipt + "/1", headers=admin)).json()
        assert first["source_revision"] == 3 and first["derive_skill"] and first["retain"]
        head = await client.get(copy, headers=admin)
        edited = await client.put(copy, headers={**admin, "If-Match": head.headers["etag"]}, json={"content": CONTENT})
        assert edited.status_code in (403, 422), edited.text
        await revise(client, admin, path, "Fourth")

        async def latest():
            return (await client.get(copy, headers=admin)).json()

        current = await wait_for(latest, lambda row: row["revision"] == 2, seconds=10)
        assert current["content"]["lesson"] == "Fourth"
        assert (await client.get(receipt + "/1", headers=admin)).json() == first
        assert (await client.get(receipt + "/2", headers=admin)).json()["source_revision"] == 4
        assert (await client.get(receipt + "/0", headers=admin)).status_code in (400, 422)
        await copies(client, admin, target, 1)


@pytest.mark.anyio
async def test_provider_cannot_enroll_recipient_or_expose_another_members_scope(client):
    admin, personal = await _bootstrap_admin(client, _headers("admin"))
    viewer, member = await _join_organization(client, admin)
    project = await _create_entity(client, admin)
    assert (await _grant(client, admin, project["scope_id"], member["account_id"])).status_code == 201
    payload = {
        "name": "Private",
        "request_id": "private",
        "entries": [{"family": "experience", "source_scope_id": personal}],
    }
    for actor in (viewer, await _personal_token(client, admin)):
        response = await client.post(f"{ROOT}/shares", headers=actor, json=payload)
        assert response.status_code in (401, 403), response.text
    grant = await offer(client, admin, await create_share(client, admin, personal), project)
    assert (await subscribe(client, viewer, grant)).status_code == 403
    payload["entries"] = [{"family": "experience", "source_scope_id": project["scope_id"]}]
    assert (await client.post(f"{ROOT}/shares", headers=admin, json=payload)).status_code == 403


@pytest.mark.anyio
async def test_auto_subscription_manual_opt_out_and_revoke_are_recipient_local(client):
    admin, personal = await _bootstrap_admin(client, _headers("admin"))
    (member,) = (await client.get("/v1/my/orgs", headers=admin)).json()
    orders = await _create_entity(client, admin)
    search = await _create_entity(client, admin, name="Other")
    rule = {
        "recipient": {"kind": "project", "id": orders["project_id"]},
        "provider_id": member["id"],
        "family": "experience",
        "enabled": True,
        "expected_version": 0,
    }
    setup = await client.put(f"{ROOT}/auto-subscriptions", headers=admin, json=rule)
    assert setup.status_code == 200, setup.text
    share = await create_share(client, admin, personal)
    denied = await client.post(
        f"{ROOT}/shares/{share['share_id']}/grants",
        headers=admin,
        json={
            "recipient": rule["recipient"],
            "families": ["experience"],
            "expected_version": 1,
            "retain": True,
            "derive_skill": False,
        },
    )
    assert denied.status_code == 400
    auto = await offer(client, admin, share, orders)
    assert auto["subscription"] == "automatic"
    manual = await offer(client, admin, share, search, 2)
    result = await subscribe(client, admin, manual)
    assert result.status_code == 200, result.text
    await write(client, admin, personal, "First")
    await copies(client, admin, orders["scope_id"], 1)
    assert (await subscribe(client, admin, auto, False)).status_code == 200
    for version in (1, 2):
        assert (
            await client.put(
                f"{ROOT}/auto-subscriptions",
                headers=admin,
                json={**rule, "expected_version": version, "enabled": version == 2},
            )
        ).status_code == 200
    await write(client, admin, personal, "Second")
    await copies(client, admin, search["scope_id"], 2)
    assert (await subscribe(client, admin, auto)).status_code == 409
    await copies(client, admin, orders["scope_id"], 1)
    revoked = await client.post(
        f"{ROOT}/share-grants/{manual['grant_id']}/revoke",
        headers=admin,
        json={"expected_version": result.json()["version"]},
    )
    assert revoked.status_code == 204, revoked.text
    assert (await subscribe(client, admin, result.json())).status_code in (404, 409)


@pytest.mark.anyio
async def test_explicit_dream_uses_retained_copy_without_source_access(tmp_path):
    from tests.e2e.dream_server import dream_result
    from tests.e2e.test_organization import dream_server

    async with dream_server(tmp_path, worker="processor", family="skill") as (client, model):
        admin, personal = await _bootstrap_admin(client, _headers(ADMIN_AUTHORIZATION_VALUE))
        author, member = await _join_organization(client, admin)
        project = await _create_entity(client, admin)
        scope = project["scope_id"]
        for role in ("scope.contributor", "scope.reviewer"):
            assert (await _grant(client, admin, scope, member["account_id"], role)).status_code == 201
        grant = await offer(client, admin, await create_share(client, admin, personal), project)
        subscribed = await subscribe(client, admin, grant)
        assert subscribed.status_code == 200, subscribed.text
        original = await write(client, admin, personal, "Reuse the original key")
        (copy,) = await copies(client, author, scope, 1)
        key = copy["artifact_id"]
        receipt = await client.get(f"{ROOT}/deliveries/{scope}/{key}/1", headers=author)
        assert receipt.status_code == 200, receipt.text
        assert not receipt.json().get("source_scope_id")
        hits = await client.post(
            f"/v1/scopes/{scope}/artifacts/experience/search", headers=author, json={"query": "original key"}
        )
        assert hits.status_code == 200 and hits.json()["results"], hits.text
        assert personal not in hits.text
        await revise(client, admin, f"/v1/scopes/{personal}/artifacts/experience/{original}", "Updated instructions")

        async def local_head():
            return (await client.get(f"/v1/scopes/{scope}/artifacts/experience/{key}", headers=author)).json()

        updated = await wait_for(local_head, lambda item: item["revision"] == 2, seconds=10)
        assert updated["content"]["lesson"] == "Updated instructions"
        # Review the original evidence after both synchronization and opt-out.
        assert (await subscribe(client, admin, subscribed.json(), False)).status_code == 200
        path = f"/v1/scopes/{scope}/dream"
        listed = await client.get(path, headers=author)
        assert listed.status_code == 200, listed.text
        assert not listed.json()["runs"]
        local = await write(client, author, scope, "Check the prior result")
        request = {
            "operation": "derive_skill",
            "idempotency_key": "incident",
            "sources": [],
            "artifacts": [{"family": "experience", "artifact_id": item, "revision": 1} for item in (key, local)],
        }
        created = await client.post(path, headers=author, json=request)
        assert created.status_code == 202, created.text
        run = await dream_result(client, scope, author, created.json()["run_id"])
        assert run["status"] == "succeeded" and run["candidate"], run
        (inputs,) = model.skill_inputs
        assert any("Reuse the original key" in item["text"] and not item["root_group_ids"] for item in inputs), inputs
        assert any("Check the prior result" in item["text"] for item in inputs)
        replay = await client.post(path, headers=author, json=request)
        assert replay.json()["run_id"] == run["run_id"]
        skills = f"/v1/scopes/{scope}/artifacts/skill"
        assert not (await client.get(skills, headers=author)).json()["items"]
        candidate = run["candidate"]
        decision = {
            "scope_id": scope,
            "candidate_id": candidate["candidate_id"],
            "expected_version": candidate["version"],
        }
        approved = await client.post(
            "/v1/candidates/approve",
            headers=await _personal_token(client, author, "review", scopes=(scope,)),
            json=decision,
        )
        assert approved.status_code == 200, approved.text
        assert len((await client.get(skills, headers=author)).json()["items"]) == 1


@pytest.mark.anyio
async def test_new_sources_need_read_admin_and_confirmation_and_start_at_current_head(client):
    operator = _headers("admin")
    admin, personal = await _bootstrap_admin(client, operator)
    (member,) = (await client.get("/v1/my/orgs", headers=admin)).json()
    source = await client.post(
        "/v1/scopes", headers=operator, json={"title": "Lab", "summary": "Benchmarks", "idempotency_key": "lab"}
    )
    assert source.status_code == 201, source.text
    scope = source.json()["scope_id"]
    assert (await _grant(client, operator, scope, member["account_id"], "scope.admin")).status_code == 201
    project = await _create_entity(client, admin)
    share = await create_share(client, admin, personal)
    grant = await offer(client, admin, share, project)
    assert (await subscribe(client, admin, grant)).status_code == 200
    url = f"{ROOT}/shares/{share['share_id']}/entries"
    replacement = {
        "entries": [*share["entries"], {"source_scope_id": scope, "family": "experience"}],
        "expected_version": 2,
        "confirmed_grant_ids": [grant["grant_id"]],
    }
    assert (await client.put(url, headers=admin, json=replacement)).status_code == 403
    contributor = await _grant(client, operator, scope, member["account_id"], "scope.contributor")
    assert contributor.status_code == 201
    await write(client, admin, scope, "Not shared yet")
    assert (await client.put(url, headers=admin, json={**replacement, "confirmed_grant_ids": []})).status_code == 409
    saved = await client.put(url, headers=admin, json=replacement)
    assert saved.status_code == 200, saved.text
    assert (await client.put(url, headers=admin, json=replacement)).status_code == 409
    target = project["scope_id"]
    await write(client, admin, scope, "Shared update")
    (copy,) = await copies(client, admin, target, 1)
    local = await client.get(f"/v1/scopes/{target}/artifacts/experience/{copy['artifact_id']}", headers=admin)
    assert local.json()["content"]["lesson"] == "Shared update"
    assert (await _revoke(client, operator, contributor.json())).status_code == 200
    inbox = await client.get(f"{ROOT}/share-inbox/project/{project['project_id']}", headers=admin)
    assert inbox.json()["grants"][0]["source_status"] == "partial"
    assert scope not in inbox.text and personal not in inbox.text
    await write(client, admin, personal, "Uninterrupted source")
    await copies(client, admin, target, 2)
    restored = await _grant(client, operator, scope, member["account_id"], "scope.contributor", key="restored")
    assert restored.status_code == 201
    result = await client.put(
        url, headers=admin, json={**replacement, "entries": share["entries"], "expected_version": 3}
    )
    assert result.status_code == 200
    await write(client, admin, scope, "No longer shared")
    await write(client, admin, personal, "Still shared")
    await copies(client, admin, target, 3)
    listing = (await client.get(f"{ROOT}/shares", headers=admin)).json()["items"]
    assert listing == [result.json()]

    # The same member can now contribute two disjoint sets of work.
    other = await _create_entity(client, admin, name="Lab")
    lab = await create_share(client, admin, scope, "Lab only")
    invitation = await offer(client, admin, lab, other)
    assert (await subscribe(client, admin, invitation)).status_code == 200
    await write(client, admin, scope, "Lab only")
    await write(client, admin, personal, "Personal only")
    (lab_copy,) = await copies(client, admin, other["scope_id"], 1)
    lab_receipt = await client.get(f"{ROOT}/deliveries/{other['scope_id']}/{lab_copy['artifact_id']}/1", headers=admin)
    assert lab_receipt.json()["source_scope_id"] == scope
    for row in await copies(client, admin, target, 4):
        receipt = await client.get(f"{ROOT}/deliveries/{target}/{row['artifact_id']}/1", headers=admin)
        assert receipt.json()["source_scope_id"] != scope or row["artifact_id"] == copy["artifact_id"]


@pytest.mark.anyio
async def test_leave_and_rejoin_team_does_not_restore_old_consent(client):
    admin, _ = await _bootstrap_admin(client, _headers("admin"))
    user, member = await _join_organization(client, admin)
    personal = (await client.get("/v1/my/org-session", headers=user)).json()["personal_scope_id"]
    team = await _create_entity(client, admin, "teams", "Platform")
    other = await _create_entity(client, admin, "teams", "Other")
    target = team["scope_id"]
    (owner,) = (await client.get("/v1/my/orgs", headers=admin)).json()

    async def assign(who, entity):
        result = await client.put(
            f"{ROOT}/members/{who['id']}/team", headers=admin, json={"team_id": entity["team_id"]}
        )
        assert result.status_code == 204, result.text

    await assign(owner, team)
    await assign(member, team)
    for who, role in ((owner, "scope.admin"), (owner, "scope.viewer"), (member, "scope.viewer")):
        result = await _grant(client, admin, target, who["account_id"], role)
        assert result.status_code == 201, result.text
    share = await create_share(client, user, personal)
    grant = await offer(client, user, share, team)
    inbox = f"{ROOT}/share-inbox/team/{team['team_id']}"
    assert (await client.get(inbox, headers=user)).status_code == 403
    assert personal not in (await client.get(inbox, headers=admin)).text
    assert (await subscribe(client, admin, grant)).status_code == 200
    await write(client, user, personal, "Before departure")
    await copies(client, admin, target, 1)
    await assign(member, other)
    await assign(member, team)
    assert (await _grant(client, admin, target, member["account_id"], key="rejoin")).status_code == 201
    await write(client, user, personal, "After rejoining")

    async def status():
        return (await client.get(inbox, headers=admin)).json()["grants"][0]

    expired = await wait_for(status, lambda grant: grant["subscription"] == "expired", seconds=10)
    assert (await subscribe(client, admin, expired)).status_code == 403
    await copies(client, admin, target, 1)


@pytest.mark.anyio
async def test_service_grant_loss_and_revocation_while_offline_survive_restart(tmp_path):
    from tests.e2e.test_organization import _bindings

    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'resume.sqlite'}"),
        access=AccessControlConfig(mode="enforced", background_principal_id="processor"),
    )
    await _seed_organization_admin(settings)
    accounts = Accounts()
    async with _replica(settings, accounts) as client:
        admin, personal = await _bootstrap_admin(client, _headers("admin"))
        destinations = [await _create_entity(client, admin, name=n) for n in ("Active", "Revoked", "Paused")]
        share = await create_share(client, admin, personal)
        subscriptions = []
        for version, project in enumerate(destinations, 1):
            grant = await offer(client, admin, share, project, version)
            result = await subscribe(client, admin, grant)
            assert result.status_code == 200, result.text
            subscriptions.append(result.json())
        active, revoked, paused = [project["scope_id"] for project in destinations]
        await write(client, admin, personal, "Retain this")
        for target in (active, revoked, paused):
            await copies(client, admin, target, 1)
        grants = (await _bindings(client, admin, paused)).json()["items"]
        worker = next(item for item in grants if item["subject"]["id"] == "processor")
        assert (await _revoke(client, admin, worker)).status_code == 200

    offline = settings.model_copy(update={"access": AccessControlConfig(mode="enforced")})
    async with _replica(offline, accounts) as client:
        await write(client, admin, personal, "Offline update")
        old = subscriptions[1]
        assert (
            await client.post(
                f"{ROOT}/share-grants/{old['grant_id']}/revoke",
                headers=admin,
                json={"expected_version": old["version"]},
            )
        ).status_code == 204
    async with _replica(settings, accounts) as client, _replica(settings, accounts) as peer:
        await copies(peer, admin, active, 2)
        await write(client, admin, personal, "Worker restored")
        await copies(peer, admin, active, 3)
        await copies(peer, admin, revoked, 1)
        await copies(peer, admin, paused, 1)
        restored = await client.post(
            "/v1/access/bindings/create",
            headers=admin,
            json={
                "subject": worker["subject"],
                "resource": {"type": "scope", "scope_id": paused},
                "role": "scope.contributor",
                "idempotency_key": "resume-pull",
            },
        )
        assert restored.status_code == 201, restored.text
        await copies(peer, admin, paused, 3)
        await copies(peer, admin, revoked, 1)


@pytest.mark.anyio
async def test_ordinary_publication_does_not_confer_dream_use(tmp_path):
    from tests.e2e.dream_server import dream_result
    from tests.e2e.plugin_server import create_scope
    from tests.e2e.test_organization import dream_server

    async with dream_server(tmp_path, worker="processor", family="skill") as (client, model):
        actor = _headers(ADMIN_AUTHORIZATION_VALUE)
        source = await create_scope(client, "Origin")
        target = await create_scope(client, "Destination")
        original = await write(client, actor, source, "Not for derivation")
        result = await client.post(
            "/v1/artifact-publications",
            json={
                "source": {
                    "scope_id": source,
                    "artifact": {"family": "experience", "artifact_id": original, "revision": 1},
                },
                "target_scope_id": target,
                "idempotency_key": "ordinary",
            },
        )
        assert result.status_code == 201, result.text
        copy = result.json()["target"]["artifact"]
        request = {"operation": "derive_skill", "artifacts": [copy], "sources": [], "idempotency_key": "legacy"}
        accepted = await client.post(f"/v1/scopes/{target}/dream", json=request)
        assert accepted.status_code == 202, accepted.text
        run = await dream_result(client, target, actor, accepted.json()["run_id"])
        assert run["candidate"] is None and run["status"] == "succeeded", run
        assert model.skill_inputs == [[]]


@pytest.mark.anyio
async def test_renewal_activates_only_eligible_pending_projects_from_current_heads(client):
    operator = _headers("admin")
    admin, personal = await _bootstrap_admin(client, operator)
    (member,) = (await client.get("/v1/my/orgs", headers=admin)).json()
    lab = await client.post(
        "/v1/scopes", headers=operator, json={"title": "Lab", "summary": "Benchmarks", "idempotency_key": "lab"}
    )
    scope = lab.json()["scope_id"]
    assert (await _grant(client, operator, scope, member["account_id"], "scope.admin")).status_code == 201
    read = await _grant(client, operator, scope, member["account_id"], "scope.contributor")
    share = await create_share(client, admin, personal)
    url = f"{ROOT}/shares/{share['share_id']}/entries"
    entries = [*share["entries"], {"source_scope_id": scope, "family": "experience"}]
    expanded = await client.put(
        url, headers=admin, json={"entries": entries, "expected_version": 1, "confirmed_grant_ids": []}
    )
    assert expanded.status_code == 200, expanded.text
    projects = [
        await _create_entity(client, admin, name=name) for name in ("Active", "Waiting", "Stopped", "Unmatched")
    ]
    grants = [await offer(client, admin, share, project, version) for version, project in enumerate(projects, 2)]
    assert (await subscribe(client, admin, grants[0])).status_code == 200
    assert (await subscribe(client, admin, grants[2], False)).status_code == 200
    assert (await _revoke(client, operator, read.json())).status_code == 200
    for grant in grants[1:3]:
        rule = {
            "recipient": grant["recipient"],
            "provider_id": member["id"],
            "family": "experience",
            "enabled": True,
            "expected_version": 0,
        }
        assert (await client.put(f"{ROOT}/auto-subscriptions", headers=admin, json=rule)).status_code == 200
    assert (
        await _grant(client, operator, scope, member["account_id"], "scope.contributor", key="again")
    ).status_code == 201
    inbox = f"{ROOT}/share-inbox/project/{projects[1]['project_id']}"
    waiting = (await client.get(inbox, headers=admin)).json()["grants"][0]
    assert waiting["subscription"] == "pending" and waiting["source_status"] == "partial"
    await write(client, admin, personal, "Already active")
    await write(client, admin, scope, "During lapse")
    data = {
        "entries": entries,
        "expected_version": 6,
        "confirmed_grant_ids": [g["grant_id"] for g in grants],
        "renew_source_scope_ids": [scope],
    }
    renewed = await client.put(url, headers=admin, json=data)
    assert renewed.status_code == 200, renewed.text
    states = {g["grant_id"]: g["subscription"] for g in renewed.json()["grants"]}
    assert [states[g["grant_id"]] for g in grants] == ["manual", "automatic", "stopped", "pending"]
    activated = (await client.get(inbox, headers=admin)).json()["grants"][0]
    assert activated["subscription"] == "automatic" and activated["source_status"] == "available"
    await write(client, admin, personal, "New personal")
    await write(client, admin, scope, "New lab")
    await copies(client, admin, projects[0]["scope_id"], 3)
    target = projects[1]["scope_id"]
    rows = await copies(client, admin, target, 2)
    lessons = {
        (await client.get(f"/v1/scopes/{target}/artifacts/experience/{row['artifact_id']}", headers=admin)).json()[
            "content"
        ]["lesson"]
        for row in rows
    }
    assert lessons == {"New personal", "New lab"}


@pytest.mark.anyio
async def test_lapsed_source_role_cannot_activate_a_pending_invitation(client):

    operator = _headers("admin")
    admin, _ = await _bootstrap_admin(client, operator)
    (member,) = (await client.get("/v1/my/orgs", headers=admin)).json()
    source = await client.post(
        "/v1/scopes", headers=operator, json={"title": "Lab", "summary": "Benchmarks", "idempotency_key": "lab"}
    )
    scope = source.json()["scope_id"]
    assert (await _grant(client, operator, scope, member["account_id"], "scope.admin")).status_code == 201
    viewer = await _grant(client, operator, scope, member["account_id"])
    target = await _create_entity(client, admin)
    share = await create_share(client, admin, scope)
    grant = await offer(client, admin, share, target)
    assert (await _revoke(client, operator, viewer.json())).status_code == 200
    assert (await _grant(client, operator, scope, member["account_id"], key="restored")).status_code == 201
    assert (await subscribe(client, admin, grant)).status_code == 403
    rule = {
        "recipient": grant["recipient"],
        "provider_id": member["id"],
        "family": "experience",
        "enabled": True,
        "expected_version": 0,
    }
    assert (await client.put(f"{ROOT}/auto-subscriptions", headers=admin, json=rule)).status_code == 200
    inbox = await client.get(f"{ROOT}/share-inbox/project/{target['project_id']}", headers=admin)
    assert inbox.json()["grants"] == [{**grant, "source_status": "paused"}]


@pytest.mark.anyio
async def test_continuous_project_access(client):
    admin, _ = await _bootstrap_admin(client, _headers("admin"))
    member, data = await _join_organization(client, admin)
    personal = (await client.get("/v1/my/org-session", headers=member)).json()["personal_scope_id"]
    dest = await _create_entity(client, admin)
    target = dest["scope_id"]
    viewer = await _grant(client, admin, target, data["account_id"])
    assert viewer.status_code == 201
    share = await create_share(client, member, personal)
    grant = await offer(client, member, share, dest)
    result = await subscribe(client, admin, grant)
    assert result.status_code == 200
    await write(client, member, personal, "first")
    await copies(client, admin, target, 1)
    contributor = await _grant(client, admin, target, data["account_id"], "scope.contributor")
    assert contributor.status_code == 201
    assert (await _revoke(client, admin, viewer.json())).status_code == 200
    assert (await client.get(f"/v1/scopes/{target}", headers=member)).status_code == 200
    await write(client, member, personal, "second")

    async def state():
        response = await client.get(f"{ROOT}/share-inbox/project/{dest['project_id']}", headers=admin)
        assert response.status_code == 200, response.text
        status = response.json()["grants"][0]["subscription"]
        count = len((await client.get(f"/v1/scopes/{target}/artifacts/experience", headers=admin)).json()["items"])
        return status, count

    observed = await wait_for(state, lambda x: x[0] == "expired" or x[1] == 2, seconds=8)
    assert observed == ("manual", 2)


@pytest.mark.anyio
async def test_manual_stop_on_same_share(client):
    admin, personal = await _bootstrap_admin(client, _headers("admin"))
    member = (await client.get("/v1/my/orgs", headers=admin)).json()[0]
    dest = await _create_entity(client, admin)
    rule = {
        "recipient": {"kind": "project", "id": dest["project_id"]},
        "provider_id": member["id"],
        "family": "experience",
        "enabled": True,
        "expected_version": 0,
    }
    assert (await client.put(f"{ROOT}/auto-subscriptions", headers=admin, json=rule)).status_code == 200
    share = await create_share(client, admin, personal)
    grant = await offer(client, admin, share, dest)
    stopped = await subscribe(client, admin, grant, False)
    assert stopped.json()["subscription"] == "stopped"
    assert (
        await client.post(
            f"{ROOT}/share-grants/{grant['grant_id']}/revoke",
            headers=admin,
            json={"expected_version": stopped.json()["version"]},
        )
    ).status_code == 204
    again = await offer(client, admin, share, dest, version=3)
    assert again["subscription"] == "stopped"
    assert (await subscribe(client, admin, stopped.json())).status_code == 409
    await write(client, admin, personal, "While stopped")
    assert (await subscribe(client, admin, again)).status_code == 200
    await write(client, admin, personal, "After manual restart")
    (row,) = await copies(client, admin, dest["scope_id"], 1)
    local = await client.get(f"/v1/scopes/{dest['scope_id']}/artifacts/experience/{row['artifact_id']}", headers=admin)
    assert local.json()["content"]["lesson"] == "After manual restart"


@pytest.mark.anyio
async def test_reauthorize_only_source_without_backfill(client):
    operator = _headers("admin")
    admin, _ = await _bootstrap_admin(client, operator)
    (member,) = (await client.get("/v1/my/orgs", headers=admin)).json()
    scope = (
        await client.post(
            "/v1/scopes", headers=operator, json={"title": "Lab", "summary": "Benchmarks", "idempotency_key": "lab"}
        )
    ).json()["scope_id"]
    assert (await _grant(client, operator, scope, member["account_id"], "scope.admin")).status_code == 201
    read = await _grant(client, operator, scope, member["account_id"], "scope.contributor")
    dest = await _create_entity(client, admin)
    share = await create_share(client, admin, scope)
    grant = await offer(client, admin, share, dest)
    assert (await subscribe(client, admin, grant)).status_code == 200
    await write(client, admin, scope, "first")
    await copies(client, admin, dest["scope_id"], 1)
    assert (await _revoke(client, operator, read.json())).status_code == 200
    assert (
        await _grant(client, operator, scope, member["account_id"], "scope.contributor", key="again")
    ).status_code == 201
    await write(client, admin, scope, "during lapse")
    url = f"{ROOT}/shares/{share['share_id']}/entries"
    current = (await client.get(f"{ROOT}/shares", headers=admin)).json()["items"][0]
    assert current["inactive_source_scope_ids"] == [scope]
    inbox = f"{ROOT}/share-inbox/project/{dest['project_id']}"
    status = await client.get(inbox, headers=admin)
    assert status.json()["grants"][0]["source_status"] == "paused" and scope not in status.text
    unchanged = await client.put(
        url, headers=admin, json={"entries": share["entries"], "expected_version": 2, "confirmed_grant_ids": []}
    )
    assert unchanged.json() == current
    data = {
        "entries": share["entries"],
        "expected_version": 2,
        "confirmed_grant_ids": [grant["grant_id"]],
        "renew_source_scope_ids": [scope],
    }
    assert (await client.put(url, headers=admin, json={**data, "confirmed_grant_ids": []})).status_code == 409
    saved = await client.put(url, headers=admin, json=data)
    assert saved.status_code == 200 and saved.json()["version"] == 3
    assert saved.json()["inactive_source_scope_ids"] == []
    assert (await client.put(url, headers=admin, json={**data, "expected_version": 3})).status_code == 409
    await write(client, admin, scope, "after")
    rows = await copies(client, admin, dest["scope_id"], 2)
    lessons = {
        (
            await client.get(f"/v1/scopes/{dest['scope_id']}/artifacts/experience/{row['artifact_id']}", headers=admin)
        ).json()["content"]["lesson"]
        for row in rows
    }
    assert lessons == {"first", "after"}
    cleared = await client.put(
        url, headers=admin, json={"entries": [], "expected_version": 3, "confirmed_grant_ids": []}
    )
    assert cleared.status_code == 200 and cleared.json()["entries"] == []
    assert (await client.get(inbox, headers=admin)).json()["grants"][0]["source_status"] == "paused"
