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
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryCandidate,
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
)
from powercontext.builtin.artifacts.handoff import HandoffDraft, HandoffGenerationRequest, HandoffStatement
from powercontext.builtin.authz import AccessControlService, PrincipalRef, ResourceRef
from powercontext.builtin.authz.composition import open_builtin_access_control, open_casbin_access_control
from powercontext.builtin.inference import GenerationResult
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime.config import InferenceConfig, RuntimeConfig
from powercontext.client import ForbiddenResponseError, PowerContextClient
from powercontext.http import (
    AccessAction,
    AccessResourceType,
    AcknowledgeHandoffRequest,
    ActivateHandoffRequest,
    CaptureContentSourceRequest,
    CommitHandoffRequest,
    ContinueHandoffRequest,
    CreateAccessBindingRequest,
    CreateArtifactRequest,
    CreateScopeRequest,
    CreateSourceRequest,
    FinalizeHandoffRequest,
    HandoffSelection,
    ListAccessBindingsRequest,
    ListAccessResourcesRequest,
    ListArtifactsRequest,
    ListMemoryEntriesRequest,
    QueryArtifactTagsRequest,
    ReplaceArtifactRequest,
    ReplaceArtifactTagsRequest,
    RevokeAccessBindingRequest,
)
from powercontext.server.authentication import StaticBearerAuthenticationProvider
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    McpConfig,
    MetricsConfig,
    ServerSettings,
)
from tests.e2e.dream_support import atomic_memory_pipeline, memory_source_text
from tests.e2e.server_storage import prepare_server_database

ADMIN = PrincipalRef(type="service", id="admin")
RECEIVER = PrincipalRef(type="user", id="bob")
VIEWER = PrincipalRef(type="user", id="alice")
DEPLOYMENT_ID = "access-control-http-e2e"


class _DeterministicHandoffPipeline:
    async def generate(self, request: HandoffGenerationRequest, /) -> HandoffDraft:
        citations = tuple(item.citation for item in request.evidence)
        return HandoffDraft(
            objective=request.objective,
            state=(HandoffStatement(text="The logical Handoff is ready for its receiver.", citations=citations),),
            disposition="continuable",
            next_action=HandoffStatement(text="Inspect the selected Revision and its evidence.", citations=citations),
        )


class _ContentMemoryPipeline:
    async def generate(self, request: AtomicMemoryExtractionInput, /) -> GenerationResult[AtomicMemoryExtractionOutput]:
        return GenerationResult(
            output=AtomicMemoryExtractionOutput(
                candidates=tuple(
                    AtomicMemoryCandidate(
                        kind="fact",
                        text=text,
                        evidence_ids=(evidence.evidence_id,),
                        description="Extracted fixture fact",
                    )
                    for evidence in request.evidence
                    if (text := memory_source_text(evidence)) is not None
                )
            )
        )


