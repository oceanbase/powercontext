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
import json
from pathlib import Path

import aiosqlite
import httpx
import pytest
from pydantic import JsonValue, SecretStr
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy.exc import IntegrityError

from powercontext.builtin.artifacts.memory import MemoryExtractionProfile, memory_extraction_instructions
from powercontext.builtin.artifacts.prompt import GeneratePromptDemonstrations, SystemPromptEntry
from powercontext.builtin.inference import InvalidInferenceOutputError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.tables import ARTIFACTS_TABLE
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime import BuiltinConfig, InferenceConfig, open_builtin_runtime
from powercontext.builtin.runtime.config import RuntimeConfig
from powercontext.builtin.scope import ScopeDraft
from powercontext.client import PowerContextClient, ServerResponseError
from powercontext.http import (
    CreateArtifactRequest,
    CreateScopeRequest,
    CreateSourceRequest,
    FlushMemoryRequest,
    FlushProfileRequest,
    GeneratePromptDemonstrationsRequest,
    ListArtifactRevisionsRequest,
    ListMemoryEntriesRequest,
    PutProfilePolicyRequest,
    ReplaceArtifactRequest,
)
from powercontext.server.factory import create_server_app
from powercontext.server.logging import JsonFormatter
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, McpConfig, ServerSettings


def _content(instructions: str = "", *, mode: str = "auto") -> dict[str, JsonValue]:
    return {
        "schema_version": "powercontext.prompt.v1",
        "mode": mode,
        "instructions": instructions,
        "demonstrations": [],
    }


@pytest.mark.parametrize("profile", list(MemoryExtractionProfile))
def test_prompt_configuration_previews_defaults_without_inference(
    tmp_path: Path, profile: MemoryExtractionProfile
) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'preview.db'}"),
            runtime=RuntimeConfig(memory_extraction_profile=profile),
            mcp=McpConfig(enabled=False),
        ),
    )

    async def scenario() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as transport,
        ):
            created = await transport.post(
                "/v1/scopes",
                json={"title": "Preview", "summary": "Default prompt preview", "idempotency_key": "preview"},
            )
            assert created.status_code == 201
            scope = created.json()["scope_id"]
            response = await transport.get(f"/v1/scopes/{scope}/prompts/memory.extract")
            assert response.status_code == 200
            value = response.json()
            assert value["mode"] == "auto"
            assert value["status"] == "disabled"
            assert value["artifact"] is None and value["artifact_etag"] is None
            assert value["effective"] == {"instructions": memory_extraction_instructions(profile), "demonstrations": []}
            assert value["builtin"]["instructions"] == value["effective"]["instructions"]
            assert value["builtin"]["profile"] == profile.value
            assert response.headers["cache-control"] == "no-store"
            records = await transport.get(f"/v1/scopes/{scope}/artifacts/prompt")
            assert records.json()["items"] == []
            assert (await transport.get("/v1/scopes/missing/prompts/memory.extract")).status_code == 404

    asyncio.run(scenario())


def test_deployment_assignment_does_not_enable_legacy_memory_extract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_calls: list[object] = []

    def respond(messages, info) -> ModelResponse:
        model_calls.append(messages)
        return ModelResponse(parts=[TextPart("ok")])

    model = FunctionModel(respond)

    async def open_model(*args, **kwargs):
        return model, model

    monkeypatch.setattr("powercontext.builtin.runtime.composition._open_pydantic_ai_model", open_model)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'deployment-prompts.db'}"),
            inference=InferenceConfig(generation_model="test:prompt"),
            runtime=RuntimeConfig(memory_rerank_enabled=True),
            system_prompts={
                "team": SystemPromptEntry(
                    version=2,
                    keys={
                        "memory.extract": "Legacy extraction guidance.",
                        "memory.rerank": "Deployment rerank guidance.",
                        "experience.incubate": "Deployment incubation guidance.",
                        "experience.generate": "Deployment experience guidance.",
                        "skill.generate": "Deployment skill guidance.",
                        "handoff.generate": "Deployment handoff guidance.",
                    },
                )
            },
            mcp=McpConfig(enabled=False),
        )
    )

    async def scenario() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as transport,
        ):
            startup_calls = len(model_calls)
            created = await transport.post(
                "/v1/scopes",
                json={"title": "Deployment guidance", "summary": "Prompt capabilities", "idempotency_key": "guide"},
            )
            assert created.status_code == 201, created.text
            root = f"/v1/scopes/{created.json()['scope_id']}"
            assigned = await transport.put(
                f"{root}/prompt-assignment", json={"entry_id": "team", "expected_revision": 0}
            )
            assert assigned.status_code == 200, assigned.text
            assert assigned.json() == {"entry_id": "team", "revision": 1}
            legacy = await transport.get(f"{root}/prompts/memory.extract")
            assert legacy.status_code == 200, legacy.text
            assert legacy.json()["status"] == "disabled"
            assert legacy.json()["reason"] == "provider_not_configured"
            assert "system_prompt_id" not in legacy.json()
            rerank = await transport.get(f"{root}/prompts/memory.rerank")
            assert rerank.status_code == 200, rerank.text
            assert rerank.json()["status"] == "supported"
            assert rerank.json()["system_prompt_id"] == "team"
            assert rerank.json()["system_prompt_version"] == 2
            assert len(model_calls) == startup_calls

    asyncio.run(scenario())


