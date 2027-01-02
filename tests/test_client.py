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

import asyncio
import json
import subprocess
import sys

import httpx
import pytest
from pydantic import ValidationError

from powercontext.client import (
    ForbiddenResponseError,
    InvalidResponseError,
    PowerContextClient,
    ServerResponseError,
    TransportError,
    UnauthorizedResponseError,
    UnavailableResponseError,
)
from powercontext.client.settings import ClientSettings
from powercontext.http import (
    AccessAction,
    AccessArtifactIdentity,
    AccessBindingReplacementInput,
    AccessCheckRequest,
    AccessCheckRequirement,
    AccessPrincipal,
    AccessRequirementMatch,
    AccessResource,
    AccessSubject,
    ArtifactAccessResource,
    ArtifactReference,
    BindArtifactHandleRequest,
    CaptureContentSourceRequest,
    CheckContextRequest,
    ExactScopeSelection,
    FlushTopicMemoryRequest,
    GetHandoffReportRequest,
    GetTopicMemoryRequest,
    ListArtifactsRequest,
    ListSourcesRequest,
    PrepareContextRequest,
    QueryArtifactTagsRequest,
    ReplaceAccessBindingRequest,
    ReplaceArtifactRequest,
    ReplaceMemoryArtifactContent,
    ReplaceMemoryArtifactEntry,
    ReplaceMemoryArtifactRequest,
    ReportFormat,
    ScopeId,
    ScopeQueryField,
    ScopeSelection,
    SearchArtifactsRequest,
    SearchAtomicMemoryRequest,
    SearchTopicMemoryRequest,
    UpdateScopeRequest,
)


def test_client_reads_server_info_and_ignores_future_optional_fields() -> None:
    async def scenario() -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1/server-info"
            return httpx.Response(
                200,
                json={
                    "schema_version": {"major": 1, "minor": 0},
                    "product": "powercontext",
                    "server_id": "server-a",
                    "package_version": "1.2.3",
                    "api_contract_version": {"major": 1, "minor": 2},
                    "feature_contracts": {
                        "access.principal": {
                            "version": {"major": 1, "minor": 0},
                            "operations": ["get_access_principal"],
                        }
                    },
                    "future_optional_field": True,
                },
                request=request,
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            info = await PowerContextClient("https://memory.example", http_client=http_client).get_server_info()

        assert info.server_id == "server-a"
        assert info.api_contract_version.minor == 2

    asyncio.run(scenario())


def test_client_reports_omitted_source_metadata_as_unknown() -> None:
    """A pre-metadata Server omits the field; that is unknown, not an empty object."""
    responses = {
        "legacy": {
            "scope_id": "scope-a",
            "source_type": "content",
            "source_id": "legacy",
            "content": "legacy body",
            "position": 1,
            "content_digest": "sha256:" + "0" * 64,
        },
        "empty": {
            "scope_id": "scope-a",
            "source_type": "content",
            "source_id": "empty",
            "content": "empty metadata body",
            "metadata": {},
            "position": 2,
            "content_digest": "sha256:" + "1" * 64,
        },
    }

    async def scenario() -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            source_id = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json=responses[source_id], request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            legacy = await client.get_source("scope-a", "content", "legacy")
            empty = await client.get_source("scope-a", "content", "empty")

        assert legacy.metadata is None
        assert empty.metadata == {}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "selection",
    [
        {"families": ["memory"]},
        {"families": ["atomic-memory", "memory"]},
        {"target_types": ["memory_entry"]},
        {"target_types": ["artifact", "memory_entry"]},
    ],
)
def test_client_rejects_legacy_memory_tag_queries_before_http(selection) -> None:
    async def scenario() -> None:
        sent: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, json={"items": [], "next_cursor": None})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            client = PowerContextClient("https://memory.example", http_client=transport)
            request = QueryArtifactTagsRequest.model_validate({"tags": ["release"], **selection})
            with pytest.raises(ValueError, match="legacy Memory tag queries are unsupported"):
                await client.query_artifact_tags("scope", request)
        assert sent == []

    asyncio.run(scenario())