def test_logical_handoff_grant_and_revoke_cross_the_public_server_boundary(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}")
        await asyncio.to_thread(prepare_server_database, ServerSettings(database=database))
        async with open_builtin_access_control(
            database,
            bootstrap_administrators=(ADMIN,),
            deployment_id=DEPLOYMENT_ID,
        ) as access_control:
            async with _client(
                _app(database, access_control, ADMIN, "admin-token"),
                "admin-token",
            ) as admin:
                scope = await admin.create_scope(
                    CreateScopeRequest(
                        title="Access control E2E",
                        summary="Logical Handoff authorization across the public Server boundary.",
                        idempotency_key="access-control-e2e",
                    )
                )
                scope_id = scope.scope_id
                captured = await admin.capture_content_source(
                    CaptureContentSourceRequest(
                        scope_id=scope_id,
                        source_id="handoff-boundary",
                        content="The receiver may read every Revision of one explicitly shared logical Handoff.",
                    )
                )
                activation = await admin.activate_handoff(
                    ActivateHandoffRequest(
                        scope_id=scope_id,
                        boundary_source=captured.source,
                        objective="Transfer one committed logical Handoff.",
                    )
                )
                assert activation.draft is not None
                prepared = await admin.finalize_handoff(
                    FinalizeHandoffRequest(scope_id=scope_id, draft=activation.draft)
                )
                first_committed = await admin.commit_handoff(CommitHandoffRequest(scope_id=scope_id, handoff=prepared))
                resource = {
                    "type": "artifact",
                    "scope_id": scope_id,
                    "identity": {
                        "family": first_committed.reference.family,
                        "artifact_id": first_committed.reference.artifact_id,
                    },
                    "selector": None,
                }
                binding = await admin.create_access_binding(
                    CreateAccessBindingRequest.model_validate({
                        "subject": {
                            "type": RECEIVER.type,
                            "id": RECEIVER.id,
                        },
                        "resource": resource,
                        "role": "handoff.receiver",
                        "idempotency_key": "share-logical-handoff-with-bob",
                    })
                )
                revised_draft = activation.draft.model_copy(
                    update={"objective": "Transfer the next Revision through the existing logical share."}
                )
                revised_prepared = await admin.finalize_handoff(
                    FinalizeHandoffRequest(scope_id=scope_id, draft=revised_draft)
                )
                committed = await admin.commit_handoff(
                    CommitHandoffRequest(scope_id=scope_id, handoff=revised_prepared)
                )
                assert committed.reference.revision == first_committed.reference.revision + 1

            async with _client(
                _app(database, access_control, RECEIVER, "receiver-token"),
                "receiver-token",
            ) as receiver:
                exact = await receiver.continue_handoff(
                    ContinueHandoffRequest(
                        scope_id=scope_id,
                        selection=HandoffSelection.EXACT,
                        revision=first_committed.reference,
                    )
                )
                assert exact.selected_revision == first_committed.reference
                assert exact.content is not None
                assert exact.content.state[0].citations
                assert exact.evidence_checks
                assert all(check.status == "available" for check in exact.evidence_checks)
                receipt = await receiver.acknowledge_handoff(
                    AcknowledgeHandoffRequest.model_validate({
                        "scope_id": scope_id,
                        "source_id": "receiver-acknowledgement",
                        "receiver": RECEIVER.id,
                        "status": "accepted",
                        "selection": "exact",
                        "receiver_checks": {
                            "live_state": "confirmed",
                            "capability": "confirmed",
                            "authorization": "confirmed",
                        },
                        "revision": first_committed.reference,
                    })
                )
                assert receipt.resolution.selected_revision == first_committed.reference

                latest = await receiver.continue_handoff(
                    ContinueHandoffRequest(scope_id=scope_id, selection=HandoffSelection.LATEST)
                )
                assert latest.selected_revision == committed.reference
                assert latest.evidence_checks
                assert all(check.status == "available" for check in latest.evidence_checks)
                later_exact = await receiver.continue_handoff(
                    ContinueHandoffRequest(
                        scope_id=scope_id,
                        selection=HandoffSelection.EXACT,
                        revision=committed.reference,
                    )
                )
                assert later_exact.selected_revision == committed.reference
                assert all(check.status == "available" for check in later_exact.evidence_checks)
                visible = await receiver.list_access_resources(
                    ListAccessResourcesRequest(
                        action=AccessAction.ARTIFACT_READ,
                        resource_type=AccessResourceType.ARTIFACT,
                        family="handoff",
                    )
                )
                assert visible.total == 1
                assert visible.items[0].model_dump(mode="json") == resource

            async with _client(
                _app(database, access_control, ADMIN, "admin-token"),
                "admin-token",
            ) as admin:
                revoked = await admin.revoke_access_binding(
                    RevokeAccessBindingRequest(
                        binding_id=binding.binding_id,
                        expected_version=binding.version,
                        idempotency_key="revoke-receiver-binding",
                    )
                )
                assert revoked.state == "revoked"

            async with _client(
                _app(database, access_control, RECEIVER, "receiver-token"),
                "receiver-token",
            ) as receiver:
                with pytest.raises(ForbiddenResponseError):
                    await receiver.continue_handoff(
                        ContinueHandoffRequest(
                            scope_id=scope_id,
                            selection=HandoffSelection.EXACT,
                            revision=committed.reference,
                        )
                    )
                visible = await receiver.list_access_resources(
                    ListAccessResourcesRequest(
                        action=AccessAction.ARTIFACT_READ,
                        resource_type=AccessResourceType.ARTIFACT,
                        family="handoff",
                    )
                )
                assert visible.total == 0
                assert visible.items == []

    asyncio.run(scenario())