@pytest.mark.parametrize("access_mode", ["disabled", "enforced"])
def test_prompt_publication_is_rejected_without_target_state(tmp_path: Path, access_mode: str) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'publication.db'}"),
            inference=InferenceConfig(generation_model="test"),
            auth=BearerAuthConfig(
                enabled=access_mode == "enforced",
                token=SecretStr("prompt-test-token") if access_mode == "enforced" else None,
            ),
            access=AccessControlConfig.model_validate({"mode": access_mode}),
            mcp=McpConfig(enabled=False),
        ),
    )

    async def scenario() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers={"Authorization": "Bearer prompt-test-token"},
            ) as transport,
        ):
            scopes = []
            for label in ("Source", "Target"):
                response = await transport.post(
                    "/v1/scopes",
                    json={"title": label, "summary": "Prompt publication", "idempotency_key": label},
                )
                assert response.status_code == 201, response.text
                scopes.append(response.json()["scope_id"])
            source_scope, target_scope = scopes
            content = _content("Keep stable preferences.", mode="custom")
            created = await transport.post(
                f"/v1/scopes/{source_scope}/artifacts",
                json={"family": "prompt", "prompt_key": "atomic_memory.extract", "content": content},
            )
            assert created.status_code == 201, created.text
            publication = {
                "source": {
                    "scope_id": source_scope,
                    "artifact": {"family": "prompt", "artifact_id": "atomic_memory.extract", "revision": 1},
                },
                "target_scope_id": target_scope,
                "idempotency_key": "publish-prompt",
            }
            for _ in range(2):
                rejected = await transport.post("/v1/artifact-publications", json=publication)
                assert rejected.status_code == 422, rejected.text
                assert rejected.json()["error"]["code"] == "artifact_publication_unsupported"
                assert rejected.json()["error"]["details"] == {"family": "prompt"}
            records = await transport.get(f"/v1/scopes/{target_scope}/artifacts/prompt")
            assert records.status_code == 200, records.text
            assert records.json()["items"] == []
            configuration = await transport.get(f"/v1/scopes/{target_scope}/prompts/atomic_memory.extract")
            assert configuration.status_code == 200, configuration.text
            assert configuration.json()["mode"] == "auto"
            assert configuration.json()["artifact"] is None

            created = await transport.post(
                f"/v1/scopes/{target_scope}/artifacts",
                json={"family": "prompt", "prompt_key": "atomic_memory.extract", "content": content},
            )
            assert created.status_code == 201, created.text
            assert created.json()["artifact_id"] == "atomic_memory.extract"
            updated_content = _content("Keep explicit long-term preferences.", mode="custom")
            replaced = await transport.put(
                f"/v1/scopes/{target_scope}/artifacts/prompt/atomic_memory.extract",
                headers={"If-Match": '"revision:1"'},
                json={"content": updated_content},
            )
            assert replaced.status_code == 200, replaced.text
            assert replaced.json()["revision"] == 2
            rejected = await transport.post("/v1/artifact-publications", json=publication)
            assert rejected.status_code == 422, rejected.text
            configuration = await transport.get(f"/v1/scopes/{target_scope}/prompts/atomic_memory.extract")
            assert configuration.status_code == 200, configuration.text
            assert configuration.json()["mode"] == "custom"
            assert configuration.json()["artifact"]["revision"] == 2
            assert configuration.json()["effective"]["instructions"] == updated_content["instructions"]
            records = await transport.get(f"/v1/scopes/{target_scope}/artifacts/prompt")
            assert records.status_code == 200, records.text
            assert [item["artifact_id"] for item in records.json()["items"]] == ["atomic_memory.extract"]

    asyncio.run(scenario())