@pytest.mark.parametrize("families", [None, ["atomic-memory"], ["atomic-memory", "experience"]])
def test_client_preserves_supported_artifact_tag_queries(families) -> None:
    async def scenario() -> None:
        sent: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, json={"items": [], "next_cursor": None})

        payload = {"tags": ["release"], "target_types": ["artifact"]}
        if families is not None:
            payload["families"] = families
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            client = PowerContextClient("https://memory.example", http_client=transport)
            result = await client.query_artifact_tags("scope", QueryArtifactTagsRequest.model_validate(payload))
        assert result.items == []
        assert len(sent) == 1
        assert json.loads(sent[0].content) == payload


def test_artifact_handle_client_binds_and_resolves_exact_revision() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "family": "profile",
                    "key": "support-agent",
                    "artifact": {"family": "profile", "artifact_id": "profile-1", "revision": 2},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            client = PowerContextClient("https://memory.example", http_client=transport)
            bound = await client.bind_artifact_handle(
                "scope-a",
                "profile",
                "support-agent",
                BindArtifactHandleRequest(artifact_id="profile-1", revision=2),
            )
            resolved = await client.resolve_artifact_handle("scope-a", "profile", "support-agent")

        assert bound == resolved
        assert [request.method for request in requests] == ["PUT", "GET"]
        assert [request.url.path for request in requests] == [
            "/v1/scopes/scope-a/artifact-handles/profile/support-agent",
            "/v1/scopes/scope-a/artifact-handles/profile/support-agent",
        ]
        assert json.loads(requests[0].content) == {"artifact_id": "profile-1", "revision": 2}
        assert requests[1].content == b""

    asyncio.run(scenario())


def test_artifact_search_client_preserves_path_identity_unset_fields_and_complete_results() -> None:
    async def scenario() -> None:
        sent: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "family": "custom-family",
                            "artifact_id": "result",
                            "revision": 2,
                            "content": {"title": "中文", "detail": {"evidence": [1, 2]}},
                            "lineage": {"sources": [], "artifacts": []},
                            "scores": {
                                "retrieval": 0.5,
                                "channels": {"text": {"raw": -1.0, "metric": "sqlite_bm25", "higher_is_better": False}},
                            },
                        }
                    ]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            client = PowerContextClient("https://memory.example", http_client=transport)
            response = await client.search_artifacts(
                "scope-a", "custom-family", SearchArtifactsRequest(query="  needle  ")
            )
            await client.search_artifacts(
                "scope-a",
                "custom-family",
                SearchArtifactsRequest(query="needle", limit=200, include_scores=True, filters={}),
            )
        assert [request.url.path for request in sent] == [
            "/v1/scopes/scope-a/artifacts/custom-family/search",
            "/v1/scopes/scope-a/artifacts/custom-family/search",
        ]
        assert json.loads(sent[0].content) == {"query": "needle"}
        assert json.loads(sent[1].content) == {"query": "needle", "limit": 200, "include_scores": True, "filters": {}}
        item = response.results[0]
        assert item.family == "custom-family"
        assert item.revision == 2
        assert item.content == {"title": "中文", "detail": {"evidence": [1, 2]}}
        assert item.scores is not None
        assert item.scores.channels["text"].raw == -1.0

    asyncio.run(scenario())


