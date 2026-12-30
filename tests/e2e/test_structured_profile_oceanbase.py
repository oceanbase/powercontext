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


"""Profile v2 through the HTTP boundary and a migrated OceanBase database."""

import asyncio
import os
from contextlib import asynccontextmanager
from typing import cast
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select
from starlette.middleware import Middleware

from powercontext.builtin.artifacts.profile.models import PROFILE_SOURCE_WINDOW_BINDING, ProfileAttributePatch
from powercontext.builtin.authz import AccessControlService, BuiltinAuthorizationProvider, PrincipalRef, ResourceRef
from powercontext.builtin.authz.repository import RelationalAccessRepository
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.tables import PROFILE_POLICIES_TABLE, SOURCE_JOURNAL_HEADS_TABLE
from powercontext.builtin.profile_config import ProfileDefaultPolicy
from powercontext.builtin.records import BaseValueConflictError
from powercontext.builtin.runtime import BuiltinConfig, RuntimeConfig, open_builtin_runtime
from powercontext.builtin.scope import ScopeDraft
from powercontext.server.app import ServerApplication, create_app
from powercontext.server.authentication import StaticBearerAuthenticationProvider
from powercontext.server.factory import create_server_app
from powercontext.server.middleware import AuthenticationMiddleware
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, McpConfig, ServerSettings

_URL = os.environ.get("POWERCONTEXT_TEST_OCEANBASE_URL")
pytestmark = pytest.mark.skipif(
    not _URL, reason="requires a disposable OceanBase database with Server migrations applied"
)
_FIELDS = {"budget": {"type": "integer", "description": "Budget in CNY"}, "channel": "Contact method"}


class _Generator:
    def __init__(self):
        self.output = None
        self.inputs = []

    async def generate(self, value):
        return None

    async def generate_structured(self, value):
        self.inputs.append(value)
        return self.output


def _delta(*, source_id="E1", **updates):
    return {
        "content": None,
        "attribute_updates": updates,
        "remove": [],
        "evidence": {key: [source_id] for key in updates},
    }


@asynccontextmanager
async def _client(generator, *, fields=_FIELDS, enabled=True, lock=True, invalid="block"):
    assert _URL
    policy = ProfileDefaultPolicy.model_validate({
        "enabled": enabled,
        "attributes": fields,
        "lock_on_set": lock,
        "on_invalid_output": invalid,
    })
    token = uuid4().hex
    app = create_server_app(
        settings=ServerSettings(
            database=OceanBaseConfig(url=SecretStr(_URL)),
            runtime=RuntimeConfig(profile_default_policy=policy),
            auth=BearerAuthConfig(enabled=True, token=SecretStr(token)),
            access=AccessControlConfig(mode="enforced"),
            mcp=McpConfig(enabled=False),
        ),
        profile_generator=generator,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test/v1/",
            headers={"Authorization": f"Bearer {token}"},
        ) as client,
    ):
        yield client


async def _request(client, method, path, data=None, *, code=200, revision=None):
    headers = {} if revision is None else {"If-Match": f'"revision:{revision}"'}
    response = await client.request(method, path, json=data, headers=headers)
    assert response.status_code == code, response.text
    if method == "PATCH" and code == 200:
        assert response.headers["ETag"] == f'"revision:{response.json()["revision"]}"'
    return response.json()


async def _subject(client, user, *, content="Budget 300000", target=None, code=201):
    group = (await _request(client, "GET", "scopes/default"))["scope_id"]
    body = {"subject_key": user, "content": content}
    if target:
        body["subject_scope_id"] = target
    return await _request(client, "POST", f"scopes/{group}/subject-sources", body, code=code)


async def _review_policy(client, scope):
    path = f"scopes/{scope}/profile-policy"
    version = (await _request(client, "GET", path))["version"]
    return await _request(
        client,
        "PUT",
        path,
        {"generation_enabled": True, "activation_mode": "review_required", "expected_version": version},
    )