@pytest.mark.parametrize("access_mode", ["disabled", "enforced"])
def test_prompt_http_history_generation_and_scoped_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, access_mode: str
) -> None:
    token = "prompt-test-token"  # noqa: S105 - disposable test credential

    probe_request = GeneratePromptDemonstrationsRequest(
        instructions="Keep durable topic probes.", demonstration_count=1
    )

    def respond(messages, info) -> ModelResponse:
        request = next(
            json.loads(part.content)
            for message in reversed(messages)
            for part in message.parts
            if isinstance(part, UserPromptPart) and isinstance(part.content, str)
        )
        if "demonstration_count" in request:
            if request["instructions"] == probe_request.instructions:
                demonstration = {
                    "input": {
                        "evidence": [{"evidence_id": "e1", "source_type": "content", "content": "Ports are checked."}]
                    },
                    "expected_output": {"probes": [{"query": "port checks", "evidence_ids": ["e1"]}]},
                }
            else:
                demonstration = {
                    "input": {"evidence": []},
                    "expected_output": {"candidates": []},
                }
            value = {"demonstrations": [demonstration for _ in range(request["demonstration_count"])]}
        elif "proposal" in request:
            proposal = request["proposal"]
            value = {
                "action": "create",
                "compared_ids": [item["item_id"] for item in request["related"]],
                "content": {"kind": proposal["kind"], "text": proposal["text"], "description": "Scoped preference"},
                "evidence_ids": proposal["evidence_ids"],
                "reason": "Retain the independently scoped preference.",
            }
        elif "sources" in request:
            assert (
                info.instructions.index("from assistant responses, tool output, and quoted material")
                < info.instructions.index("PROFILE_DEPLOYMENT_RULE")
                < info.instructions.index("PROFILE_ALPHA_RULE")
            )
            assert "[Reference Topics]" not in info.instructions
            value = {"content": "# Profile\n\n- Custom profile guidance applied."}
        else:
            text = "Scope Alpha preference." if "Alpha rule." in info.instructions else "Scope Beta preference."
            value = {
                "candidates": [
                    {
                        "kind": "preference",
                        "text": text,
                        "description": "Scoped preference",
                        "evidence_ids": [request["evidence"][0]["evidence_id"]],
                    }
                ]
            }
        return ModelResponse(parts=[TextPart(json.dumps(value))])

    model = FunctionModel(respond)

    async def open_model(*args, **kwargs):
        return model, model

    monkeypatch.setattr("powercontext.builtin.runtime.composition._open_pydantic_ai_model", open_model)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'prompts.db'}"),
            inference=InferenceConfig(generation_model="test:prompt"),
            system_prompts={
                "personal": SystemPromptEntry(
                    version=2,
                    keys={
                        "atomic_memory.extract": "Private deployment guidance.",
                        "profile.generate": "PROFILE_DEPLOYMENT_RULE: Prioritize collaboration preferences.",
                    },
                )
            },
            auth=BearerAuthConfig(
                enabled=access_mode == "enforced", token=SecretStr(token) if access_mode == "enforced" else None
            ),
            access=AccessControlConfig.model_validate({"mode": access_mode}),
            mcp=McpConfig(enabled=False),
        )
    )

    async def scenario() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers={"Authorization": "Bearer prompt-test-token"},
            ) as transport,
        ):
            client = PowerContextClient(
                "http://testserver", token=token, http_client=transport, trust_transport_security=True
            )
            scopes = [
                (
                    await client.create_scope(
                        CreateScopeRequest(
                            title=label, summary="Prompt integration test", idempotency_key=f"prompt-{label}"
                        )
                    )
                ).scope_id
                for label in ("Alpha", "Beta")
            ]
            capabilities = (await transport.get("/v1/capabilities")).json()
            assert len(capabilities["prompts"]) == 16
            assert capabilities["prompts"]["profile.generate"]["status"] == "supported"
            assert capabilities["prompts"]["atomic_memory.extract"]["status"] == "supported"
            scope = scopes[0]
            response = await transport.get(f"/v1/scopes/{scope}/prompts/atomic_memory.extract")
            assert response.status_code == 200, response.text
            assert {"system_prompt_id", "system_prompt_version"}.isdisjoint(response.json())
            initial = await client.get_prompt_configuration(scope, "atomic_memory.extract")
            assert initial.mode == "auto" and initial.artifact is None
            assert initial.effective is not None and initial.builtin is not None
            assert initial.effective.instructions == initial.builtin.instructions
            assignment_path = f"/v1/scopes/{scope}/prompt-assignment"
            assert (await transport.get(assignment_path)).json() == {"entry_id": None, "revision": 0}
            assigned = await transport.put(assignment_path, json={"entry_id": "personal", "expected_revision": 0})
            assert assigned.status_code == 200, assigned.text
            assert assigned.json() == {"entry_id": "personal", "revision": 1}
            stale_assignment = await transport.put(assignment_path, json={"entry_id": None, "expected_revision": 0})
            assert stale_assignment.status_code == 409, stale_assignment.text
            bound_auto = await client.get_prompt_configuration(scope, "atomic_memory.extract")
            assert (bound_auto.system_prompt_id, bound_auto.system_prompt_version) == ("personal", 2)
            assert bound_auto.effective is None
            assert "Private deployment guidance." not in bound_auto.model_dump_json()
            assert (await transport.get(f"/v1/scopes/{scopes[1]}/prompt-assignment")).json() == {
                "entry_id": None,
                "revision": 0,
            }
            for scoped, label in zip(scopes, ("Alpha", "Beta"), strict=True):
                created = await client.create_artifact(
                    scoped,
                    CreateArtifactRequest.model_validate({
                        "family": "prompt",
                        "prompt_key": "atomic_memory.extract",
                        "content": _content(f"{label} rule.", mode="custom"),
                    }),
                )
                assert created.artifact_id == "atomic_memory.extract"
                assert created.revision == 1
                configuration = await client.get_prompt_configuration(scoped, "atomic_memory.extract")
                assert configuration.mode == "custom" and configuration.artifact is not None
                assert configuration.artifact.revision == 1
                assert configuration.artifact_etag == '"revision:1"'
                assert configuration.effective is not None
                assert configuration.effective.instructions == f"{label} rule."
                assert configuration.builtin == initial.builtin
            before = await client.get_artifact(scope, "prompt", "atomic_memory.extract")
            assert before is not None
            generated = await client.generate_prompt_demonstrations(
                scope,
                "atomic_memory.extract",
                GeneratePromptDemonstrationsRequest(instructions="Keep stable preferences.", demonstration_count=2),
            )
            assert len(generated.demonstrations) == 2
            assert await client.get_artifact(scope, "prompt", "atomic_memory.extract") == before
            assert capabilities["prompts"]["topic_memory.probe"]["status"] == "supported"
            topic_generated = await client.generate_prompt_demonstrations(scope, "topic_memory.probe", probe_request)
            assert topic_generated.prompt_key == "topic_memory.probe"
            assert len(topic_generated.demonstrations) == 1
            assert topic_generated.demonstrations[0].expected_output["probes"][0]["evidence_ids"] == ["e1"]
            with pytest.raises(ServerResponseError) as duplicate:
                await client.create_artifact(
                    scope,
                    CreateArtifactRequest.model_validate({
                        "family": "prompt",
                        "prompt_key": "atomic_memory.extract",
                        "content": _content(),
                    }),
                )
            assert duplicate.value.status_code == 409

            for scoped in scopes:
                await client.create_source(scoped, CreateSourceRequest(content="I prefer reproducible builds."))
                flushed = await client.flush_memory(FlushMemoryRequest(scope_id=scoped))
                assert flushed.memory is None
                assert flushed.processed_source_count == 1
                entries = await client.list_memory_entries(ListMemoryEntriesRequest(scope_id=scoped))
                assert len(entries.entries) == 1
                ref = entries.entries[0].artifact
                memory = await client.get_artifact_revision(scoped, ref.family, ref.artifact_id, ref.revision)
                assert memory is not None
                assert any(
                    ref.family == "prompt" and ref.artifact_id == "atomic_memory.extract" and ref.revision == 1
                    for ref in memory.artifacts
                )

            profile_prompt = await client.create_artifact(
                scope,
                CreateArtifactRequest.model_validate({
                    "family": "prompt",
                    "prompt_key": "profile.generate",
                    "content": _content("PROFILE_ALPHA_RULE: Keep only lasting preferences.", mode="custom"),
                }),
            )
            assert profile_prompt.artifact_id == "profile.generate"
            await client.put_profile_policy(
                scope,
                PutProfilePolicyRequest(generation_enabled=True, expected_version=0),
            )
            profile_flush = await client.flush_profile(FlushProfileRequest(scope_id=scope))
            assert profile_flush.status == "updated"
            profile_artifact = await client.get_artifact(scope, "profile", "profile")
            assert profile_artifact is not None
            assert profile_artifact.content["content"] == "# Profile\n\n- Custom profile guidance applied.\n"
            assert any(
                ref.family == "prompt"
                and ref.artifact_id == profile_prompt.artifact_id
                and ref.revision == profile_prompt.revision
                for ref in profile_artifact.artifacts
            )

            auto = await client.replace_artifact(
                scope,
                "prompt",
                "atomic_memory.extract",
                ReplaceArtifactRequest.model_validate({"content": _content()}),
                expected_etag='"revision:1"',
            )
            assert auto.revision == 2
            auto_configuration = await client.get_prompt_configuration(scope, "atomic_memory.extract")
            assert auto_configuration.mode == "auto" and auto_configuration.artifact is not None
            assert auto_configuration.artifact.revision == 2
            assert auto_configuration.effective is None
            assert (auto_configuration.system_prompt_id, auto_configuration.system_prompt_version) == ("personal", 2)
            assert auto_configuration.artifact_etag == '"revision:2"'
            with pytest.raises(ServerResponseError) as stale:
                await client.replace_artifact(
                    scope,
                    "prompt",
                    "atomic_memory.extract",
                    ReplaceArtifactRequest.model_validate({"content": before.content}),
                    expected_etag='"revision:1"',
                )
            assert stale.value.status_code == 412
            restored = await client.replace_artifact(
                scope,
                "prompt",
                "atomic_memory.extract",
                ReplaceArtifactRequest.model_validate({"content": before.content}),
                expected_etag='"revision:2"',
            )
            assert restored.revision == 3
            assert restored.content_digest == before.content_digest
            restored_configuration = await client.get_prompt_configuration(scope, "atomic_memory.extract")
            assert restored_configuration.artifact is not None and restored_configuration.artifact.revision == 3
            assert restored_configuration.effective is not None
            assert restored_configuration.effective.instructions == "Alpha rule."
            assert (restored_configuration.system_prompt_id, restored_configuration.system_prompt_version) == (
                "personal",
                2,
            )
            assert "Private deployment guidance." not in restored_configuration.model_dump_json()
            assert restored_configuration.builtin == initial.builtin
            page = await client.list_artifact_revisions(
                scope, "prompt", "atomic_memory.extract", ListArtifactRevisionsRequest(limit=1)
            )
            assert [item.revision for item in page.items] == [3]
            assert page.next_cursor is not None
            assert "content" not in page.items[0].model_dump()
            tail = await client.list_artifact_revisions(
                scope, "prompt", "atomic_memory.extract", ListArtifactRevisionsRequest(cursor=page.next_cursor)
            )
            assert [item.revision for item in tail.items] == [2, 1]
            with pytest.raises(ServerResponseError) as wrong_scope:
                await client.list_artifact_revisions(
                    scopes[1], "prompt", "atomic_memory.extract", ListArtifactRevisionsRequest(cursor=page.next_cursor)
                )
            assert wrong_scope.value.status_code == 400
            other_scope_prompt = await client.get_artifact(scopes[1], "prompt", "atomic_memory.extract")
            assert other_scope_prompt is not None and other_scope_prompt.revision == 1
            cleared = await transport.put(assignment_path, json={"entry_id": None, "expected_revision": 1})
            assert cleared.status_code == 200, cleared.text
            assert cleared.json() == {"entry_id": None, "revision": 2}
            unbound = await client.get_prompt_configuration(scope, "atomic_memory.extract")
            assert unbound.system_prompt_id is None
            assert unbound.artifact == restored_configuration.artifact
            assert (
                await transport.post(
                    f"/v1/scopes/{scope}/prompts/atomic_memory.extract/demonstrations",
                    json={"instructions": "valid", "demonstration_count": 21},
                )
            ).status_code == 422
            assert (
                await transport.post(
                    "/v1/scopes/missing/prompts/atomic_memory.extract/demonstrations",
                    json={"instructions": "valid", "demonstration_count": 1},
                )
            ).status_code == 404

    asyncio.run(scenario())