def test_prepare_client_preserves_omitted_and_explicit_assembly() -> None:
    async def scenario() -> None:
        bodies = []

        def respond(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "schema": "powercontext.prepared-context.v1",
                    "status": "empty",
                    "content": None,
                    "content_bytes": 0,
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            await client.prepare_context(PrepareContextRequest(scope_id="scope", query="legacy"))
            await client.prepare_context(
                PrepareContextRequest.model_validate({
                    "scope_id": "scope",
                    "query": "text",
                    "assembly": {},
                })
            )
            await client.prepare_context(
                PrepareContextRequest.model_validate({
                    "scope_id": "scope",
                    "query": "disabled",
                    "assembly": {"sections": []},
                })
            )
        assert "assembly" not in bodies[0]
        assert bodies[1]["assembly"]["format"] == "markdown"
        assert bodies[1]["assembly"]["sections"] == [
            {"family": "memory", "limit": 6},
            {"family": "experience", "limit": 2},
        ]
        assert bodies[2]["assembly"]["sections"] == []

    asyncio.run(scenario())


def test_prepare_client_omits_the_receipt_flag_a_server_may_not_know() -> None:
    """A client upgraded ahead of its Server must not send a key that Server rejects.

    ``PREPARE_CONTEXT`` serializes its defaults, so the new field would otherwise travel on every
    ordinary request; a Server that predates it answers ``422 invalid_request`` instead of
    preparing. ``include_receipt: false`` asks for nothing, so leaving it out says the same thing.
    """

    async def scenario() -> None:
        bodies = []

        def respond(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "schema": "powercontext.prepared-context.v1",
                    "status": "empty",
                    "content": None,
                    "content_bytes": 0,
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            await client.prepare_context(PrepareContextRequest(scope_id="scope", query="default"))
            await client.prepare_context(
                PrepareContextRequest.model_validate({"scope_id": "scope", "query": "asked", "include_receipt": True})
            )
            await client.prepare_context(
                PrepareContextRequest.model_validate({
                    "scope_id": "scope",
                    "query": "declined",
                    "include_receipt": False,
                })
            )
            await client.prepare_context(
                PrepareContextRequest.model_validate({"scope_id": "scope", "query": "null", "include_receipt": None})
            )

        assert "include_receipt" not in bodies[0]
        assert bodies[1]["include_receipt"] is True
        assert "include_receipt" not in bodies[2]
        assert "include_receipt" not in bodies[3]
        assert all("include_reuse" not in body for body in bodies)
        # The fields an older Server does understand still travel, so the omission is targeted.
        assert bodies[0]["max_bytes"] == 8000
        assert bodies[0]["include_code"] is False

    asyncio.run(scenario())


def test_prepare_client_rejects_a_silently_ignored_reuse_request() -> None:
    async def scenario() -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            assert json.loads(request.content)["include_reuse"] is True
            return httpx.Response(
                200,
                json={
                    "schema": "powercontext.prepared-context.v1",
                    "status": "empty",
                    "content": None,
                    "content_bytes": 0,
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            with pytest.raises(InvalidResponseError):
                await client.prepare_context(PrepareContextRequest(scope_id="scope", query="task", include_reuse=True))

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"phase": "before_release"},
        {"binding": None},
        {"coverage": {"profile": "text-and-tools.v1", "complete": False}},
    ],
)
def test_check_client_requires_matching_phase_and_complete_allow(change) -> None:
    async def scenario() -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1/context/check"
            return httpx.Response(
                200,
                json={
                    "schema": "powercontext.context-check.v1",
                    "phase": "before_send",
                    "decision": "allow",
                    "reason_codes": [],
                    "coverage": {"profile": "text-and-tools.v1", "complete": True},
                    "policy_version": "test",
                    "valid_until": "2026-10-26T12:00:00Z",
                    "binding": "opaque",
                    **change,
                },
            )

        request = CheckContextRequest.model_validate({
            "scope_id": "scope",
            "phase": "before_send",
            "target_profile": "model",
            "prepared_contexts": [],
            "payload": {
                "schema": "powercontext.model-json-payload.v1",
                "headers": {"content-type": "application/json"},
                "body": "{}",
            },
        })
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            if change:
                with pytest.raises(InvalidResponseError):
                    await client.check_context(request)
            else:
                result = await client.check_context(request)
                assert result.decision == "allow" and result.binding == "opaque"

    asyncio.run(scenario())


def test_check_client_opt_in_uses_a_header_and_requires_the_core_target_on_allow() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []
        include_target = True
        decision = "allow"

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            payload = {
                "schema": "powercontext.context-check.v1",
                "phase": "before_send",
                "decision": decision,
                "reason_codes": [],
                "coverage": {"profile": "text-and-tools.v1", "complete": True},
                "policy_version": "test",
                "valid_until": "2026-10-26T12:00:00Z",
            }
            if decision == "allow":
                payload["binding"] = "opaque"
            if include_target and decision == "allow":
                payload.update({"target_endpoint": "https://model.example/v1/chat", "target_protocol": "openai-chat"})
            return httpx.Response(200, json=payload)

        request = CheckContextRequest.model_validate({
            "scope_id": "scope",
            "phase": "before_send",
            "target_profile": "model",
            "prepared_contexts": [],
            "payload": {
                "schema": "powercontext.model-json-payload.v1",
                "headers": {"content-type": "application/json"},
                "body": "{}",
            },
        })
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            ordinary = await client.check_context(request)
            assert ordinary.decision == "allow"
            assert "X-PowerContext-Resolve-Target" not in requests[-1].headers
            privileged = await client.check_context(request, resolve_target=True)
            assert requests[-1].headers["X-PowerContext-Resolve-Target"] == "true"
            assert json.loads(requests[-1].content) == json.loads(requests[-2].content)
            assert privileged.target_endpoint == "https://model.example/v1/chat"
            include_target = False
            with pytest.raises(InvalidResponseError):
                await client.check_context(request, resolve_target=True)
            assert requests[-1].headers["X-PowerContext-Resolve-Target"] == "true"
            decision = "block"
            blocked = await client.check_context(request, resolve_target=True)
            assert blocked.decision == "block" and blocked.target_endpoint is None
            before_release = CheckContextRequest.model_validate({
                "scope_id": "scope",
                "phase": "before_release",
                "target_profile": "model",
                "request_binding": "opaque",
                "completion": "complete",
                "payload": request.root.payload.model_dump(by_alias=True),
            })
            count = len(requests)
            with pytest.raises(ValueError, match="before_send"):
                await client.check_context(before_release, resolve_target=True)
            assert len(requests) == count

    asyncio.run(scenario())


@pytest.mark.parametrize(("has_search_metadata", "request_scores"), [(False, False), (True, False), (True, True)])
def test_client_reads_atomic_memory_search_across_server_versions(
    has_search_metadata: bool, request_scores: bool
) -> None:
    search = {"scope_id": "scope-a", "query": "evidence"}
    if request_scores:
        search["include_scores"] = True
    hit = {
        "memory": {
            "artifact": {"family": "atomic-memory", "artifact_id": "memory-a", "revision": 1},
            "state_version": 1,
            "kind": "fact",
            "text": "Retained evidence",
            "state": "active",
            "merged_into_id": None,
        },
        "score": 1 / 61,
        "matched_by": ["text"],
    }
    metadata = {"fusion": "rrf", "reranked": False} if has_search_metadata else {}

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/atomic-memory/search"
        assert json.loads(request.content) == search
        return httpx.Response(200, json={"mode": "text", "hits": [hit], **metadata})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            result = await client.search_atomic_memory(SearchAtomicMemoryRequest.model_validate(search))
        assert result.model_dump(mode="json", exclude_unset=True) == {"mode": "text", "hits": [hit], **metadata}
        if not has_search_metadata:
            assert result.fusion is None and result.reranked is None

    asyncio.run(scenario())


def test_client_exposes_all_three_topic_memory_http_operations_without_search_mode() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            payload = {
                "/v1/topic-memory/flush": {"status": "accepted"},
                "/v1/topic-memory/search": {"mode": "fts", "hits": []},
                "/v1/topic-memory/get": {
                    "artifact": {"family": "topic-memory", "artifact_id": "topic-a", "revision": 2},
                    "title": "Topic A",
                    "summary": "Summary",
                    "detail": "Detail",
                    "source_refs": [],
                },
            }[request.url.path]
            return httpx.Response(200, json=payload)

        reference = ArtifactReference(family="topic-memory", artifact_id="topic-a", revision=2)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            assert (
                await client.flush_topic_memory(FlushTopicMemoryRequest(scope_id="scope-a"))
            ).status.value == "accepted"
            assert (
                await client.search_topic_memory(
                    SearchTopicMemoryRequest(scope_id="scope-a", query="focused topic", limit=8)
                )
            ).mode.value == "fts"
            assert (
                await client.get_topic_memory(GetTopicMemoryRequest(scope_id="scope-a", artifact=reference))
            ).artifact == reference

        assert [request.url.path for request in requests] == [
            "/v1/topic-memory/flush",
            "/v1/topic-memory/search",
            "/v1/topic-memory/get",
        ]
        search_payload = json.loads(requests[1].content)
        assert search_payload == {"scope_id": "scope-a", "query": "focused topic", "limit": 8}

    asyncio.run(scenario())


def test_client_exposes_typed_access_check() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "allowed": True,
                    "decisions": [{"allowed": True, "reason_code": "role-binding"}],
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            decision = await client.check_access(
                AccessCheckRequest(
                    match=AccessRequirementMatch.ALL,
                    requirements=[
                        AccessCheckRequirement(
                            action=AccessAction.ARTIFACT_READ,
                            resource=AccessResource(
                                root=ArtifactAccessResource(
                                    type="artifact",
                                    scope_id="scope-a",
                                    identity=AccessArtifactIdentity(family="handoff", artifact_id="handoff-a"),
                                    selector=None,
                                )
                            ),
                        )
                    ],
                )
            )

        assert decision.allowed is True
        assert requests[0].url.path == "/v1/access/check"
        payload = json.loads(requests[0].content)
        assert payload["requirements"][0]["resource"]["identity"]["artifact_id"] == "handoff-a"

    asyncio.run(scenario())


def test_client_exposes_typed_access_binding_replacement() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []
        previous = {
            "binding_id": "binding-bob",
            "subject": {"type": "user", "id": "bob", "description": None},
            "resource": {"type": "scope", "scope_id": "scope-a"},
            "role": "scope.viewer",
            "granted_by": {"type": "service", "id": "admin", "description": None},
            "reason": None,
            "created_at": "2026-09-03T00:00:00Z",
            "expires_at": None,
            "state": "revoked",
            "version": 2,
            "policy_revision": "2",
            "idempotency_key": "create-bob",
            "revoked_at": "2026-09-03T01:00:00Z",
            "revoked_by": {"type": "service", "id": "admin", "description": None},
        }
        current = previous | {
            "binding_id": "binding-alice",
            "subject": {"type": "user", "id": "alice", "description": None},
            "reason": "transfer",
            "created_at": "2026-09-03T01:00:00Z",
            "state": "active",
            "version": 1,
            "idempotency_key": "replace-with-alice",
            "revoked_at": None,
            "revoked_by": None,
        }

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"previous": previous, "current": current})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            replacement = await client.replace_access_binding(
                ReplaceAccessBindingRequest(
                    binding_id="binding-bob",
                    expected_version=1,
                    replacement=AccessBindingReplacementInput(
                        subject=AccessSubject(root=AccessPrincipal(type="user", id="alice")),
                        reason="transfer",
                    ),
                    idempotency_key="replace-with-alice",
                )
            )

        assert replacement.previous.state.value == "revoked"
        assert replacement.current.subject.root.id == "alice"
        assert requests[0].url.path == "/v1/access/bindings/replace"
        assert json.loads(requests[0].content)["replacement"]["subject"]["id"] == "alice"

    asyncio.run(scenario())