@pytest.mark.parametrize("review", [False, True], ids=["automatic", "review"])
def test_profile_write_audit_uses_one_database_connection(review):
    async def run():
        # Sharing one pool slot makes a second writer fail even on OceanBase.
        assert _URL
        config = BuiltinConfig(
            database=OceanBaseConfig(url=SecretStr(_URL), pool_size=1, max_overflow=0, pool_timeout=1),
            runtime=RuntimeConfig(
                profile_default_policy=ProfileDefaultPolicy(enabled=True), artifact_processing_families=()
            ),
        )
        model = _Generator()
        model.output = _delta(communication_preference="phone")
        async with open_builtin_runtime(config, profile_generator=model) as runtime:
            assert runtime.subject_sources is not None and runtime.owner_write_database is not None
            assert runtime.scopes is not None and runtime.profiles is not None
            user = uuid4().hex
            group = await runtime.scopes.create(ScopeDraft(title="Profile", summary="Audit", idempotency_key=user))
            scope, _ = await runtime.subject_sources.create(group.scope_id, user, "Call me")
            if review:
                policy = await runtime.profiles.get_policy(scope)
                await runtime.profiles.put_policy(
                    scope, generation_enabled=True, activation_mode="review_required", expected_version=policy.version
                )
            actor = PrincipalRef(type="user", id=user)
            repository = RelationalAccessRepository(runtime.owner_write_database)
            access = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
                static_scope_principal=actor,
            )
            token = uuid4().hex
            provider = StaticBearerAuthenticationProvider(token, actor)
            app = create_app(
                application=cast(ServerApplication, runtime),
                access_control=access,
                authentication_provider=provider,
                middleware=(Middleware(AuthenticationMiddleware, provider=provider),),
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test/v1/",
                headers={"Authorization": f"Bearer {token}"},
            ) as client:
                path = f"scopes/{scope}/profile/attributes"
                first = await _request(client, "PATCH", path, {"set": {"budget": 1}})
                second = await _request(client, "PATCH", path, {"set": {"budget": 2}})
                assert (first["revision"], second["revision"]) == (1, 2)
                result = await _request(client, "POST", "profile/flush", {"scope_id": scope})
                assert result["status"] == ("review_pending" if review else "updated")
            audit = await repository.list_audit(resource=ResourceRef.scope(scope))
            allowed = {(event.operation, event.action.value) for event in audit if event.allowed}
            assert ("patch_profile_attributes", "scope.contribute") in allowed
            assert ("patch_profile_attributes", "artifact.write") in allowed
            assert ("flush_profile", "artifact.write") in allowed

    asyncio.run(run())


def test_denied_patch_keeps_the_decision_audit_after_rollback():
    async def run():
        async with _client(_Generator()) as client:
            scope = (await _subject(client, uuid4().hex))["subject_scope_id"]
            resource = {"type": "scope", "scope_id": scope}
            bindings = await _request(
                client, "POST", "access/bindings/list", {"management_resource": resource, "role": "scope.contributor"}
            )
            assert bindings["items"]
            for binding in bindings["items"]:
                await _request(
                    client,
                    "POST",
                    "access/bindings/revoke",
                    {
                        "binding_id": binding["binding_id"],
                        "expected_version": binding["version"],
                        "idempotency_key": uuid4().hex,
                    },
                )
            await _request(client, "PATCH", f"scopes/{scope}/profile/attributes", {"set": {"budget": 1}}, code=403)
            audit = await _request(client, "POST", "access/audit/list", {"resource": resource})
            assert any(
                event["operation"] == "patch_profile_attributes"
                and event["action"] == "scope.contribute"
                and not event["allowed"]
                for event in audit["items"]
            )
            page = await _request(client, "GET", f"scopes/{scope}/artifacts/profile")
            assert not page["items"]

    asyncio.run(run())