def test_prompt_demonstration_schema_failure_is_safe_and_unsaved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def respond(messages, info) -> ModelResponse:
        return ModelResponse(parts=[TextPart('{"demonstrations": [], "raw": "private-model-output"}')])

    model = FunctionModel(respond)

    async def open_model(*args, **kwargs):
        return model, model

    monkeypatch.setattr("powercontext.builtin.runtime.composition._open_pydantic_ai_model", open_model)

    async def scenario() -> None:
        async with open_builtin_runtime(
            BuiltinConfig(
                database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'prompt-diagnostics.db'}"),
                inference=InferenceConfig(generation_model="test:prompt"),
            ),
        ) as runtime:
            assert runtime.scopes is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Prompt diagnostics", summary="Generate demonstrations", idempotency_key="prompt-diag")
            )
            prompts = runtime.prompts.for_scope(scope.scope_id)
            key = "atomic_memory.extract"
            with pytest.raises(InvalidInferenceOutputError):
                await prompts.generate_demonstrations(
                    key, GeneratePromptDemonstrations(instructions="private-demo-guidance", demonstration_count=2)
                )
            (failure,) = [
                record for record in caplog.records if getattr(record, "event", None) == "artifact.operation.failed"
            ]
            fields = vars(failure)
            assert (fields["family"], fields["operation"], fields["scope"]) == (
                "prompt",
                "prompt.generate_demonstrations",
                scope.scope_id,
            )
            assert (fields["processing_stage"], fields["failure_reason"]) == ("output_parsing", "schema_invalid")
            assert failure.exc_info is None
            assert "private-demo-guidance" not in repr(vars(failure))
            assert "private-model-output" not in repr(vars(failure))
            assert (await prompts.read_configuration(key)).artifact is None

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["create", "replace"])
def test_prompt_write_reports_database_failure_and_rolls_back(
    operation: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        db_path = tmp_path / "prompt-write.db"
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"))
        ) as runtime:
            assert runtime.scopes is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Prompt write diagnostics", summary="Publish Prompt", idempotency_key="prompt-write")
            )
            records = runtime.records.for_scope(scope.scope_id)
            key = "atomic_memory.extract"
            if operation == "replace":
                await records.create_artifact("prompt", ArtifactWrite(content=_content(), prompt_key=key))

            async with aiosqlite.connect(db_path) as connection:
                await connection.execute(
                    f"CREATE TRIGGER reject_prompt_revision BEFORE INSERT ON {ARTIFACTS_TABLE.name} "
                    "BEGIN SELECT RAISE(ABORT, 'private-driver-detail'); END"
                )

            async def write() -> None:
                payload = _content()
                if operation == "create":
                    await records.create_artifact("prompt", ArtifactWrite(content=payload, prompt_key=key))
                else:
                    await records.replace_artifact("prompt", key, '"revision:1"', ArtifactWrite(content=payload))

            with pytest.raises(IntegrityError, match="private-driver-detail"):
                await write()
            (record,) = [item for item in caplog.records if getattr(item, "event", None) == "artifact.operation.failed"]
            rendered = JsonFormatter().format(record)
            fields = json.loads(rendered)
            assert (fields["family"], fields["operation"], fields["scope"]) == (
                "prompt",
                f"prompt.{operation}",
                scope.scope_id,
            )
            assert fields["processing_stage"] == "persistence"
            assert fields["failure_reason"] == "storage_failure"
            assert fields["failure_location"] == f"prompt-{operation}-storage"
            assert fields["exception_type"] == fields["cause_exception_type"] == "IntegrityError"
            assert "private-driver-detail" not in rendered
            assert "exception" not in fields

            async with aiosqlite.connect(db_path) as connection:
                await connection.execute("DROP TRIGGER reject_prompt_revision")
            await write()
            current = await records.get_artifact("prompt", key)
            assert current.revision == (1 if operation == "create" else 2)

    asyncio.run(scenario())