def test_client_rejects_an_undeclared_success_status() -> None:
    async def scenario() -> None:
        response = httpx.Response(
            200,
            json={
                "status": "accepted",
                "source": {"name": "content", "source_id": "turn-1"},
                "position": 1,
            },
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)

            with pytest.raises(ServerResponseError) as caught:
                await client.capture_content_source(
                    CaptureContentSourceRequest(scope_id="project", source_id="turn-1", content="content")
                )

        assert caught.value.status_code == 200

    asyncio.run(scenario())


def test_client_preserves_server_error_context() -> None:
    async def scenario() -> None:
        response = httpx.Response(
            503,
            headers={"X-PowerContext-Request-ID": "request-123"},
            json={
                "error": {
                    "code": "runtime_not_ready",
                    "message": "The Runtime is not ready.",
                    "details": {"component": "memory"},
                }
            },
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)

            with pytest.raises(ServerResponseError) as caught:
                await client.get_readiness()

        assert caught.value.status_code == 503
        assert caught.value.request_id == "request-123"
        assert caught.value.code == "runtime_not_ready"
        assert caught.value.server_message == "The Runtime is not ready."
        assert caught.value.details == {"component": "memory"}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("status_code", "error_type"),
    [
        (401, UnauthorizedResponseError),
        (403, ForbiddenResponseError),
        (503, UnavailableResponseError),
    ],
)
def test_client_maps_access_statuses_to_distinct_stable_exceptions(
    status_code: int,
    error_type: type[ServerResponseError],
) -> None:
    async def scenario() -> None:
        response = httpx.Response(
            status_code,
            json={"error": {"code": "access_failure", "message": "Access failed.", "details": None}},
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            with pytest.raises(error_type) as caught:
                await client.get_readiness()
        assert caught.value.status_code == status_code

    asyncio.run(scenario())


def test_client_sends_an_explicit_bearer_token() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"status": "ok"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient(
                "https://memory.example",
                token="secret-token",  # noqa: S106 - non-secret test credential.
                http_client=http_client,
            )
            await client.get_liveness()

        assert len(requests) == 1
        assert requests[0].headers["Authorization"] == "Bearer secret-token"

    asyncio.run(scenario())


def test_client_uses_scope_resource_paths_without_repeating_the_id_in_the_body() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "scope_id": "scope:feature",
                    "title": "Feature",
                    "summary": "Current work",
                    "parent_scope_id": None,
                    "context_references": [],
                    "external_references": [],
                    "version": 1,
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            await client.get_scope("scope:feature")
            await client.update_scope(
                "scope:feature",
                UpdateScopeRequest(
                    expected_version=1,
                    title="Feature",
                    summary="Current work",
                ),
            )

        assert [request.method for request in requests] == ["GET", "PUT"]
        assert [request.url.raw_path for request in requests] == [
            b"/v1/scopes/scope%3Afeature",
            b"/v1/scopes/scope%3Afeature",
        ]
        assert requests[0].content == b""
        assert "scope_id" not in json.loads(requests[1].content)

    asyncio.run(scenario())


def test_client_keeps_a_generic_server_error_when_the_error_body_is_invalid() -> None:
    async def scenario() -> None:
        response = httpx.Response(500, text="Internal Server Error")
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)

            with pytest.raises(ServerResponseError) as caught:
                await client.get_liveness()

        assert caught.value.status_code == 500
        assert caught.value.code is None

    asyncio.run(scenario())