def test_base_source_and_artifact_routes_preserve_access_boundaries(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'base-access-runtime.db'}")
        await asyncio.to_thread(prepare_server_database, ServerSettings(database=database))
        async with open_builtin_access_control(
            database,
            bootstrap_administrators=(ADMIN,),
            deployment_id=DEPLOYMENT_ID,
        ) as access_control:
            async with _client(
                _app(database, access_control, ADMIN, "admin-token"),
                "admin-token",
            ) as admin:
                scope = await admin.create_scope(
                    CreateScopeRequest(
                        title="Base Access API",
                        summary="Exercise Source and Artifact routes through the enforced Access boundary.",
                        idempotency_key="base-access-api-scope",
                    )
                )
                await admin.create_access_binding(
                    CreateAccessBindingRequest.model_validate({
                        "subject": {"type": RECEIVER.type, "id": RECEIVER.id},
                        "resource": {"type": "scope", "scope_id": scope.scope_id},
                        "role": "scope.contributor",
                        "idempotency_key": "base-access-bob-contributor",
                    })
                )

            async with _client(
                _app(database, access_control, RECEIVER, "receiver-token"),
                "receiver-token",
            ) as owner:
                source = await owner.create_source(
                    scope.scope_id,
                    CreateSourceRequest(content={"statement": "An exact viewer cannot enumerate the Scope."}),
                )
                created = await owner.create_artifact(
                    scope.scope_id,
                    CreateArtifactRequest.model_validate({
                        "family": "experience",
                        "content": {
                            "situation": "A new base API was merged into an Access-enabled Server.",
                            "action": "Exercise the API through the public authorization boundary.",
                            "outcome": "The creator retained control of the logical Artifact.",
                            "lesson": "Every new write surface must establish its owner.",
                        },
                    }),
                )
                replaced = await owner.replace_artifact(
                    scope.scope_id,
                    "experience",
                    created.artifact_id,
                    ReplaceArtifactRequest.model_validate({
                        "content": {
                            "situation": "A new base API was merged into an Access-enabled Server.",
                            "action": "Verify the owner can replace the Artifact through the public boundary.",
                            "outcome": "The owner committed revision two.",
                            "lesson": "Creation and later mutation must use the same logical Access identity.",
                        }
                    }),
                    expected_etag='"revision:1"',
                )
                assert replaced.revision == 2
                owner_relation = await access_control.artifact_owner(
                    ResourceRef.artifact(scope.scope_id, family="experience", artifact_id=created.artifact_id)
                )
                assert owner_relation is not None
                assert owner_relation.owner == RECEIVER

                memory = await owner.create_artifact(
                    scope.scope_id,
                    CreateArtifactRequest.model_validate({
                        "family": "atomic-memory",
                        "content": {
                            "kind": "preference",
                            "text": "Use concise answers.",
                            "description": "Explicit fixture memory",
                        },
                    }),
                )
                memory_head = await owner.get_artifact(scope.scope_id, "atomic-memory", memory.artifact_id)
                assert memory_head is not None
                revised_memory = await owner.replace_artifact(
                    scope.scope_id,
                    "atomic-memory",
                    memory.artifact_id,
                    ReplaceArtifactRequest.model_validate({
                        "content": {
                            "kind": "preference",
                            "text": "Use concise Chinese answers.",
                            "description": "Explicit fixture memory",
                        }
                    }),
                    expected_etag='"revision:1"',
                )
                assert revised_memory.revision == 2
                assert revised_memory.content["text"] == "Use concise Chinese answers."
                relation = await access_control.artifact_owner(
                    ResourceRef.artifact(scope.scope_id, family="atomic-memory", artifact_id=memory.artifact_id)
                )
                assert relation is not None
                assert relation.owner == RECEIVER

            async with _client(
                _app(database, access_control, ADMIN, "admin-token"),
                "admin-token",
            ) as admin:
                await admin.create_access_binding(
                    CreateAccessBindingRequest.model_validate({
                        "subject": {"type": VIEWER.type, "id": VIEWER.id},
                        "resource": {
                            "type": "artifact",
                            "scope_id": scope.scope_id,
                            "identity": {"family": "experience", "artifact_id": created.artifact_id},
                            "selector": None,
                        },
                        "role": "artifact.viewer",
                        "idempotency_key": "base-access-alice-viewer",
                    })
                )

            async with _client(
                _app(database, access_control, VIEWER, "viewer-token"),
                "viewer-token",
            ) as viewer:
                head = await viewer.get_artifact(scope.scope_id, "experience", created.artifact_id)
                assert head is not None
                assert head.revision == 2
                assert (
                    await viewer.get_artifact_revision(scope.scope_id, "experience", created.artifact_id, 1)
                ).revision == 1

                with pytest.raises(ForbiddenResponseError):
                    await viewer.list_artifacts(scope.scope_id, "experience", ListArtifactsRequest())
                with pytest.raises(ForbiddenResponseError):
                    await viewer.get_source(scope.scope_id, "content", source.source_id)
                with pytest.raises(ForbiddenResponseError):
                    await viewer.get_artifact(scope.scope_id, "memory", memory.artifact_id)
                with pytest.raises(ForbiddenResponseError):
                    await viewer.replace_artifact(
                        scope.scope_id,
                        "experience",
                        created.artifact_id,
                        ReplaceArtifactRequest.model_validate({
                            "content": {
                                "situation": "An exact viewer attempted a write.",
                                "action": "Reject the replacement before it reaches the Runtime.",
                                "outcome": "The Artifact remained unchanged.",
                                "lesson": "Read grants never imply mutation rights.",
                            }
                        }),
                        expected_etag='"revision:2"',
                    )

    asyncio.run(scenario())


