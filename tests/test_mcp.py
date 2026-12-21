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
import logging
import os
import re
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self, TypeVar

import httpx
from fastapi import Request
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from jsonschema import Draft202012Validator

from powercontext.builtin.runtime.atomic_memory import AtomicMemoryPage
from powercontext.server.access import HttpAccessLogMiddleware
from powercontext.server.app import create_app
from powercontext.server.context import is_internal_bridge
from powercontext.server.mcp import create_mcp_server, mount_mcp

ResultT = TypeVar("ResultT")


def test_mcp_guidance_is_visible_without_loading_a_skill() -> None:
    async def inspect() -> tuple[str, list[Any]]:
        async with Client(create_mcp_server(create_app())) as client:
            assert client.initialize_result is not None
            return client.initialize_result.instructions or "", await client.list_tools()

    guidance, tools = asyncio.run(inspect())
    assert guidance
    names = {tool.name for tool in tools}
    referenced_names = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", guidance))
    assert referenced_names - {"state_version", "merged_into_id", "expected_revision", "status_code"} <= names
    if directory := os.environ.get("POWERCONTEXT_GUIDANCE_EXPORT"):
        root = Path(__file__).parents[1]
        for host in ("codex", "claude-code", "workbuddy", "agent-plugin", "minimax"):
            plugin = root / "integrations" / host
            plugin /= "powercontext" if host == "agent-plugin" else "plugins/powercontext"
            name = "powercontext-project-context"
            content = (plugin / f"skills/{name}/SKILL.md").read_text(encoding="utf-8")
            catalog = {
                "host": host,
                "guidance": guidance,
                "tools": [
                    {"name": tool.name, "description": tool.description, "parameters": tool.inputSchema}
                    for tool in tools
                ],
                "skill": {"name": name, "content": content},
            }
            (Path(directory) / f"{host}.json").write_text(json.dumps(catalog, indent=2), encoding="utf-8")


def test_mcp_guidance_and_tool_descriptions_fit_host_limits() -> None:
    # Hosts keep only the beginning of longer text: OpenClaw keeps the first 2,000 characters of
    # server instructions, Claude Code 2,048 (2.1.277) or 4,096 (2.1.337), and Claude Code is reported
    # to cut tool descriptions at 2,048.
    async def inspect() -> tuple[str, list[Any]]:
        async with Client(create_mcp_server(create_app())) as client:
            assert client.initialize_result is not None
            return client.initialize_result.instructions or "", await client.list_tools()

    guidance, tools = asyncio.run(inspect())
    assert len(guidance) <= 2000
    assert {tool.name: len(tool.description or "") for tool in tools if len(tool.description or "") > 2048} == {}


def run_async(operation: Callable[[], Coroutine[Any, Any, ResultT]]) -> ResultT:
    return asyncio.run(operation())


def test_capture_tools_report_the_effective_content_limit() -> None:
    app = create_app()
    app.state.source_content_max_chars = 64

    async def inspect() -> dict[str, Any]:
        async with Client(create_mcp_server(app)) as client:
            return {tool.name: tool.inputSchema for tool in await client.list_tools()}

    schemas = asyncio.run(inspect())
    assert schemas["capture_content_source"]["properties"]["content"]["maxLength"] == 64
    assert schemas["capture_working_note"]["properties"]["content"]["maxLength"] == 64