def test_client_rejects_an_invalid_success_response() -> None:
    async def scenario() -> None:
        response = httpx.Response(
            200,
            headers={"X-PowerContext-Request-ID": "request-123"},
            json={"status": "ok", "unexpected": True},
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)

            with pytest.raises(InvalidResponseError) as caught:
                await client.get_liveness()

        assert caught.value.request_id == "request-123"

    asyncio.run(scenario())


def test_client_wraps_http_transport_failures() -> None:
    async def fail(request: httpx.Request) -> httpx.Response:
        message = "connection refused"
        raise httpx.ConnectError(message, request=request)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)

            with pytest.raises(TransportError) as caught:
                await client.get_liveness()

        assert caught.value.path == "/health/live"
        assert isinstance(caught.value.__cause__, httpx.ConnectError)

    asyncio.run(scenario())


def test_client_downloads_handoff_report_bytes_and_sets_download_flag() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, content=b"# Handoff Report\n", headers={"content-type": "text/markdown"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            request = GetHandoffReportRequest(
                selection=ScopeSelection(root=ExactScopeSelection(mode="exact", scope_ids=[ScopeId("scope-1")])),
                format=ReportFormat.MARKDOWN,
            )
            rendered = await client.get_handoff_report(request)
            content = await client.download_handoff_report(request)

        assert rendered == "# Handoff Report\n"
        assert content == b"# Handoff Report\n"
        assert len(requests) == 2
        assert json.loads(requests[0].content)["download"] is False
        assert json.loads(requests[0].content)["selection"] == {
            "mode": "exact",
            "scope_ids": ["scope-1"],
        }
        assert json.loads(requests[1].content)["download"] is True

    asyncio.run(scenario())


def test_client_serializes_scoped_artifact_paths_and_list_query() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "scope_id": "scope one",
                            "family": "memory",
                            "artifact_id": "memory-1",
                            "revision": 1,
                            "sources": [],
                            "artifacts": [],
                            "content_digest": f"sha256:{'0' * 64}",
                        }
                    ],
                    "next_cursor": None,
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            page = await client.list_artifacts(
                "scope one",
                "memory",
                ListArtifactsRequest(limit=7, cursor="cursor-1"),
            )

        assert [item.artifact_id for item in page.items] == ["memory-1"]
        assert len(requests) == 1
        assert requests[0].url.path == "/v1/scopes/scope one/artifacts/memory"
        assert dict(requests[0].url.params) == {"limit": "7", "cursor": "cursor-1"}

    asyncio.run(scenario())