def test_query_parameters_cannot_override_path_authorization(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'query-path-authz.db'}")
        await asyncio.to_thread(prepare_server_database, ServerSettings(database=database))
        async with open_builtin_access_control(
            database,
            bootstrap_administrators=(ADMIN,),
            deployment_id=DEPLOYMENT_ID,
        ) as access_control:
            async with _client(
                _app(database, access_control, ADMIN, "admin-token"),
                "admin-token",
            ) as admin:
                allowed = await admin.create_scope(
                    CreateScopeRequest(
                        title="Allowed Scope",
                        summary="The viewer may read this Scope.",
                        idempotency_key="query-path-allowed",
                    )
                )
                denied = await admin.create_scope(
                    CreateScopeRequest(
                        title="Denied Scope",
                        summary="The viewer must not read this Scope.",
                        idempotency_key="query-path-denied",
                    )
                )
                await admin.create_access_binding(
                    CreateAccessBindingRequest.model_validate({
                        "subject": {"type": VIEWER.type, "id": VIEWER.id},
                        "resource": {"type": "scope", "scope_id": allowed.scope_id},
                        "role": "scope.viewer",
                        "idempotency_key": "query-path-viewer",
                    })
                )

            app = _app(database, access_control, VIEWER, "viewer-token")
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                    headers={"Authorization": "Bearer viewer-token"},
                ) as viewer,
            ):
                denied_requests = (
                    (f"/v1/scopes/{denied.scope_id}/artifacts/experience", {"scope_id": allowed.scope_id}),
                    (
                        f"/v1/scopes/{denied.scope_id}/artifacts/experience/missing/revisions",
                        {"scope_id": allowed.scope_id, "family": "memory", "artifact_id": "allowed"},
                    ),
                    (f"/v1/scopes/{denied.scope_id}/dream", {"scope_id": allowed.scope_id}),
                )
                for path, params in denied_requests:
                    denied_response = await viewer.get(path, params=params)
                    assert denied_response.status_code == 403, path

                strict_requests = (
                    (f"/v1/scopes/{allowed.scope_id}/artifacts/experience", {"scope_id": allowed.scope_id}),
                    (
                        f"/v1/scopes/{allowed.scope_id}/artifacts/experience/missing/revisions",
                        {"family": "memory", "artifact_id": "allowed"},
                    ),
                    (f"/v1/scopes/{allowed.scope_id}/dream", {"scope_id": allowed.scope_id}),
                )
                for path, params in strict_requests:
                    unknown = await viewer.get(path, params=params)
                    assert unknown.status_code == 422, path

                duplicate = await viewer.get(
                    f"/v1/scopes/{allowed.scope_id}/artifacts/experience",
                    params=(("limit", "1"), ("limit", "2")),
                )
                assert duplicate.status_code == 422
                repeated_tags = await viewer.get(
                    f"/v1/scopes/{allowed.scope_id}/artifacts/experience",
                    params=(("tag", "alpha"), ("tag", "beta")),
                )
                assert repeated_tags.status_code == 200

    asyncio.run(scenario())


def test_parallel_requests_that_store_grants_all_succeed(tmp_path: Path) -> None:
    async def scenario() -> None:
        settings = ServerSettings(
            # A busy host can need more than the default 5 s to run all these writes one after another.
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'parallel-access.db'}", busy_timeout_ms=60_000),
            metrics=MetricsConfig(enabled=False),
            mcp=McpConfig(enabled=False),
        )
        await asyncio.to_thread(prepare_server_database, settings)

        async def create_scope(client: httpx.AsyncClient, key: str) -> httpx.Response:
            return await client.post("/v1/scopes", json={"title": key, "summary": key, "idempotency_key": key})

        async def prepare(client: httpx.AsyncClient, scope_id: str) -> httpx.Response:
            return await client.post("/v1/context/prepare", json={"scope_id": scope_id, "query": "release date"})

        async with _transport(create_server_app(settings=settings)) as client:
            older = [(await create_scope(client, f"older-{index}")).json()["scope_id"] for index in range(9)]

        # The static token gets its grants with the first request to an older Scope.
        settings.auth = BearerAuthConfig(enabled=True, token=SecretStr("static-token"))
        settings.access = AccessControlConfig(mode="enforced", deployment_id=DEPLOYMENT_ID)
        async with _transport(create_server_app(settings=settings), "static-token") as client:
            first_requests = await asyncio.gather(
                *(prepare(client, scope_id) for scope_id in older[:8]), *(prepare(client, older[8]) for _ in range(8))
            )
            assert [response.status_code for response in first_requests] == [200] * 16, [r.text for r in first_requests]

            different = await asyncio.gather(*(create_scope(client, f"new-{index}") for index in range(8)))
            assert [response.status_code for response in different] == [201] * 8, [r.text for r in different]

            same = await asyncio.gather(*(create_scope(client, "shared") for _ in range(8)))
            assert [response.status_code for response in same] == [201] * 8, [r.text for r in same]
            assert len({response.json()["scope_id"] for response in same}) == 1

            async def change(operation: str, body: dict[str, object]) -> httpx.Response:
                return await client.post(f"/v1/access/bindings/{operation}", json=body)

            def grant(user: str) -> dict[str, object]:
                return {
                    "subject": {"type": "user", "id": user},
                    "resource": {"type": "scope", "scope_id": older[0]},
                    "role": "scope.viewer",
                    "idempotency_key": user,
                }

            grants = await asyncio.gather(*(change("create", grant(f"viewer-{index}")) for index in range(8)))
            assert [response.status_code for response in grants] == [201] * 8, [r.text for r in grants]
            revisions = {int(response.json()["policy_revision"]) for response in grants}
            assert len(revisions) == 8

            # Identical requests change the policy once, and each of them gets the stored result.
            binding = {"binding_id": grants[0].json()["binding_id"], "expected_version": 1}
            replacement = {"subject": {"type": "user", "id": "successor"}, "reason": None, "expires_at": None}
            requests: list[tuple[str, dict[str, object], int]] = [
                ("create", grant("repeated"), 201),
                ("replace", {**binding, "replacement": replacement, "idempotency_key": "replace"}, 200),
                (
                    "revoke",
                    {"binding_id": grants[1].json()["binding_id"], "expected_version": 1, "idempotency_key": "revoke"},
                    200,
                ),
            ]
            for operation, body, status in requests:
                repeated = await asyncio.gather(*(change(operation, body) for _ in range(8)))
                assert [response.status_code for response in repeated] == [status] * 8, [r.text for r in repeated]
                assert all(response.json() == repeated[0].json() for response in repeated)
            last = await change("create", grant("last"))
            assert int(last.json()["policy_revision"]) == max(revisions) + len(requests) + 1

    asyncio.run(scenario())