def test_subject_capture_waiting_for_processing_leaves_the_policy_available_to_the_worker():
    async def run():
        assert _URL
        config = BuiltinConfig(
            database=OceanBaseConfig(url=SecretStr(_URL)),
            runtime=RuntimeConfig(
                profile_default_policy=ProfileDefaultPolicy(enabled=True, lock_on_set=False),
                artifact_processing_families=(),
            ),
        )
        async with open_builtin_runtime(config, profile_generator=_Generator()) as runtime:
            database = runtime.owner_write_database
            assert database is not None and runtime.subject_sources is not None
            assert runtime.scopes is not None and runtime.profiles is not None
            user = uuid4().hex
            group = await runtime.scopes.create(ScopeDraft(title="Profile", summary="Capture", idempotency_key=user))
            scope, _ = await runtime.subject_sources.create(group.scope_id, user, "First")
            heads = SOURCE_JOURNAL_HEADS_TABLE.c
            journal = select(heads.position).where(heads.scope_id == scope).with_for_update(skip_locked=True)
            policies = PROFILE_POLICIES_TABLE.c
            policy = select(policies.version).where(policies.scope_id == scope).with_for_update(skip_locked=True)
            intents = ArtifactProcessingIntentRepository()
            # A mismatched subject cannot consume either journal position or schedule work.
            with pytest.raises(BaseValueConflictError):
                await runtime.subject_sources.create(group.scope_id, uuid4().hex, "Wrong", subject_scope_id=scope)
            async with asyncio.timeout(15), asyncio.TaskGroup() as tasks, database.transaction() as worker:
                intent = await intents.load(worker, scope, PROFILE_SOURCE_WINDOW_BINDING, for_update=True)
                assert intent is not None and intent.dirty_generation == 1
                capture = tasks.create_task(runtime.subject_sources.create(group.scope_id, user, "Second"))
                # Wait for ingestion to hold the journal while the worker owns the intent.
                while True:
                    async with database.transaction() as probe:
                        if await probe.scalar(journal) is None:
                            break
                assert await worker.scalar(policy) == 1
                patch = ProfileAttributePatch(set={"language": "English"})
                edit = tasks.create_task(runtime.profiles.patch_attributes(scope, patch, caller=user))
            target, (origin, subject) = capture.result()
            assert target == scope and origin.source_id == subject.source_id
            assert origin.position == subject.position == 2
            assert edit.result().content.attribute_details["language"].evidence_after == subject.position
            async with database.transaction() as connection:
                updated = await intents.load(connection, scope, PROFILE_SOURCE_WINDOW_BINDING)
                assert updated is not None and updated.dirty_generation == intent.dirty_generation + 1

    asyncio.run(run())


def test_concurrent_patches_replay_existing_revisions_and_merge_disjoint_edits():
    async def run():
        async with _client(_Generator()) as client:
            scope = (await _subject(client, uuid4().hex))["subject_scope_id"]
            path = f"scopes/{scope}/profile/attributes"
            await _request(client, "PATCH", path, {"set": {"budget": 120000}})
            edit = {"set": {"budget": 150000}, "idempotency_key": "same-edit"}
            left, right = await asyncio.gather(*(_request(client, "PATCH", path, edit) for _ in range(2)))
            assert left == right and left["revision"] == 2
            edits = await asyncio.gather(
                _request(client, "PATCH", path, {"set": {"channel": "sms"}}),
                _request(client, "PATCH", path, {"set": {"tier": "gold"}}),
            )
            assert sorted(item["revision"] for item in edits) == [3, 4]
            latest = await _request(client, "GET", f"scopes/{scope}/artifacts/profile/profile")
            assert latest["content"]["attributes"] == {"budget": 150000, "channel": "sms", "tier": "gold"}
            assert await _request(client, "PATCH", path, edit) == left

    asyncio.run(run())