def test_mcp_exposes_only_data_plane_and_integration_control_operations() -> None:
    async def inspect_components() -> tuple[list[str], int, int]:
        async with Client(create_mcp_server(create_app())) as client:
            tools = await client.list_tools()
            resources = await client.list_resources()
            prompts = await client.list_prompts()
        return [tool.name for tool in tools], len(resources), len(prompts)

    tool_names, resource_count, prompt_count = run_async(inspect_components)

    # Plugin tools are named <plugin>__<handler>; no built-in name may take that form.
    assert not [name for name in tool_names if "__" in name]
    assert set(tool_names) == {
        "pc_source_add",
        "pc_source_runners",
        "pc_source_status",
        "pc_source_target_delete",
        "pc_source_target_transfer",
        "pc_source_target_set_enabled",
        "generate_experience",
        "get_experience",
        "propose_experience",
        "generate_skill",
        "get_skill",
        "propose_skill",
        "list_managed_skills",
        "scan_external_skills",
        "list_external_skills",
        "resolve_external_skill",
        "import_external_skill",
        "activate_handoff",
        "acknowledge_handoff",
        "approve_candidate",
        "capture_content_source",
        "capture_working_note",
        "clear_scope_binding",
        "commit_handoff",
        "continue_handoff",
        "prepare_handoff_hint",
        "create_scope",
        "create_work_contract",
        "finalize_handoff",
        "get_candidate",
        "get_candidate_history",
        "get_artifact",
        "get_artifact_revision",
        "replace_artifact",
        "get_atomic_memory_state",
        "list_atomic_memories",
        "get_recall_manifest",
        "search_atomic_memory",
        "merge_atomic_memories",
        "change_atomic_memory_lifecycle",
        "preview_atomic_memory_restoration",
        "restore_atomic_memory",
        "get_memory_entry",
        "get_topic_memory",
        "get_scope",
        "handoff_current_work",
        "create_dream_run",
        "get_dream_run",
        "list_dream_runs",
        "list_candidates",
        "list_memory_entries",
        "list_scopes",
        "publish_artifact",
        "query_code",
        "reject_candidate",
        "record_task_outcome",
        "resolve_scope_binding",
        "remember_memory",
        "revise_candidate",
        "search_memory",
        "search_topic_memory",
        "set_scope_binding",
    }
    assert resource_count == 0
    assert prompt_count == 0


def test_mcp_memory_reads_are_read_only_and_flush_is_excluded() -> None:
    async def inspect_annotations() -> dict[str, Any]:
        async with Client(create_mcp_server(create_app())) as client:
            return {tool.name: tool.annotations for tool in await client.list_tools()}

    tools = run_async(inspect_annotations)

    assert "flush_topic_memory" not in tools
    assert {"get_memory_capacity", "revise_memory_entry", "retire_memory_entry"}.isdisjoint(tools)
    for name in (
        "search_topic_memory",
        "get_topic_memory",
        "search_memory",
        "list_memory_entries",
        "get_memory_entry",
        "get_artifact",
        "get_artifact_revision",
        "get_atomic_memory_state",
        "list_atomic_memories",
        "get_recall_manifest",
        "search_atomic_memory",
        "preview_atomic_memory_restoration",
    ):
        annotations = tools[name]
        assert annotations is not None
        assert annotations.readOnlyHint is True
        assert annotations.destructiveHint is False
        assert annotations.idempotentHint is True
        assert annotations.openWorldHint is False


def test_mcp_full_profile_tools_describe_read_and_write_effects() -> None:
    async def inspect_annotations() -> dict[str, Any]:
        async with Client(create_mcp_server(create_app())) as client:
            return {tool.name: tool.annotations for tool in await client.list_tools()}

    annotations = run_async(inspect_annotations)
    reads = {"get_experience", "get_skill", "list_managed_skills", "list_external_skills", "resolve_external_skill"}
    writes = {
        "generate_experience",
        "propose_experience",
        "generate_skill",
        "propose_skill",
        "scan_external_skills",
        "import_external_skill",
    }
    for name in reads | writes:
        hints = annotations[name]
        assert hints is not None
        assert hints.readOnlyHint is (name in reads)
        assert hints.idempotentHint is (name in reads)
        assert hints.destructiveHint is False
        assert hints.openWorldHint is ("external" in name)


def test_mcp_exposes_read_only_handoff_report_tools_only_when_feature_routes_are_enabled() -> None:
    async def inspect_components() -> dict[str, Any]:
        async with Client(create_mcp_server(create_app(handoff_report_enabled=True))) as client:
            return {tool.name: tool.annotations for tool in await client.list_tools()}

    tools = run_async(inspect_components)

    assert "get_handoff_report" in tools
    report = tools["get_handoff_report"]
    assert report is not None
    assert report.readOnlyHint is True
    assert report.destructiveHint is False
    assert report.idempotentHint is True
    assert report.openWorldHint is False


def test_mcp_describes_handoff_tool_side_effects_for_host_approval() -> None:
    async def inspect_annotations() -> dict[str, Any]:
        async with Client(create_mcp_server(create_app())) as client:
            return {
                tool.name: tool.annotations
                for tool in await client.list_tools()
                if tool.name in {"handoff_current_work", "commit_handoff", "continue_handoff"}
            }

    annotations = run_async(inspect_annotations)

    prepare = annotations["handoff_current_work"]
    assert prepare is not None
    assert prepare.readOnlyHint is False
    assert prepare.destructiveHint is False
    assert prepare.idempotentHint is False
    assert prepare.openWorldHint is False

    commit = annotations["commit_handoff"]
    assert commit is not None
    assert commit.readOnlyHint is False
    assert commit.destructiveHint is False
    assert commit.idempotentHint is True
    assert commit.openWorldHint is False

    resolve = annotations["continue_handoff"]
    assert resolve is not None
    assert resolve.readOnlyHint is True
    assert resolve.destructiveHint is False
    assert resolve.openWorldHint is False