def test_client_serializes_scope_filter_and_source_page_query() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/v1/scopes":
                return httpx.Response(200, json={"items": []})
            return httpx.Response(200, json={"items": [], "next_cursor": None})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            await client.list_scopes()
            await client.list_scopes(
                "powercontext",
                query_field=ScopeQueryField.TITLE,
                external_reference_kind="repository",
                limit=7,
                cursor="cursor-0",
            )
            await client.list_sources("scope one", ListSourcesRequest(limit=7, cursor="cursor-1"))
            await client.list_scopes(limit=50)
            await client.list_scopes("title", query_field=ScopeQueryField.TITLE)

        assert requests[0].url.path == "/v1/scopes"
        assert not requests[0].url.params
        assert requests[1].url.path == "/v1/scopes"
        assert dict(requests[1].url.params) == {
            "query": "powercontext",
            "query_field": "title",
            "external_reference_kind": "repository",
            "limit": "7",
            "cursor": "cursor-0",
        }
        assert requests[2].url.path == "/v1/scopes/scope one/sources"
        assert dict(requests[2].url.params) == {"limit": "7", "cursor": "cursor-1"}
        assert dict(requests[3].url.params) == {"limit": "50"}
        assert dict(requests[4].url.params) == {"query": "title", "query_field": "title", "limit": "50"}

    asyncio.run(scenario())