def test_assignment_commit_replay_and_evidence_boundary():
    async def run():
        model = _Generator()
        user = uuid4().hex
        async with _client(model) as client:
            scope = (await _subject(client, user))["subject_scope_id"]
            await _subject(client, uuid4().hex, target=scope, code=409)
            path = f"scopes/{scope}/profile/attributes"
            first = {"set": {"budget": 400000, "tier": "gold"}, "idempotency_key": "first"}
            results = await asyncio.gather(*(_request(client, "PATCH", path, first) for _ in range(2)))
            assert results[0] == results[1]
            assert results[0]["revision"] == 1 and results[0]["content"]["content"] == ""
            detail = results[0]["content"]["attribute_details"]["budget"]
            assert detail["origin"] == "external" and detail["locked"]
            await _request(client, "PATCH", path, {"set": {"budget": True}}, code=422)
            await _request(client, "PATCH", path, {"set": {"budget": 1}, "lock": ["missing"]}, code=409)
            await _request(client, "PATCH", path, {**first, "set": {"budget": 200000}}, code=409)
            unlocked = await _request(client, "PATCH", path, {"unlock": ["budget"]}, revision=1)
            assert unlocked["content"]["attribute_details"]["budget"]["sources"] == detail["sources"]
            await _request(client, "PATCH", path, {"lock": ["budget"]}, revision=1, code=412)
            assert not model.inputs
            await _subject(client, user, content="Call me")
            assert (await _request(client, "PATCH", path, {"unlock": ["budget"]}))["revision"] == 2
            model.output = _delta(channel="phone", source_id="E2")
            data = {"scope_id": scope}
            flush = await _request(client, "POST", "profile/flush", data)
            assert flush["processed_source_count"] == 2
            assert list(model.inputs[-1].eligible_evidence["budget"]) == ["E2"]
            assert "400000" not in model.inputs[-1].model_dump_json()
            current = await _request(client, "GET", f"scopes/{scope}/artifacts/profile/profile")
            assert current["content"]["attributes"] == {"budget": 400000, "channel": "phone", "tier": "gold"}
            withdrawn = await _request(client, "PATCH", path, {"remove": ["channel", "tier"]})
            assert "tier" not in withdrawn["content"]["attributes"]
            assert withdrawn["content"]["attribute_details"]["channel"]["reason"] == "withdrawn"
            assert withdrawn == await _request(client, "PATCH", path, {"remove": ["channel", "tier"]})
        async with _client(model, enabled=False, lock=False) as client:
            assert await _request(client, "PATCH", path, first) == results[0]
            await _request(client, "PATCH", path, {"lock": ["budget"]}, code=409)
            assert (await _request(client, "POST", "profile/flush", data))["status"] == "disabled"

    asyncio.run(run())


def test_stale_rejection_preserves_window_and_correction_preserves_provenance():
    async def run():
        model = _Generator()
        model.output = _delta(budget=30000)
        async with _client(model) as client:
            pair = await _subject(client, uuid4().hex)
            scope = pair["subject_scope_id"]
            await _review_policy(client, scope)
            data = {"scope_id": scope}
            pending = await _request(client, "POST", "profile/flush", data)
            decision = {**data, "candidate_id": pending["candidate_id"], "expected_version": 1}
        async with _client(model, fields={"budget": _FIELDS["budget"]}) as client:
            await _request(client, "POST", "candidates/reject", {**decision, "reason": "Incorrect"}, code=409)
            policy = await _request(client, "GET", f"scopes/{scope}/profile-policy")
            assert policy["pending_candidate_id"] is None
            next_run = await _request(client, "POST", "profile/flush", data)
            assert next_run["previous_cursor"] == 0 and next_run["candidate_id"] != decision["candidate_id"]
            decision["candidate_id"] = next_run["candidate_id"]
            source = pair["sources"][1]
            correction = {
                "attribute_updates": {"budget": 300000},
                "evidence": {"budget": [{"source_type": "content", "source_id": source["source_id"]}]},
            }
            revised = await _request(
                client, "POST", "candidates/revise", {**decision, "proposal": correction, "reason": "Correct amount"}
            )
            assert revised["version"] == 2
            await _request(client, "POST", "candidates/approve", {**decision, "expected_version": 2})
            path = f"scopes/{scope}/artifacts/profile/profile"
            current = await _request(client, "GET", path)
            detail = current["content"]["attribute_details"]["budget"]
            assert detail["origin"] == "manual" and detail["sources"][0]["content_digest"] == source["content_digest"]
            await _request(client, "PUT", path, {"content": {"content": "v1 overwrite"}}, code=409, revision=1)
            correction["attribute_updates"]["budget"] = 320000
            edited = await _request(client, "PUT", path, {"content": correction}, revision=1)
            assert edited["content"]["attributes"]["budget"] == 320000
            assert (await _request(client, "POST", "profile/flush", data))["previous_cursor"] == 1

    asyncio.run(run())