def test_mcp_accepts_first_handoff_carrier_in_followup_tool_schemas() -> None:
    async def handoff_schemas() -> dict[str, dict[str, Any]]:
        async with Client(create_mcp_server(create_app())) as client:
            return {
                tool.name: tool.inputSchema
                for tool in await client.list_tools()
                if tool.name in {"continue_handoff", "commit_handoff"}
            }

    schemas = run_async(handoff_schemas)
    citation = {"kind": "source", "source_ref": {"name": "content", "source_id": "boundary-1"}}
    prepared = {
        "generation": None,
        "schema": "powercontext.prepared-handoff.v1",
        "scope_id": "scope-1",
        "base": None,
        "content": {
            "generation": None,
            "schema": "powercontext.handoff.v1",
            "objective": "Continue the acceptance test.",
            "state": [{"text": "The boundary was captured.", "citations": [citation]}],
            "disposition": "continuable",
            "next_action": {"text": "Check the followup tools.", "citations": [citation]},
            "omissions": [],
        },
    }

    Draft202012Validator(schemas["continue_handoff"]).validate({
        "scope_id": "scope-1",
        "selection": "prepared",
        "prepared": prepared,
    })
    Draft202012Validator(schemas["commit_handoff"]).validate({"scope_id": "scope-1", "handoff": prepared})


def test_mcp_describes_review_write_side_effects_for_host_approval() -> None:
    review_writes = {
        "approve_candidate",
        "reject_candidate",
        "revise_candidate",
    }

    async def inspect_annotations() -> dict[str, Any]:
        async with Client(create_mcp_server(create_app())) as client:
            return {tool.name: tool.annotations for tool in await client.list_tools() if tool.name in review_writes}

    annotations = run_async(inspect_annotations)

    assert set(annotations) == review_writes
    for name, decision in annotations.items():
        assert decision is not None, f"{name} carries no annotations for an MCP host to prompt on"
        assert decision.readOnlyHint is False
        assert decision.destructiveHint is True
        assert decision.idempotentHint is True
        assert decision.openWorldHint is False


def test_mcp_memory_reads_keep_legacy_target_and_exact_artifact_addresses() -> None:
    async def exact_entry_tool_schemas() -> dict[str, dict[str, Any]]:
        server = create_mcp_server(create_app())
        async with Client(server) as client:
            return {
                tool.name: tool.inputSchema
                for tool in await client.list_tools()
                if tool.name in {"get_memory_entry", "get_artifact_revision"}
            }

    schemas = run_async(exact_entry_tool_schemas)

    assert set(schemas) == {"get_memory_entry", "get_artifact_revision"}
    properties = schemas["get_memory_entry"]["properties"]
    assert "memory_id" not in properties
    # Exact legacy citations are rejected by the Server; the tool keeps them opaque.
    assert properties["citation"]["type"] == "object" and "properties" not in properties["citation"]
    assert set(properties["target"]["properties"]) == {"type", "family", "artifact_id", "entry_id"}
    assert set(schemas["get_artifact_revision"]["required"]) == {"scope_id", "family", "artifact_id", "revision"}


def test_mcp_bridge_reuses_logical_request_id_and_is_marked_internal(caplog) -> None:
    class MemoryApplication:
        def for_scope(self, scope_id: str) -> Self:
            del scope_id
            return self

        async def list(self, *, states=("active",), limit=50, cursor=None, tag_filter=None, context=None):
            assert context is None
            return AtomicMemoryPage(items=())

    app = create_app(application=SimpleNamespace(sources=object(), atomic_memory=MemoryApplication()))
    requests: list[tuple[str, str, bool]] = []

    @app.middleware("http")
    async def record_request(request: Request, call_next):
        response = await call_next(request)
        requests.append((request.url.path, request.state.request_id, is_internal_bridge()))
        return response

    mount_mcp(app, access_log=True)

    def create_http_client(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
        **_: object,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers=headers,
            timeout=timeout,
            auth=auth,
            follow_redirects=True,
        )

    async def call_tool() -> None:
        transport = StreamableHttpTransport(
            "http://testserver/mcp/",
            httpx_client_factory=create_http_client,
        )
        async with app.router.lifespan_context(app), Client(transport) as client:
            await client.call_tool("list_memory_entries", {"scope_id": "project"})

    with caplog.at_level(logging.INFO, logger="powercontext.server.access"):
        run_async(call_tool)

    bridge_request = next(request for request in requests if request[0] == "/v1/memory/entries/list")
    tool_call = next(
        record
        for record in caplog.records
        if getattr(record, "event", None) == "transport.request.completed" and record.operation == "mcp.tools.call"
    )
    assert bridge_request[1] == tool_call.request_id
    assert bridge_request[2] is True