def _scheduled_content_memory_worker(spec, assignment):
    from powercontext.builtin.authz.worker import open_worker_security
    from powercontext.builtin.runtime.composition import open_builtin_contexts
    from powercontext.builtin.runtime.family_processing import process_family_invocation

    async def run():
        async with (
            open_builtin_contexts(
                spec.config, candidate_pipeline=atomic_memory_pipeline(_ContentMemoryPipeline())
            ) as contexts,
            open_worker_security(spec.worker_security, contexts.database) as security,
        ):
            return await process_family_invocation(contexts, assignment, config=spec.config, security=security)

    return asyncio.run(run())


@pytest.mark.parametrize("authentication", ["legacy", "identity-one", "identity-two"])
def test_scope_access_does_not_depend_on_server_administrator_count(tmp_path: Path, authentication: str) -> None:
    async def scenario() -> None:
        seed_settings = ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'scope-access.db'}"),
            runtime=RuntimeConfig(artifact_processing_families=()),
            metrics=MetricsConfig(enabled=False),
            mcp=McpConfig(enabled=False),
        )
        seed_app = create_server_app(settings=seed_settings)
        async with _client(seed_app, "unused-seed-token") as seed:
            scope = await seed.create_scope(
                CreateScopeRequest(title="Private Scope", summary="Existing data", idempotency_key="private-scope")
            )
            source = await seed.create_source(scope.scope_id, CreateSourceRequest(content="private evidence"))

        token = "scope-access-test-token"  # noqa: S105 - test credential.
        principal = PrincipalRef(type="service", id="server-token" if authentication == "legacy" else "admin")
        auth = BearerAuthConfig(token=SecretStr(token))
        if authentication != "legacy":
            identities = tmp_path / "identities.json"
            identities.write_text(
                json.dumps({
                    "identities": [
                        {
                            "credential_id": name,
                            "token_digest": hashlib.sha256(
                                (token if name == "admin" else token + "-other").encode()
                            ).hexdigest(),
                            "subject": {"type": "service", "id": name},
                        }
                        for name in (("admin", "other-admin") if authentication == "identity-two" else ("admin",))
                    ]
                })
            )
            identities.chmod(0o600)
            auth = BearerAuthConfig(
                identities_file=identities,
                administrators=("service:admin", "service:other-admin")
                if authentication == "identity-two"
                else ("service:admin",),
            )
        app = create_server_app(
            settings=ServerSettings(
                database=seed_settings.database,
                runtime=seed_settings.runtime,
                metrics=seed_settings.metrics,
                mcp=seed_settings.mcp,
                access=AccessControlConfig(mode="enforced", deployment_id=DEPLOYMENT_ID),
                auth=auth,
            )
        )
        query = ListAccessBindingsRequest.model_validate({
            "management_resource": {"type": "scope", "scope_id": scope.scope_id},
            "subject": {"type": principal.type, "id": principal.id},
        })
        async with _client(app, token) as client:
            assert not (await client.list_access_bindings(query)).items
            if authentication == "legacy":
                assert await client.get_source(scope.scope_id, "content", source.source_id) == source
                assert {binding.role for binding in (await client.list_access_bindings(query)).items} == {
                    "scope.viewer",
                    "scope.contributor",
                    "scope.reviewer",
                    "scope.delegator",
                }
            else:
                with pytest.raises(ForbiddenResponseError):
                    await client.get_source(scope.scope_id, "content", source.source_id)
                assert not (await client.list_access_bindings(query)).items
                await client.create_access_binding(
                    CreateAccessBindingRequest.model_validate({
                        "subject": {"type": principal.type, "id": principal.id},
                        "resource": {"type": "scope", "scope_id": scope.scope_id},
                        "role": "scope.viewer",
                        "idempotency_key": "explicit-scope-viewer",
                    })
                )
                assert await client.get_source(scope.scope_id, "content", source.source_id) == source
                with pytest.raises(ForbiddenResponseError):
                    await client.create_source(scope.scope_id, CreateSourceRequest(content="viewer cannot write"))
                assert {binding.role for binding in (await client.list_access_bindings(query)).items} == {
                    "scope.viewer"
                }

    asyncio.run(scenario())