def test_client_decodes_declared_not_modified_without_a_body() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(304, headers={"ETag": '"revision:2"'})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            artifact = await client.get_artifact(
                "scope-a",
                "document",
                "artifact-1",
                if_none_match='"revision:2"',
            )

        assert artifact is None
        assert len(requests) == 1
        assert requests[0].url.path == "/v1/scopes/scope-a/artifacts/document/artifact-1"
        assert requests[0].headers["If-None-Match"] == '"revision:2"'

    asyncio.run(scenario())


def test_client_sends_opaque_replace_precondition_verbatim() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "scope_id": "scope-a",
                    "family": "memory",
                    "artifact_id": "artifact-1",
                    "revision": 4,
                    "content": {"manifest": {}},
                    "sources": [],
                    "artifacts": [],
                    "content_digest": f"sha256:{'0' * 64}",
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
            client = PowerContextClient("https://memory.example", http_client=http_client)
            result = await client.replace_artifact(
                "scope-a",
                "memory",
                "artifact-1",
                ReplaceArtifactRequest(
                    root=ReplaceMemoryArtifactRequest(
                        content=ReplaceMemoryArtifactContent(
                            entries=[ReplaceMemoryArtifactEntry(kind="preference", text="Use Chinese")]
                        )
                    )
                ),
                expected_etag='"opaque-v4"',
            )

        assert result.revision == 4
        assert len(requests) == 1
        assert requests[0].method == "PUT"
        assert requests[0].url.path == "/v1/scopes/scope-a/artifacts/memory/artifact-1"
        assert requests[0].headers["If-Match"] == '"opaque-v4"'

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "server_url",
    [
        "https://user:password@memory.example",
        "https://memory.example/api?token=secret",
        "https://memory.example/api#fragment",
    ],
)
def test_client_settings_reject_ambiguous_or_sensitive_server_urls(server_url: str) -> None:
    with pytest.raises(ValidationError):
        ClientSettings(server_url=server_url)


def test_client_settings_error_repr_does_not_leak_url_credentials() -> None:
    with pytest.raises(ValidationError) as caught:
        ClientSettings(server_url="https://user:do-not-log@memory.example")

    assert "do-not-log" not in repr(caught.value)


def test_client_settings_hide_the_api_token(monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_CLIENT_API_TOKEN", "secret-token")

    settings = ClientSettings()

    assert settings.api_token is not None
    assert settings.api_token.get_secret_value() == "secret-token"
    assert "secret-token" not in repr(settings)


@pytest.mark.parametrize("module", ["errors", "artifacts", "context", "sources", "triggers"])
def test_public_submodule_is_available_on_first_access(module: str) -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import importlib, powercontext, sys; name = sys.argv[1]; "
            "assert getattr(powercontext, name) is importlib.import_module('powercontext.' + name)",
            module,
        ],
        check=True,
    )