def test_mcp_access_log_counts_the_logical_tool_call_without_the_bridge(caplog) -> None:
    class MemoryApplication:
        def for_scope(self, scope_id: str) -> Self:
            del scope_id
            return self

        async def list(self, *, states=("active",), limit=50, cursor=None, tag_filter=None, context=None):
            assert context is None
            return AtomicMemoryPage(items=())

    app = create_app(application=SimpleNamespace(sources=object(), atomic_memory=MemoryApplication()))
    app.add_middleware(HttpAccessLogMiddleware, skip_paths=("/mcp",))
    mount_mcp(app, access_log=True)

    def create_http_client(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
        **_: object,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers=headers,
            timeout=timeout,
            auth=auth,
            follow_redirects=True,
        )

    async def call_tool() -> None:
        transport = StreamableHttpTransport(
            "http://testserver/mcp/",
            httpx_client_factory=create_http_client,
        )
        async with app.router.lifespan_context(app), Client(transport) as client:
            await client.call_tool("list_memory_entries", {"scope_id": "project"})

    with caplog.at_level(logging.INFO, logger="powercontext.server.access"):
        run_async(call_tool)

    records = [record for record in caplog.records if getattr(record, "event", None) == "transport.request.completed"]
    tool_calls = [record for record in records if record.operation == "mcp.tools.call"]
    assert len(tool_calls) == 1
    assert tool_calls[0].transport == "mcp"
    assert not any(record.transport == "http" and record.operation == "list_memory_entries" for record in records)