def test_scheduled_memory_processing_uses_the_static_service_principal_as_owner(tmp_path: Path, monkeypatch) -> None:
    # Only the model adapter is deterministic. Server identity reconstruction,
    # spawned child, transaction hooks and public access checks are real.
    monkeypatch.setattr("powercontext.builtin.runtime.composition.run_family_worker", _scheduled_content_memory_worker)

    async def scenario() -> None:
        token = "scheduled-static-token"  # noqa: S105 - test credential.
        app = create_server_app(
            settings=ServerSettings(
                database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'scheduled-runtime.db'}"),
                runtime=RuntimeConfig(memory_schedule_seconds=0.02, artifact_processing_families=("memory",)),
                inference=InferenceConfig(generation_model="test"),
                access=AccessControlConfig(
                    mode="enforced",
                    deployment_id="scheduled-access-e2e",
                ),
                auth=BearerAuthConfig(token=SecretStr(token)),
                metrics=MetricsConfig(enabled=False),
                mcp=McpConfig(enabled=False),
            ),
        )
        async with _client(app, token) as client:
            scope = await client.create_scope(
                CreateScopeRequest(
                    title="Scheduled Access",
                    summary="Scheduled Memory ownership under enforced Access control.",
                    idempotency_key="scheduled-access",
                )
            )
            await client.capture_content_source(
                CaptureContentSourceRequest(
                    scope_id=scope.scope_id,
                    source_id="scheduled-source",
                    content="The scheduled service owns this extracted Memory entry.",
                )
            )
            entries = None
            for _ in range(1500):
                entries = await client.list_memory_entries(ListMemoryEntriesRequest(scope_id=scope.scope_id))
                if entries.entries:
                    break
                await asyncio.sleep(0.02)
            assert entries is not None
            assert len(entries.entries) == 1

            visible = await client.list_access_resources(
                ListAccessResourcesRequest(
                    action=AccessAction.ARTIFACT_READ,
                    resource_type=AccessResourceType.ARTIFACT,
                    family="atomic-memory",
                )
            )
            assert visible.total == 1
            resource = visible.items[0].model_dump(mode="json")
            assert resource["identity"]["family"] == "atomic-memory"
            assert resource["identity"]["artifact_id"] == entries.entries[0].artifact.artifact_id
            assert resource["selector"] is None

    asyncio.run(scenario())


@pytest.mark.parametrize("provider", ["builtin", "casbin"])
@pytest.mark.parametrize("family", ["experience", "skill"])
def test_resource_discovery_includes_base_artifacts_under_scope_grants(
    tmp_path: Path, provider: str, family: str
) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'discovery.db'}")
        await asyncio.to_thread(prepare_server_database, ServerSettings(database=database))
        open_access = open_builtin_access_control if provider == "builtin" else open_casbin_access_control
        async with open_access(
            database, bootstrap_administrators=(ADMIN,), deployment_id=DEPLOYMENT_ID
        ) as access_control:
            async with _client(
                _app(database, access_control, ADMIN, "admin-token"),
                "admin-token",
            ) as admin:
                scopes = [
                    await admin.create_scope(
                        CreateScopeRequest(title=title, summary="Resource discovery", idempotency_key=title)
                    )
                    for title in ("visible", "hidden")
                ]
                content = (
                    {
                        "situation": "An Artifact was created through the base API.",
                        "action": "Discover it through a Scope grant.",
                        "outcome": "The readable Artifact appears in the list.",
                        "lesson": "Discovery includes every committed Artifact.",
                    }
                    if family == "experience"
                    else {
                        "name": "resource-discovery",
                        "description": "Check inherited Artifact access",
                        "instructions": "Compare exact reads with resource discovery.",
                        "validation": ["Authorized Artifacts appear in the list"],
                    }
                )
                artifacts = [
                    await admin.create_artifact(
                        scope.scope_id,
                        CreateArtifactRequest.model_validate({"family": family, "content": content}),
                    )
                    for scope in (scopes[0], scopes[0], scopes[1])
                ]
                await admin.create_access_binding(
                    CreateAccessBindingRequest.model_validate({
                        "subject": {"type": VIEWER.type, "id": VIEWER.id},
                        "resource": {"type": "scope", "scope_id": scopes[0].scope_id},
                        "role": "scope.viewer",
                        "idempotency_key": "visible-scope-viewer",
                    })
                )
                for principal in (VIEWER, RECEIVER):
                    await admin.create_access_binding(
                        CreateAccessBindingRequest.model_validate({
                            "subject": {"type": principal.type, "id": principal.id},
                            "resource": {
                                "type": "artifact",
                                "scope_id": scopes[0].scope_id,
                                "identity": {"family": family, "artifact_id": artifacts[0].artifact_id},
                            },
                            "role": "artifact.viewer",
                            "idempotency_key": f"direct-viewer-{principal.id}",
                        })
                    )

            query = ListAccessResourcesRequest(
                action=AccessAction.ARTIFACT_READ,
                resource_type=AccessResourceType.ARTIFACT,
                family=family,
                limit=1,
            )
            async with _client(
                _app(database, access_control, VIEWER, "viewer-token"),
                "viewer-token",
            ) as viewer:
                assert await viewer.get_artifact(scopes[0].scope_id, family, artifacts[1].artifact_id) is not None
                first = await viewer.list_access_resources(query)
                assert first.total == 2
                assert len(first.items) == 1
                assert first.next_cursor is not None
                second = await viewer.list_access_resources(query.model_copy(update={"cursor": first.next_cursor}))
                assert second.total == 2
                assert len(second.items) == 1
                assert second.next_cursor is None
                assert {
                    item.model_dump(mode="json")["identity"]["artifact_id"] for item in first.items + second.items
                } == {artifact.artifact_id for artifact in artifacts[:2]}
                with pytest.raises(ForbiddenResponseError):
                    await viewer.get_artifact(scopes[1].scope_id, family, artifacts[2].artifact_id)

            async with _client(
                _app(database, access_control, RECEIVER, "receiver-token"),
                "receiver-token",
            ) as receiver:
                direct = await receiver.list_access_resources(query)
                assert direct.total == 1
                assert direct.items[0].model_dump(mode="json")["identity"]["artifact_id"] == artifacts[0].artifact_id
                with pytest.raises(ForbiddenResponseError):
                    await receiver.get_artifact(scopes[0].scope_id, family, artifacts[1].artifact_id)

    asyncio.run(scenario())