def test_invalid_output_modes_and_initial_selection():
    async def run():
        model = _Generator()
        model.output = "malformed"
        async with _client(model) as client:
            pair = await _subject(client, uuid4().hex)
            scope = pair["subject_scope_id"]
            data = {"scope_id": scope}
            await _request(client, "POST", "profile/flush", data, code=503)
        async with _client(model, invalid="skip") as client:
            result = await _request(client, "POST", "profile/flush", data)
            assert result["status"] == "noop" and (result["previous_cursor"], result["current_cursor"]) == (0, 1)
            await _request(client, "GET", f"scopes/{scope}/artifacts/profile/profile", code=404)
            model.output = _delta(budget=300000)
            await _review_policy(client, scope)
            selected = [{"source_type": "content", "source_id": pair["sources"][1]["source_id"]}]
            for action in ["reject", "approve"]:
                pending = await _request(client, "POST", "profile/flush", {**data, "initial_sources": selected})
                assert pending["current_cursor"] == 1 and pending["status"] == "review_pending"
                request = {**data, "candidate_id": pending["candidate_id"], "expected_version": 1}
                if action == "reject":
                    request["reason"] = "Check again"
                await _request(client, "POST", f"candidates/{action}", request)
                assert (await _request(client, "POST", "profile/flush", data))["current_cursor"] == 1
            await _request(client, "POST", "profile/flush", {**data, "initial_sources": selected}, code=409)

    asyncio.run(run())


def test_locked_patch_supersedes_review_without_losing_unconsumed_evidence():
    async def run():
        model = _Generator()
        user = uuid4().hex
        async with _client(model, lock=False) as client:
            scope = (await _subject(client, user))["subject_scope_id"]
            path = f"scopes/{scope}/profile/attributes"
            original = await _request(client, "PATCH", path, {"set": {"budget": 300000}})
            assert not original["content"]["attribute_details"]["budget"]["locked"]
            await _review_policy(client, scope)
            await _subject(client, user, content="400000, by phone")
            model.output = {
                "content": None,
                "attribute_updates": {"budget": 400000, "channel": "phone"},
                "remove": [],
                "evidence": {"budget": ["E2"], "channel": ["E2"]},
            }
            data = {"scope_id": scope}
            pending = await _request(client, "POST", "profile/flush", data)
            assert pending["status"] == "review_pending"
            locked = await _request(client, "PATCH", path, {"lock": ["budget"]}, revision=1)
            assert locked["revision"] == 2 and locked["content"]["attributes"]["budget"] == 300000
            await _request(
                client,
                "POST",
                "candidates/approve",
                {**data, "candidate_id": pending["candidate_id"], "expected_version": 1},
                code=409,
            )
            model.output = _delta(channel="phone", source_id="E2")
            retry = await _request(client, "POST", "profile/flush", data)
            assert "budget" not in model.inputs[-1].fields
            assert retry["previous_cursor"] == 0 and retry["candidate_id"] != pending["candidate_id"]
            await _request(
                client,
                "POST",
                "candidates/approve",
                {**data, "candidate_id": retry["candidate_id"], "expected_version": 1},
            )
            head = await _request(client, "GET", f"scopes/{scope}/artifacts/profile/profile")
            assert head["content"]["attributes"] == {"channel": "phone", "budget": 300000}

    asyncio.run(run())