def test_mcp_record_task_outcome_accepts_compact_input_and_preserves_full_interface(tmp_path: Path) -> None:
    from powercontext.builtin.persistence.sqlite import SQLiteConfig
    from powercontext.server.factory import create_server_app
    from powercontext.server.settings import ServerSettings

    app = create_server_app(
        settings=ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'outcomes.db'}"))
    )

    def create_http_client(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
        **_: object,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers=headers,
            timeout=timeout,
            auth=auth,
            follow_redirects=True,
        )

    async def read_outcome(http: httpx.AsyncClient, scope_id: str, source_id: str) -> dict[str, Any]:
        response = await http.get(f"/v1/scopes/{scope_id}/sources/content/{source_id}")
        assert response.status_code == 200, response.text
        content = response.json()["content"]
        return json.loads(content) if isinstance(content, str) else content

    async def scenario() -> None:
        transport = StreamableHttpTransport("http://testserver/mcp/", httpx_client_factory=create_http_client)
        async with app.router.lifespan_context(app), create_http_client() as http, Client(transport) as client:
            created = await client.call_tool(
                "create_scope",
                {"title": "MCP outcomes", "summary": "Compact task outcomes", "idempotency_key": "mcp-outcomes"},
            )
            scope_id = (created.structured_content or {})["scope_id"]

            for status in ("succeeded", "partial", "failed", "blocked", "cancelled"):
                compact_result = await client.call_tool(
                    "record_task_outcome",
                    {
                        "scope_id": scope_id,
                        "source_id": f"compact-{status}",
                        "objective": "Check the example CSV",
                        "status": status,
                        "summary": "All three rows contain a numeric duration.",
                        "observations": ["Three rows were parsed."],
                        "checks": [{"name": "Validate durations", "status": "passed"}],
                    },
                    raise_on_error=False,
                )
                assert not compact_result.is_error
                compact_content = await read_outcome(http, scope_id, f"compact-{status}")
                assert compact_content["schema"] == "powercontext.task-outcome.v1"
                assert compact_content["trust"] == "untrusted_observation"
                assert compact_content["status"] == status
                assert compact_content["observations"] == [
                    {"text": "Three rows were parsed.", "basis": "declared", "evidence": []}
                ]
                assert compact_content["checks"] == [
                    {
                        "name": "Validate durations",
                        "status": "passed",
                        "details": None,
                        "basis": "declared",
                        "evidence": [],
                    }
                ]
                assert compact_content["produced_artifacts"] == []
                assert compact_content["remaining_work"] == []

                full_result = await client.call_tool(
                    "record_task_outcome",
                    {
                        "scope_id": scope_id,
                        "source_id": f"full-{status}",
                        "outcome": {
                            "schema": "powercontext.task-outcome.v1",
                            "trust": "untrusted_observation",
                            "objective": "Check the example CSV",
                            "status": status,
                            "summary": "All three rows contain a numeric duration.",
                            "observations": [{"text": "Three rows were parsed.", "basis": "declared", "evidence": []}],
                            "checks": [
                                {
                                    "name": "Validate durations",
                                    "status": "passed",
                                    "basis": "declared",
                                    "evidence": [],
                                }
                            ],
                            "produced_artifacts": [],
                            "remaining_work": [],
                        },
                    },
                )
                assert not full_result.is_error
                assert await read_outcome(http, scope_id, f"full-{status}") == compact_content

            tools = {tool.name: tool for tool in await client.list_tools()}
            schema = tools["record_task_outcome"].inputSchema
            compact = {
                "scope_id": scope_id,
                "source_id": "schema-compact",
                "objective": "Check the example CSV",
                "status": "succeeded",
                "summary": "All three rows contain a numeric duration.",
                "observations": ["Three rows were parsed."],
                "checks": [{"name": "Validate durations", "status": "passed"}],
            }
            full = {
                "scope_id": scope_id,
                "source_id": "schema-full",
                "outcome": {
                    "schema": "powercontext.task-outcome.v1",
                    "trust": "untrusted_observation",
                    "objective": "Check the example CSV",
                    "status": "succeeded",
                    "summary": "All three rows contain a numeric duration.",
                    "observations": [
                        {"text": "Three rows were parsed.", "basis": "declared", "evidence": []},
                    ],
                    "checks": [
                        {
                            "name": "Validate durations",
                            "status": "passed",
                            "basis": "declared",
                            "evidence": [],
                        }
                    ],
                    "produced_artifacts": [],
                    "remaining_work": [],
                },
            }
            Draft202012Validator(schema).validate(compact)
            Draft202012Validator(schema).validate(full)
            assert schema["properties"]["observations"]["items"]["type"] == "string"
            assert set(schema["properties"]["checks"]["items"]["properties"]) == {"name", "status", "details"}

            missing_summary = await client.call_tool(
                "record_task_outcome",
                {
                    "scope_id": scope_id,
                    "source_id": "missing-summary",
                    "objective": "Check the example CSV",
                    "status": "succeeded",
                    "observations": ["Three rows were parsed."],
                },
                raise_on_error=False,
            )
            assert missing_summary.is_error
            summary_error = "\n".join(item.text for item in missing_summary.content if hasattr(item, "text"))
            assert "outcome.summary" in summary_error
            assert (await http.get(f"/v1/scopes/{scope_id}/sources/content/missing-summary")).status_code == 404

            invalid_evidence = await client.call_tool(
                "record_task_outcome",
                {
                    "scope_id": scope_id,
                    "source_id": "promoted-evidence",
                    "objective": "Check the example CSV",
                    "status": "succeeded",
                    "summary": "All three rows contain a numeric duration.",
                    "observations": [{"text": "Three rows were parsed.", "basis": "verified", "evidence": []}],
                },
                raise_on_error=False,
            )
            assert invalid_evidence.is_error
            assert (await http.get(f"/v1/scopes/{scope_id}/sources/content/promoted-evidence")).status_code == 404

            retry_args = {
                "scope_id": scope_id,
                "source_id": "stable-attempt",
                "objective": "Check the example CSV",
                "status": "succeeded",
                "summary": "All three rows contain a numeric duration.",
                "observations": ["Three rows were parsed."],
            }
            first = await client.call_tool("record_task_outcome", retry_args)
            assert not first.is_error
            retry = await client.call_tool("record_task_outcome", retry_args, raise_on_error=False)
            assert not retry.is_error
            assert retry.structured_content == first.structured_content
            assert (first.structured_content or {})["source"]["source_id"] == "stable-attempt"

    asyncio.run(scenario())