@pytest.mark.parametrize("provider", ["builtin", "casbin"])
def test_server_administrators_discover_managed_resources_without_content_access(tmp_path: Path, provider: str) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'admin-discovery.db'}")
        await asyncio.to_thread(prepare_server_database, ServerSettings(database=database))
        open_access = open_builtin_access_control if provider == "builtin" else open_casbin_access_control
        async with open_access(
            database, bootstrap_administrators=(ADMIN,), deployment_id=DEPLOYMENT_ID
        ) as access_control:
            async with _client(
                _app(database, access_control, ADMIN, "admin-token"),
                "admin-token",
            ) as admin:
                scope = await admin.create_scope(
                    CreateScopeRequest(title="Managed Scope", summary="Admin discovery", idempotency_key="managed")
                )
                expected_scopes = {item.scope_id for item in (await admin.list_scopes()).items}
                artifact = await admin.create_artifact(
                    scope.scope_id,
                    CreateArtifactRequest.model_validate({
                        "family": "experience",
                        "content": {
                            "situation": "A server administrator needs to manage access.",
                            "action": "List manageable resources.",
                            "outcome": "Resource identities are visible without content access.",
                            "lesson": "Administration does not imply content read.",
                        },
                    }),
                )
                await admin.create_access_binding(
                    CreateAccessBindingRequest.model_validate({
                        "subject": {"type": RECEIVER.type, "id": RECEIVER.id},
                        "resource": {"type": "server", "deployment_id": DEPLOYMENT_ID},
                        "role": "server.admin",
                        "idempotency_key": "bob-server-admin",
                    })
                )
                for principal in (RECEIVER, VIEWER):
                    await admin.create_access_binding(
                        CreateAccessBindingRequest.model_validate({
                            "subject": {"type": principal.type, "id": principal.id},
                            "resource": {"type": "scope", "scope_id": scope.scope_id},
                            "role": "scope.admin",
                            "idempotency_key": f"scope-admin-{principal.id}",
                        })
                    )

            query = ListAccessResourcesRequest(
                action=AccessAction.SCOPE_ADMIN, resource_type=AccessResourceType.SCOPE, limit=1
            )
            async with _client(
                _app(database, access_control, RECEIVER, "receiver-token"),
                "receiver-token",
            ) as receiver:
                discovered: list[str] = []
                while True:
                    page = await receiver.list_access_resources(query)
                    assert page.total == len(expected_scopes)
                    assert len(page.items) == 1
                    discovered.extend(item.model_dump(mode="json")["scope_id"] for item in page.items)
                    if page.next_cursor is None:
                        break
                    query = query.model_copy(update={"cursor": page.next_cursor})
                assert set(discovered) == expected_scopes
                assert len(discovered) == len(expected_scopes)
                manageable = await receiver.list_access_resources(
                    ListAccessResourcesRequest(
                        action=AccessAction.ARTIFACT_SHARE,
                        resource_type=AccessResourceType.ARTIFACT,
                        family="experience",
                    )
                )
                assert manageable.total == 1
                assert manageable.items[0].model_dump(mode="json")["identity"]["artifact_id"] == artifact.artifact_id
                for action, resource_type in (
                    (AccessAction.SCOPE_READ, AccessResourceType.SCOPE),
                    (AccessAction.ARTIFACT_READ, AccessResourceType.ARTIFACT),
                ):
                    readable = await receiver.list_access_resources(
                        ListAccessResourcesRequest(action=action, resource_type=resource_type)
                    )
                    assert readable.total == 0
                    assert readable.items == []
                with pytest.raises(ForbiddenResponseError):
                    await receiver.get_artifact(scope.scope_id, "experience", artifact.artifact_id)

            async with _client(
                _app(database, access_control, VIEWER, "viewer-token"),
                "viewer-token",
            ) as viewer:
                direct = await viewer.list_access_resources(query.model_copy(update={"cursor": None}))
                assert direct.total == 1
                assert direct.items[0].model_dump(mode="json")["scope_id"] == scope.scope_id

    asyncio.run(scenario())


