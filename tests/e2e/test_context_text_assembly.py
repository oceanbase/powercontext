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

"""Client-to-storage acceptance for request-local context assembly."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest

from powercontext.builtin.artifacts.topic_memory import (
    TopicMemoryContent,
    TopicMemoryDraft,
    chunk_topic_memory_detail,
    prepare_topic_memory_projection,
)
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, InvalidRuntimeRequestError, open_builtin_contexts
from powercontext.builtin.runtime import PrepareContextRequest as RuntimePrepareContextRequest
from powercontext.builtin.runtime.atomic_memory import ScopedAtomicMemory
from powercontext.client import PowerContextClient
from powercontext.http import (
    ApproveCandidateRequest,
    CaptureContentSourceRequest,
    CreateScopeRequest,
    ExperienceProposal,
    MemorySearchMode,
    PrepareContextRequest,
    ProposeExperienceRequest,
    RememberMemoryRequest,
    ReplaceArtifactRequest,
    SearchMemoryRequest,
)
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, MetricsConfig, ServerSettings


@asynccontextmanager
async def _server(tmp_path, *, database=None):
    app = create_server_app(
        settings=ServerSettings(
            database=database or SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'assembly.db'}"),
            mcp=McpConfig(enabled=False),
            metrics=MetricsConfig(enabled=False),
        ),
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as transport,
    ):
        yield (
            app.state.application,
            transport,
            PowerContextClient(
                "http://testserver",
                http_client=transport,
                trust_transport_security=True,
            ),
        )


async def _seed_topics(config: BuiltinConfig, scope_ids, embedding_model=None):
    async with open_builtin_contexts(config, embedding_model=embedding_model) as contexts:
        for scope_id in scope_ids:
            content = TopicMemoryContent(
                title=f"OpenAPI client topic in {scope_id}",
                summary="OpenAPI client contract assembly evidence.",
                detail="OpenAPI client contract details. " * 100,
            )
            projection = prepare_topic_memory_projection(content)
            if embedding_model is not None:
                chunks = chunk_topic_memory_detail(content.detail)
                result = await embedding_model.embed((f"{content.title}\n{content.summary}", *(c.text for c in chunks)))
                projection = prepare_topic_memory_projection(
                    content,
                    topic_embedding=result.vectors[0],
                    chunk_embeddings=result.vectors[1:],
                    embedding_profile=embedding_model.profile,
                )
            async with contexts.database.transaction() as connection:
                await contexts.repositories.topic_memories.publish_create(
                    connection, scope_id, "assembly-topic", TopicMemoryDraft(content=content), projection
                )


def test_quoted_operator_queries_preserve_identifiers_in_search_and_prepared_context(tmp_path):
    async def scenario():
        async with _server(tmp_path) as (_, _, client):
            scope = await client.create_scope(
                CreateScopeRequest(
                    title="Operator precedence", summary="Quoted identifiers", idempotency_key="quoted-operators"
                )
            )
            operators = "AND binds more tightly than OR."
            arithmetic = "Multiplication has precedence over addition."
            for text in (operators, arithmetic):
                await client.remember_memory(RememberMemoryRequest(scope_id=scope.scope_id, kind="fact", text=text))

            query = '"AND" "OR" precedence'
            found = await client.search_memory(
                SearchMemoryRequest(scope_id=scope.scope_id, query=query, mode=MemorySearchMode.FTS)
            )
            prepared = await client.prepare_context(PrepareContextRequest(scope_id=scope.scope_id, query=query))

            assert [hit.memory.text for hit in found.hits] == [operators]
            assert prepared.content is not None
            assert operators in prepared.content
            assert arithmetic not in prepared.content

    asyncio.run(scenario())


def test_multibyte_query_stays_within_the_contract_bound_for_search_and_prepared_context(tmp_path):
    """A query inside the contract's character bound must not meet the storage byte bound.

    By default, ``/v1/memory/search`` and ``/v1/context/prepare`` accept a query of up to 8192
    characters. The retrieval path once normalized that query through the durable entry
    body normalizer, whose 8192-byte limit rejected 2731 non-ASCII characters -- 8193
    UTF-8 bytes, still inside the character bound -- as an internal Server failure.
    """

    async def scenario():
        async with _server(tmp_path) as (_, _, client):
            scope = await client.create_scope(
                CreateScopeRequest(title="Multibyte query", summary="Character bound", idempotency_key="query-bound")
            )
            await client.remember_memory(
                RememberMemoryRequest(scope_id=scope.scope_id, kind="fact", text="Budget review is on Thursday.")
            )

            query = "界" * 2731
            assert len(query) < 8192
            assert len(query.encode("utf-8")) > 8192

            found = await client.search_memory(
                SearchMemoryRequest(scope_id=scope.scope_id, query=query, mode=MemorySearchMode.FTS)
            )
            prepared = await client.prepare_context(PrepareContextRequest(scope_id=scope.scope_id, query=query))

            assert found.hits == []
            assert prepared.content is None

    asyncio.run(scenario())


@pytest.mark.parametrize("limit", [8192, 200_000])
def test_search_and_prepare_enforce_the_server_recall_query_limit_in_characters(tmp_path, monkeypatch, limit):
    if limit == 8192:
        monkeypatch.delenv("POWERCONTEXT_SERVER_RECALL_QUERY_MAX_CHARS", raising=False)
    else:
        monkeypatch.setenv("POWERCONTEXT_SERVER_RECALL_QUERY_MAX_CHARS", str(limit))

    async def scenario():
        async with _server(tmp_path) as (_, transport, client):
            scope = await client.create_scope(
                CreateScopeRequest(title="Recall", summary="Query length", idempotency_key="recall-limit")
            )
            text = "Budget review is on Thursday."
            await client.remember_memory(RememberMemoryRequest(scope_id=scope.scope_id, kind="fact", text=text))

            # Only the tail matches, so truncating to the default would silently lose the hit.
            query = "Budget".rjust(limit, "。")
            found = await client.search_memory(
                SearchMemoryRequest(scope_id=scope.scope_id, query=query, mode=MemorySearchMode.FTS)
            )
            prepared = await client.prepare_context(PrepareContextRequest(scope_id=scope.scope_id, query=query))
            assert [hit.memory.text for hit in found.hits] == [text]
            assert prepared.content is not None and text in prepared.content

            for path in ("/v1/memory/search", "/v1/context/prepare"):
                rejected = await transport.post(path, json={"scope_id": scope.scope_id, "query": query + " "})
                assert rejected.status_code == 422, rejected.text
                error = rejected.json()["error"]["details"]["errors"][0]
                assert error["loc"] == ["body", "query"]
                assert str(limit) in error["msg"]

    asyncio.run(scenario())


def test_prepare_accepts_long_queries_with_whitespace_at_the_topic_cutoff(tmp_path, monkeypatch):
    monkeypatch.setenv("POWERCONTEXT_SERVER_RECALL_QUERY_MAX_CHARS", "200000")

    async def scenario():
        async with _server(tmp_path) as (_, _, client):
            scope = await client.create_scope(
                CreateScopeRequest(title="Recall", summary="Topic cutoff", idempotency_key="topic-cutoff")
            )
            # A single oversized term and a punctuation-only query both use the Topic fallback.
            for query in ("z" * 8191 + " the", "!" * 8191 + " " + "!" * (200_000 - 8192)):
                prepared = await client.prepare_context(PrepareContextRequest(scope_id=scope.scope_id, query=query))
                assert prepared.content is None

    asyncio.run(scenario())


def test_client_assembles_approved_evidence_and_preserves_exact_memory_versions(tmp_path, monkeypatch):
    async def scenario():
        async with _server(tmp_path) as (runtime, transport, client):
            scope = await client.create_scope(
                CreateScopeRequest(
                    title="Assembly",
                    summary="Context delivery",
                    idempotency_key="assembly",
                )
            )
            scope_id = scope.scope_id
            await _seed_topics(
                BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'assembly.db'}")), [scope_id]
            )
            profile = await transport.post(
                f"/v1/scopes/{scope_id}/artifacts",
                json={"family": "profile", "content": {"content": "Prefers concise Chinese explanations."}},
            )
            assert profile.status_code == 201, profile.text
            remembered = await client.remember_memory(
                RememberMemoryRequest(
                    scope_id=scope_id,
                    kind="constraint",
                    text="Regenerate the OpenAPI client before contract tests.",
                )
            )
            assert len(remembered.records) == 1
            citation = remembered.records[0].artifact
            source = await client.capture_content_source(
                CaptureContentSourceRequest(
                    scope_id=scope_id,
                    source_id="verified-task",
                    content="OpenAPI regeneration repaired the client.",
                )
            )
            candidate = await client.propose_experience(
                ProposeExperienceRequest(
                    scope_id=scope_id,
                    proposal=ExperienceProposal(
                        situation="The OpenAPI client was stale.",
                        action="Regenerate the OpenAPI client.",
                        outcome="The OpenAPI contract tests passed.",
                        lesson="Regenerate the client before contract tests.",
                    ),
                    source_refs=[source.source],
                    artifact_refs=[],
                )
            )
            request = PrepareContextRequest.model_validate({
                "scope_id": scope_id,
                "query": "OpenAPI client",
                "assembly": {
                    "sections": [
                        {"family": "profile", "limit": 1},
                        {"family": "topic-memory", "limit": 2},
                        {"family": "experience", "limit": 2},
                        {"family": "memory", "limit": 3},
                    ],
                },
            })
            pending = await client.prepare_context(request)
            assert pending.content is not None
            assert "## Experience" not in pending.content
            await client.approve_candidate(
                ApproveCandidateRequest(
                    scope_id=scope_id,
                    candidate_id=candidate.candidate_id,
                    expected_version=candidate.version,
                )
            )
            prepared = await client.prepare_context(request.model_copy(update={"include_receipt": True}))
            assert prepared.content is not None
            assert prepared.receipt is not None
            assert [item.kind for item in prepared.receipt.selected] == [
                "profile",
                "topic-memory",
                "experience",
                "atomic-memory",
            ]
            assert all(item.artifact_address.scope_id == scope_id for item in prepared.receipt.selected)
            assert all(item.rendered_bytes > 0 for item in prepared.receipt.selected)
            assert prepared.content.index("## Profile") < prepared.content.index("## Topic Memory")
            assert prepared.content.index("## Topic Memory") < prepared.content.index("## Experience")
            assert 'Artifact: family="topic-memory", id="assembly-topic", revision=1' in prepared.content
            assert ">     Title: OpenAPI client topic" in prepared.content
            assert "Prefers concise Chinese explanations." in prepared.content
            assert 'Artifact: family="profile", id="profile", revision=1' in prepared.content
            assert prepared.content.index("## Experience") < prepared.content.index("## Memory")
            assert (
                f'Artifact: family="atomic-memory", id="{citation.artifact_id}", revision={citation.revision}'
                in prepared.content
            )
            assert prepared.content_bytes == len(prepared.content.encode("utf-8")) <= request.max_bytes

            head = await transport.get(f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{citation.artifact_id}")
            head.raise_for_status()
            await client.replace_artifact(
                scope_id,
                citation.family,
                citation.artifact_id,
                ReplaceArtifactRequest.model_validate({
                    "content": {"kind": "constraint", "text": "OpenAPI validation now also includes generated JS."}
                }),
                expected_etag=head.headers["ETag"],
            )
            exact = await client.get_artifact_revision(
                scope_id, citation.family, citation.artifact_id, citation.revision
            )
            assert exact.content["text"] == remembered.records[0].text

            legacy = await client.prepare_context(PrepareContextRequest(scope_id=scope_id, query="OpenAPI client"))
            assert legacy.content is not None
            assert '"items":[' in legacy.content
            assert "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1" in legacy.content
            assert "Prefers concise Chinese explanations." not in legacy.content
            default_text = await client.prepare_context(
                PrepareContextRequest.model_validate({"scope_id": scope_id, "query": "OpenAPI", "assembly": {}})
            )
            assert default_text.content is not None and "## Profile" not in default_text.content
            assert "## Topic Memory" not in default_text.content
            empty = await transport.post(
                "/v1/context/prepare",
                json={
                    "scope_id": scope_id,
                    "query": "OpenAPI",
                    "assembly": {"sections": []},
                },
            )
            assert empty.json() == {
                "schema": "powercontext.prepared-context.v1",
                "status": "empty",
                "content": None,
                "content_bytes": 0,
            }
            with_receipt = await transport.post(
                "/v1/context/prepare",
                json={
                    "scope_id": scope_id,
                    "query": "OpenAPI",
                    "assembly": {"sections": []},
                    "include_receipt": True,
                },
            )
            assert with_receipt.status_code == 200
            assert {key: value for key, value in with_receipt.json().items() if key != "receipt"} == empty.json()
            assert with_receipt.json()["receipt"]["retrieval"]["searches"] == []

            async def reject_referenced_scopes(_scope_ids):
                raise PermissionError

            isolated = await runtime.context.for_scope(scope_id).prepare(
                RuntimePrepareContextRequest.model_validate({
                    "query": "OpenAPI",
                    "assembly": {"sections": []},
                    "include_receipt": True,
                }),
                authorize_scopes=reject_referenced_scopes,
            )
            assert isolated.status == "empty" and isolated.receipt is not None

            async def unavailable_memory(*args, **kwargs):
                raise RuntimeError("Excluded Memory backend is unavailable")  # noqa: TRY003

            monkeypatch.setattr(ScopedAtomicMemory, "search", unavailable_memory)
            experience_only = await client.prepare_context(
                PrepareContextRequest.model_validate({
                    "scope_id": scope_id,
                    "query": "OpenAPI client",
                    "assembly": {"sections": [{"family": "experience", "limit": 2}]},
                })
            )
            assert experience_only.content is not None
            assert "## Experience" in experience_only.content and "## Memory" not in experience_only.content

    asyncio.run(scenario())


def test_topic_only_assembly_searches_current_scope_and_skips_other_families(tmp_path, monkeypatch):
    async def scenario():
        async with _server(tmp_path) as (runtime, _, client):
            shared = await client.create_scope(
                CreateScopeRequest(title="Shared", summary="Topic", idempotency_key="shared")
            )
            current = await client.create_scope(
                CreateScopeRequest(
                    title="Current", summary="Topic", idempotency_key="current", context_references=[shared.scope_id]
                )
            )
            await _seed_topics(
                BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'assembly.db'}")),
                [shared.scope_id, current.scope_id],
            )

            async def unavailable(*args, **kwargs):
                raise RuntimeError("Unselected backend is unavailable")  # noqa: TRY003

            monkeypatch.setattr(ScopedAtomicMemory, "search", unavailable)
            monkeypatch.setattr(runtime, "_experience_recall", unavailable)
            assert runtime.profiles is not None
            monkeypatch.setattr(runtime.profiles, "latest", unavailable)
            prepared = await client.prepare_context(
                PrepareContextRequest.model_validate({
                    "scope_id": current.scope_id,
                    "query": "OpenAPI client",
                    "assembly": {"sections": [{"family": "topic-memory", "limit": 8}]},
                })
            )
            assert prepared.content is not None
            assert prepared.content.count('family="topic-memory"') == 1
            assert f'Scope: "{current.scope_id}"' in prepared.content
            assert shared.scope_id not in prepared.content
            assert "## Memory" not in prepared.content and "## Experience" not in prepared.content
            assert "## Profile" not in prepared.content

    asyncio.run(scenario())


def test_assembly_path_reports_omissions_through_the_runtime_seam(tmp_path):
    async def scenario():
        async with _server(tmp_path) as (runtime, _transport, client):
            scope = await client.create_scope(
                CreateScopeRequest(title="Omissions", summary="Assembly omissions", idempotency_key="omissions")
            )
            await client.remember_memory(
                RememberMemoryRequest(scope_id=scope.scope_id, kind="fact", text="记忆🙂" * 500)
            )
            request = RuntimePrepareContextRequest.model_validate({
                "query": "记忆",
                "max_bytes": 760,
                "assembly": {"sections": [{"family": "memory", "limit": 8}]},
            })
            application = runtime.context.for_scope(scope.scope_id)
            async with runtime._scope_operation(scope.scope_id) as descriptor:
                build, _effort = await application._prepare_build(request, descriptor)

            assert build.context.status == "ready"
            assert build.omissions.truncated_items == 1
            assert build.omissions.dropped_items == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("max_entries", [1, 8, 9])
def test_configured_assembly_total_limit_applies_before_recall(tmp_path, monkeypatch, max_entries):
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_CONTEXT_ASSEMBLY_MAX_ENTRIES", str(max_entries))

    async def scenario():
        async with _server(tmp_path) as (runtime, transport, client):
            scope = await client.create_scope(
                CreateScopeRequest(title="Configured assembly", summary="Entry limit", idempotency_key="entry-limit")
            )
            for index in range(8):
                await client.remember_memory(
                    RememberMemoryRequest(
                        scope_id=scope.scope_id, kind="fact", text=f"OpenAPI assembly requirement number {index}."
                    )
                )
            profile = await transport.post(
                f"/v1/scopes/{scope.scope_id}/artifacts",
                json={"family": "profile", "content": {"content": "Prefers explicit verification."}},
            )
            assert profile.status_code == 201
            legacy = await client.prepare_context(
                PrepareContextRequest(scope_id=scope.scope_id, query="OpenAPI assembly")
            )
            assert legacy.content is not None and legacy.content.count('"artifact_ref"') == 8
            sections = [{"family": "profile", "limit": 1}, {"family": "memory", "limit": 1 if max_entries == 1 else 8}]
            request = PrepareContextRequest.model_validate({
                "scope_id": scope.scope_id,
                "query": "OpenAPI assembly",
                "assembly": {"sections": sections},
            })
            if max_entries >= 9:
                prepared = await client.prepare_context(request)
                assert prepared.content is not None
                assert prepared.content.count("Artifact: family=") == 9
                assert prepared.content.count('family="atomic-memory"') == 8
                assert prepared.content_bytes == len(prepared.content.encode("utf-8")) <= request.max_bytes
            else:

                async def unavailable(*args, **kwargs):
                    raise RuntimeError("Recall must not run for an oversized assembly")  # noqa: TRY003

                monkeypatch.setattr(ScopedAtomicMemory, "search", unavailable)
                assert runtime.profiles is not None
                monkeypatch.setattr(runtime.profiles, "latest", unavailable)
                rejected = await transport.post("/v1/context/prepare", json=request.model_dump(mode="json"))
                assert rejected.status_code == 422
                assert rejected.json()["error"]["code"] == "invalid_request"
                assert "OpenAPI assembly" not in rejected.text
                with pytest.raises(InvalidRuntimeRequestError, match="context-assembly-entry-limit"):
                    await runtime.context.for_scope(scope.scope_id).prepare(
                        RuntimePrepareContextRequest.model_validate({
                            "query": "OpenAPI assembly",
                            "assembly": {"sections": sections},
                        })
                    )

            empty = await client.prepare_context(
                PrepareContextRequest.model_validate({
                    "scope_id": scope.scope_id,
                    "query": "OpenAPI",
                    "assembly": {"sections": []},
                })
            )
            assert empty.status == "empty"

    asyncio.run(scenario())


def test_excluded_recall_source_failure_does_not_affect_selected_memory(tmp_path, monkeypatch):
    async def scenario():
        async with _server(tmp_path) as (runtime, transport, client):
            scope = await client.create_scope(
                CreateScopeRequest(
                    title="Assembly",
                    summary="Source exclusion",
                    idempotency_key="exclude",
                )
            )
            await client.remember_memory(
                RememberMemoryRequest(
                    scope_id=scope.scope_id,
                    kind="fact",
                    text="OpenAPI contract evidence.",
                )
            )

            async def unavailable(*args):
                raise RuntimeError("Excluded Experience backend is unavailable")  # noqa: TRY003

            monkeypatch.setattr(runtime, "_experience_recall", unavailable)
            monkeypatch.setattr(runtime, "_topic_memory_search", unavailable)
            result = await client.prepare_context(
                PrepareContextRequest.model_validate({
                    "scope_id": scope.scope_id,
                    "query": "OpenAPI",
                    "assembly": {
                        "sections": [{"family": "memory", "limit": 8}],
                    },
                })
            )
            assert result.content is not None and "OpenAPI contract evidence." in result.content
            assert "## Experience" not in result.content

            async def no_memory(*args, **kwargs):
                raise RuntimeError("Excluded Memory backend is unavailable")  # noqa: TRY003

            monkeypatch.setattr(ScopedAtomicMemory, "search", no_memory)
            empty = await transport.post(
                "/v1/context/prepare",
                json={
                    "scope_id": scope.scope_id,
                    "query": "OpenAPI",
                    "assembly": {"sections": []},
                },
            )
            assert empty.status_code == 200 and empty.json()["status"] == "empty"

    asyncio.run(scenario())


def test_profile_selection_reads_only_current_and_direct_scopes_without_search(tmp_path, monkeypatch):
    async def scenario():
        async with _server(tmp_path) as (runtime, transport, client):
            scopes = {}
            for name, references in [
                ("transitive", []),
                ("unrelated", []),
                ("shared", ["transitive"]),
                ("current", ["shared"]),
            ]:
                scope = await client.create_scope(
                    CreateScopeRequest(
                        title=name,
                        summary="Profile assembly scope",
                        idempotency_key=name,
                        context_references=[scopes[reference] for reference in references],
                    )
                )
                scopes[name] = scope.scope_id
                created = await transport.post(
                    f"/v1/scopes/{scope.scope_id}/artifacts",
                    json={"family": "profile", "content": {"content": f"{name} snapshot"}},
                )
                assert created.status_code == 201, created.text

            async def unavailable(*args, **kwargs):
                raise RuntimeError("Unselected search backend is unavailable")  # noqa: TRY003

            monkeypatch.setattr(ScopedAtomicMemory, "search", unavailable)
            monkeypatch.setattr(runtime, "_experience_recall", unavailable)
            monkeypatch.setattr(runtime, "_topic_memory_search", unavailable)
            assert runtime.profiles is not None
            monkeypatch.setattr(runtime.profiles, "generator", None)
            for limit, expected in [(1, ["current"]), (8, ["current", "shared"])]:
                result = await client.prepare_context(
                    PrepareContextRequest.model_validate({
                        "scope_id": scopes["current"],
                        "query": "a completely unrelated query",
                        "assembly": {
                            "sections": [{"family": "profile", "limit": limit}],
                            "show": ["recall_rank", "confidence"],
                        },
                    })
                )
                assert result.content is not None
                assert result.content.count('Artifact: family="profile"') == len(expected)
                for name in scopes:
                    assert (f"{name} snapshot" in result.content) == (name in expected)
                if limit == 8:
                    assert result.content.index("current snapshot") < result.content.index("shared snapshot")
                    assert 'Scope: "' + scopes["shared"] + '"' in result.content
                    assert "Recall rank: 2" in result.content
                assert "Confidence: unknown (not assessed)" in result.content
                assert "## Memory" not in result.content and "## Experience" not in result.content
                assert result.content_bytes == len(result.content.encode("utf-8"))

    asyncio.run(scenario())


def test_prepare_profile_uses_committed_head_across_review_and_replacement(tmp_path):
    class Generator:
        async def generate(self, value):
            return "Reviewed preference"

    async def scenario():
        async with _server(tmp_path) as (runtime, transport, client):
            scope = await client.create_scope(
                CreateScopeRequest(title="Profile", summary="Snapshot lifecycle", idempotency_key="profile")
            )
            path = f"/v1/scopes/{scope.scope_id}"
            request = PrepareContextRequest.model_validate({
                "scope_id": scope.scope_id,
                "query": "preferences",
                "assembly": {"sections": [{"family": "profile", "limit": 1}]},
            })
            assert (await client.prepare_context(request)).status == "empty"
            policy = await transport.put(
                path + "/profile-policy",
                json={"generation_enabled": True, "activation_mode": "review_required", "expected_version": 0},
            )
            assert policy.status_code == 200, policy.text
            assert runtime.profiles is not None
            runtime.profiles.generator = Generator()
            source = await transport.post(path + "/sources", json={"content": "Reviewed preference evidence"})
            assert source.status_code == 201, source.text
            pending = await transport.post("/v1/profile/flush", json={"scope_id": scope.scope_id})
            assert pending.status_code == 200 and pending.json()["status"] == "review_pending"
            assert (await client.prepare_context(request)).status == "empty"
            approved = await transport.post(
                "/v1/candidates/approve",
                json={
                    "scope_id": scope.scope_id,
                    "candidate_id": pending.json()["candidate_id"],
                    "expected_version": 1,
                },
            )
            assert approved.status_code == 200, approved.text
            first = await client.prepare_context(request)
            assert first.content is not None and "Reviewed preference" in first.content
            assert 'family="profile", id="profile", revision=1' in first.content

            current = await transport.get(path + "/artifacts/profile/profile")
            replaced = await transport.put(
                path + "/artifacts/profile/profile",
                headers={"If-Match": current.headers["ETag"]},
                json={"content": {"content": "Updated preference"}},
            )
            assert replaced.status_code == 200, replaced.text
            latest = await client.prepare_context(request)
            assert latest.content is not None and "Updated preference" in latest.content
            assert "Reviewed preference" not in latest.content
            assert 'family="profile", id="profile", revision=2' in latest.content
            exact = await transport.get(path + "/artifacts/profile/profile/revisions/1")
            assert exact.json()["content"]["content"].strip() == "Reviewed preference"

            source = await transport.post(path + "/sources", json={"content": "Another review window"})
            assert source.status_code == 201
            pending = await transport.post("/v1/profile/flush", json={"scope_id": scope.scope_id})
            assert pending.status_code == 200 and pending.json()["status"] == "review_pending"
            assert (await client.prepare_context(request)).content == latest.content

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "assembly",
    [
        None,
        {"sections": [{"family": "experience", "limit": 3}]},
        {"sections": [{"family": "profile", "limit": 1}, {"family": "profile", "limit": 1}]},
        {"sections": [{"family": "profile", "limit": 9}]},
        {"sections": [{"family": "profile", "limit": 8}, {"family": "memory", "limit": 1}]},
        {"sections": [{"family": "topic-memory", "limit": 9}]},
        {"sections": [{"family": "topic-memory", "limit": 8}, {"family": "profile", "limit": 1}]},
        {"sections": [{"family": "topic-memory", "limit": 1}, {"family": "topic-memory", "limit": 1}]},
        {"sections": [{"family": "memory", "limit": 1}, {"family": "memory", "limit": 1}]},
        {"sections": [{"family": "memory", "limit": 8}, {"family": "experience", "limit": 1}]},
        {"show": ["confidence", "confidence"]},
        {"show": ["score"]},
        {"format": "json"},
        {"sort_by": "confidence"},
    ],
)
def test_http_rejects_invalid_assembly_without_echoing_inputs(tmp_path, assembly):
    async def scenario():
        async with _server(tmp_path) as (_, transport, client):
            scope = await client.create_scope(
                CreateScopeRequest(
                    title="Assembly",
                    summary="Request validation",
                    idempotency_key="invalid",
                )
            )
            response = await transport.post(
                "/v1/context/prepare",
                json={
                    "scope_id": scope.scope_id,
                    "query": "private-query-text",
                    "assembly": assembly,
                },
            )
            assert response.status_code == 422
            assert response.json()["error"]["code"] == "invalid_request"
            assert "private-query-text" not in response.text

    asyncio.run(scenario())