@pytest.mark.parametrize("family", ["atomic-memory", "experience", "skill", "handoff", "profile"])
def test_tag_owners_and_exact_viewers_preserve_scope_boundaries(tmp_path: Path, family: str) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'tags.db'}")
        await asyncio.to_thread(prepare_server_database, ServerSettings(database=database))
        async with open_builtin_access_control(
            database, bootstrap_administrators=(ADMIN,), deployment_id=DEPLOYMENT_ID
        ) as access:
            async with _client(_app(database, access, ADMIN, "admin-token"), "admin-token") as admin:
                scope = await admin.create_scope(
                    CreateScopeRequest(title="Private tags", summary="Scoped tag access", idempotency_key="tags")
                )
                await admin.create_access_binding(
                    CreateAccessBindingRequest.model_validate({
                        "subject": {"type": RECEIVER.type, "id": RECEIVER.id},
                        "resource": {"type": "scope", "scope_id": scope.scope_id},
                        "role": "scope.contributor",
                        "idempotency_key": "tag-owner",
                    })
                )
            async with _client(_app(database, access, RECEIVER, "owner-token"), "owner-token") as owner:
                source = await owner.create_source(scope.scope_id, CreateSourceRequest(content="Tag access evidence"))
                content = {
                    "profile": {"content": "# Profile\n\nTest before release."},
                    "atomic-memory": {
                        "kind": "fact",
                        "text": "Private release rule",
                        "description": "Explicit fixture memory",
                    },
                    "experience": {
                        "situation": "Release",
                        "action": "Test",
                        "outcome": "Passed",
                        "lesson": "Test first",
                    },
                    "skill": {
                        "name": "release-check",
                        "description": "Check release",
                        "instructions": "Run tests",
                        "validation": ["Tests pass"],
                    },
                    "handoff": {
                        "schema": "powercontext.handoff.v1",
                        "objective": "Release checks",
                        "state": [
                            {
                                "text": "Tag access evidence",
                                "citations": [
                                    {
                                        "kind": "source",
                                        "source_ref": {"name": "content", "source_id": source.source_id},
                                    }
                                ],
                            }
                        ],
                        "disposition": "complete",
                        "next_action": None,
                        "omissions": [],
                    },
                }[family]
                artifact = await owner.create_artifact(
                    scope.scope_id, CreateArtifactRequest.model_validate({"family": family, "content": content})
                )

                async def read_tags(client):
                    return await client.get_artifact_tags(scope.scope_id, family, artifact.artifact_id)

                async def write_tags(client, etag):
                    request = ReplaceArtifactTagsRequest.model_validate({"tags": ["release", "客户A"]})
                    return await client.replace_artifact_tags(
                        scope.scope_id, family, artifact.artifact_id, request, expected_etag=etag
                    )

                empty = await read_tags(owner)
                assert empty is not None
                saved = await write_tags(owner, empty.etag)
                binding = await owner.create_access_binding(
                    CreateAccessBindingRequest.model_validate({
                        "subject": {"type": VIEWER.type, "id": VIEWER.id},
                        "resource": {
                            "type": "artifact",
                            "scope_id": scope.scope_id,
                            "identity": {"family": family, "artifact_id": artifact.artifact_id},
                            "selector": None,
                        },
                        "role": "handoff.viewer" if family == "handoff" else "artifact.viewer",
                        "idempotency_key": "tag-viewer",
                    })
                )
            async with _client(_app(database, access, VIEWER, "viewer-token"), "viewer-token") as viewer:
                visible = await read_tags(viewer)
                assert visible is not None and visible.tag_set.tags == saved.tag_set.tags
                with pytest.raises(ForbiddenResponseError):
                    await write_tags(viewer, visible.etag)
                with pytest.raises(ForbiddenResponseError):
                    await viewer.query_artifact_tags(
                        scope.scope_id, QueryArtifactTagsRequest.model_validate({"tags": ["release"]})
                    )
            async with _client(_app(database, access, ADMIN, "admin-token"), "admin-token") as admin:
                await admin.revoke_access_binding(
                    RevokeAccessBindingRequest(
                        binding_id=binding.binding_id, expected_version=binding.version, idempotency_key="revoke-tags"
                    )
                )
            async with _client(_app(database, access, VIEWER, "viewer-token"), "viewer-token") as viewer:
                with pytest.raises(ForbiddenResponseError):
                    await read_tags(viewer)

    asyncio.run(scenario())


def _app(
    database: SQLiteConfig,
    access_control: AccessControlService,
    principal: PrincipalRef,
    token: str,
):
    authentication = StaticBearerAuthenticationProvider(token, principal)
    return create_server_app(
        settings=ServerSettings(
            database=database,
            access=AccessControlConfig(
                mode="enforced",
                deployment_id=DEPLOYMENT_ID,
            ),
            metrics=MetricsConfig(enabled=False),
            mcp=McpConfig(enabled=False),
        ),
        handoff_pipeline=_DeterministicHandoffPipeline(),
        access_control=access_control,
        authentication_provider=authentication,
    )


@asynccontextmanager
async def _transport(app, token: str | None = None) -> AsyncIterator[httpx.AsyncClient]:
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=headers
        ) as client,
    ):
        yield client


@asynccontextmanager
async def _client(app, token: str) -> AsyncIterator[PowerContextClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as transport,
        PowerContextClient(
            "http://testserver",
            token=token,
            http_client=transport,
            trust_transport_security=True,
        ) as client,
    ):
        yield client
