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
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from jsonschema import Draft202012Validator
from mcp.types import TextContent

from powercontext.builtin.artifacts.handoff import (
    HandoffDraft,
    HandoffGenerationRequest,
    HandoffStatement,
)
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.client import PowerContextClient
from powercontext.http import RecordTaskOutcomeRequest
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings


class DeterministicHandoffPipeline:
    async def generate(self, request: HandoffGenerationRequest, /) -> HandoffDraft:
        citations = tuple(item.citation for item in request.evidence)
        return HandoffDraft(
            objective=request.objective,
            state=(HandoffStatement(text="The MCP Handoff path is connected.", citations=citations),),
            disposition="continuable",
            next_action=HandoffStatement(text="Pass the inspected Handoff to the next task.", citations=citations),
        )


@pytest.mark.parametrize("report_format", ["json", "markdown"])
def test_mcp_handoff_report_preserves_both_http_formats(tmp_path: Path, report_format: str) -> None:
    app = create_server_app(
        settings=ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'reports.db'}"))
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

    async def exercise_report() -> None:
        transport = StreamableHttpTransport("http://testserver/mcp/", httpx_client_factory=create_http_client)
        async with app.router.lifespan_context(app), create_http_client() as http, Client(transport) as client:
            created = await client.call_tool(
                "create_scope",
                {"title": "Report formats", "summary": "Report transport acceptance", "idempotency_key": "reports"},
            )
            assert created.structured_content is not None
            scope_id = created.structured_content["scope_id"]
            payload = {"selection": {"mode": "exact", "scope_ids": [scope_id]}, "format": report_format}

            response = await http.post("/v1/handoff-reports/get", json=payload)
            response.raise_for_status()
            result = await client.call_tool("get_handoff_report", payload)
            assert not result.is_error
            if report_format == "markdown":
                assert response.headers["content-type"].startswith("text/markdown")
                assert result.content
                assert isinstance(result.content[0], TextContent)
                assert "Report formats" in result.content[0].text
                assert "Report formats" in response.text
            else:
                assert response.headers["content-type"].startswith("application/json")
                assert result.structured_content is not None
                assert result.structured_content.keys() == response.json().keys()

    asyncio.run(exercise_report())


def test_mcp_projects_curated_tools_at_the_configured_server_path(tmp_path: Path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=True, path="/agent"),
        )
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

    async def exercise_tools() -> set[str]:
        transport = StreamableHttpTransport(
            "http://testserver/agent/",
            httpx_client_factory=create_http_client,
        )
        async with (
            app.router.lifespan_context(app),
            create_http_client() as http_client,
            Client(transport) as client,
        ):
            projected_tools = {tool.name: tool for tool in await client.list_tools()}
            include_inactive = projected_tools["list_memory_entries"].inputSchema["properties"]["include_inactive"]
            assert include_inactive["type"] == "boolean"
            assert include_inactive["default"] is False
            created_scope = await client.call_tool(
                "create_scope",
                {
                    "title": "MCP feature",
                    "summary": "Scope resource path acceptance",
                    "idempotency_key": "mcp-feature",
                },
            )
            scope = created_scope.structured_content or {}
            fetched_scope = await client.call_tool("get_scope", {"scope_id": scope["scope_id"]})
            assert fetched_scope.structured_content == scope

            empty_list = await client.call_tool(
                "list_memory_entries",
                {
                    "scope_id": scope["scope_id"],
                    "include_inactive": True,
                },
            )
            assert empty_list.structured_content == {"entries": [], "next_cursor": None}

            assert "get_memory_capacity" not in projected_tools
            assert "revise_memory_entry" not in projected_tools
            assert "retire_memory_entry" not in projected_tools
            written = await client.call_tool(
                "remember_memory", {"scope_id": scope["scope_id"], "kind": "fact", "text": "Inspect capacity via MCP."}
            )
            before = await client.call_tool("list_memory_entries", {"scope_id": scope["scope_id"]})
            assert written.structured_content is not None
            assert len(written.structured_content["records"]) == 1
            http_capacity = await http_client.post("/v1/memory/capacity", json={"scope_id": scope["scope_id"]})
            assert http_capacity.status_code == 422
            assert http_capacity.json()["error"]["code"] == "legacy_memory_operation_unsupported"
            after = await client.call_tool("list_memory_entries", {"scope_id": scope["scope_id"]})
            assert after.structured_content == before.structured_content

            created_review_scope = await client.call_tool(
                "create_scope",
                {
                    "title": "MCP review",
                    "summary": "Candidate review tool acceptance.",
                    "idempotency_key": "mcp-review",
                },
            )
            review_scope_id = (created_review_scope.structured_content or {})["scope_id"]

            captured_response = await http_client.post(
                "/v1/sources/content",
                json={
                    "scope_id": review_scope_id,
                    "source_id": "task-1",
                    "content": "api-generate and contract-test passed",
                },
            )
            captured_response.raise_for_status()
            candidate_response = await http_client.post(
                "/v1/experience/propose",
                json={
                    "scope_id": review_scope_id,
                    "proposal": {
                        "situation": "The public OpenAPI contract changes.",
                        "action": "Regenerate the Client and run contract tests.",
                        "outcome": "The generated transport matches the contract.",
                        "lesson": "Regenerate the Client before contract tests.",
                    },
                    "source_refs": [captured_response.json()["source"]],
                    "artifact_refs": [],
                },
            )
            candidate_response.raise_for_status()
            candidate = candidate_response.json()

            approved = await client.call_tool(
                "approve_candidate",
                {
                    "scope_id": review_scope_id,
                    "candidate_id": candidate["candidate_id"],
                    "expected_version": candidate["version"],
                },
            )
            assert approved.structured_content["status"] == "approved"
            assert approved.structured_content["result_artifact"] is not None
            return set(projected_tools)

    tools = asyncio.run(exercise_tools())

    assert tools == {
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
        "acknowledge_handoff",
        "activate_handoff",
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
        "get_artifact",
        "get_candidate",
        "get_candidate_history",
        "get_artifact_revision",
        "get_atomic_memory_state",
        "get_handoff_report",
        "get_scope",
        "get_memory_entry",
        "get_recall_manifest",
        "get_topic_memory",
        "handoff_current_work",
        "create_dream_run",
        "get_dream_run",
        "list_dream_runs",
        "list_candidates",
        "list_atomic_memories",
        "list_memory_entries",
        "list_scopes",
        "merge_atomic_memories",
        "change_atomic_memory_lifecycle",
        "preview_atomic_memory_restoration",
        "publish_artifact",
        "query_code",
        "record_task_outcome",
        "resolve_scope_binding",
        "reject_candidate",
        "remember_memory",
        "replace_artifact",
        "restore_atomic_memory",
        "revise_candidate",
        "search_atomic_memory",
        "search_memory",
        "search_topic_memory",
        "set_scope_binding",
    }


def test_task_outcome_defaults_replay_across_mcp_http_and_sdk(tmp_path: Path) -> None:
    app = create_server_app(
        settings=ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'outcomes.db'}"))
    )

    def create_http_client(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
        **kwargs: Any,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers=headers,
            timeout=timeout,
            auth=auth,
            **kwargs,
        )

    async def exercise() -> None:
        transport = StreamableHttpTransport("http://testserver/mcp/", httpx_client_factory=create_http_client)
        async with app.router.lifespan_context(app), Client(transport) as client, create_http_client() as http:
            sdk = PowerContextClient("http://testserver", http_client=http, trust_transport_security=True)
            tool = next(tool for tool in await client.list_tools() if tool.name == "record_task_outcome")
            validator = Draft202012Validator(tool.inputSchema)
            properties = tool.inputSchema["properties"]["outcome"]["properties"]
            for name in ("observations", "checks", "produced_artifacts"):
                assert properties[name]["items"]["type"] == "object"
            scope = await client.call_tool(
                "create_scope", {"title": "Test", "summary": "Test", "idempotency_key": "test"}
            )
            scope_id = (scope.structured_content or {})["scope_id"]
            declared = {"basis": "declared", "evidence": []}
            for status in ("succeeded", "partial", "failed", "blocked", "cancelled", "unknown"):
                ids = {"scope_id": scope_id, "source_id": f"attempt-{status}"}
                fields = {"objective": "Check durations", "status": status, "summary": "Parsed three rows."}
                minimal: dict[str, Any] = {**fields, "observations": [{"text": "Three rows."}]}
                full: dict[str, Any] = {
                    **fields,
                    "schema": "powercontext.task-outcome.v1",
                    "trust": "untrusted_observation",
                    "observations": [{"text": "Three rows.", **declared}],
                    "checks": [],
                    "produced_artifacts": [],
                    "remaining_work": [],
                }
                if status in ("succeeded", "partial"):
                    check = {"name": "Validate durations", "status": "passed"}
                    if status == "partial":
                        check.update(status="timed_out", details="Budget expired.")
                        minimal["remaining_work"] = full["remaining_work"] = ["Validate durations."]
                    minimal["checks"] = [check]
                    full["checks"] = [{**check, **declared}]
                if status in ("blocked", "cancelled"):
                    reason = {"kind": "authorization", "condition": "Permission required."}
                    minimal["stop_reason"] = reason
                    full["stop_reason"] = {**reason, **declared}

                for outcome in (minimal, full):
                    validator.validate({**ids, "outcome": outcome})
                receipt = await client.call_tool(tool.name, {**ids, "outcome": minimal})
                assert (receipt.structured_content or {})["source"]["source_id"] == ids["source_id"]
                replay = await client.call_tool(tool.name, {**ids, "outcome": full})
                assert replay.structured_content == receipt.structured_content
                response = await http.post("/v1/work/outcomes/record", json={**ids, "outcome": minimal})
                assert response.status_code == 202
                assert response.json() == receipt.structured_content
                request = RecordTaskOutcomeRequest.model_validate({**ids, "outcome": minimal})
                assert request == RecordTaskOutcomeRequest.model_validate({**ids, "outcome": full})
                assert (await sdk.record_task_outcome(request)).model_dump(mode="json") == receipt.structured_content

                if status == "succeeded":
                    another = await client.call_tool(tool.name, {**ids, "source_id": "another", "outcome": minimal})
                    assert (another.structured_content or {})["source"]["source_id"] == "another"
                    source = (receipt.structured_content or {})["source"]
                    observation = {
                        "text": "The prior attempt parsed three rows.",
                        "basis": "verified",
                        "evidence": [{"kind": "source", "source_ref": source}],
                    }
                    verified = {**ids, "source_id": "follow-up", "outcome": {**full, "observations": [observation]}}
                    validator.validate(verified)
                    await client.call_tool(tool.name, verified)

    asyncio.run(exercise())


def test_mcp_handoff_tools_share_one_source_to_artifact_lifecycle(tmp_path: Path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'handoff.db'}"),
            mcp=McpConfig(enabled=True),
        ),
        handoff_pipeline=DeterministicHandoffPipeline(),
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

    async def exercise_handoff() -> None:
        transport = StreamableHttpTransport(
            "http://testserver/mcp/",
            httpx_client_factory=create_http_client,
        )
        async with app.router.lifespan_context(app), Client(transport) as client:
            created_scope = await client.call_tool(
                "create_scope",
                {
                    "title": "MCP Handoff",
                    "summary": "Source-to-artifact Handoff lifecycle acceptance.",
                    "idempotency_key": "mcp-handoff",
                },
            )
            scope_id = (created_scope.structured_content or {})["scope_id"]
            captured_result = await client.call_tool(
                "capture_content_source",
                {
                    "scope_id": scope_id,
                    "source_id": "turn-1",
                    "content": "MCP must expose the same explicit lifecycle as the SDK.",
                },
            )
            captured = captured_result.structured_content or {}
            activation_result = await client.call_tool(
                "activate_handoff",
                {
                    "scope_id": scope_id,
                    "boundary_source": captured["source"],
                    "objective": "Transfer the MCP integration state.",
                },
            )
            activation = activation_result.structured_content or {}
            draft = activation["draft"]
            draft["state"][0]["text"] = "The complete MCP Handoff path is connected."
            prepared_result = await client.call_tool(
                "finalize_handoff",
                {
                    "scope_id": scope_id,
                    "draft": draft,
                },
            )
            prepared = prepared_result.structured_content or {}
            temporary_result = await client.call_tool(
                "continue_handoff",
                {
                    "scope_id": scope_id,
                    "selection": "prepared",
                    "prepared": prepared,
                },
            )
            committed_result = await client.call_tool(
                "commit_handoff",
                {
                    "scope_id": scope_id,
                    "handoff": prepared,
                },
            )
            latest_result = await client.call_tool(
                "continue_handoff",
                {
                    "scope_id": scope_id,
                    "selection": "latest",
                },
            )

        temporary = temporary_result.structured_content or {}
        committed = committed_result.structured_content or {}
        latest = latest_result.structured_content or {}
        assert activation["status"] == "generated"
        assert temporary["selection"] == "prepared"
        assert temporary["content"]["state"][0]["text"] == "The complete MCP Handoff path is connected."
        assert committed["reference"]["family"] == "handoff"
        assert committed["source_refs"] == [captured["source"]]
        assert latest["selected_revision"] == committed["reference"]

    asyncio.run(exercise_handoff())


def test_mcp_endpoint_is_absent_when_disabled_by_server_settings() -> None:
    app = create_server_app(settings=ServerSettings(mcp=McpConfig(enabled=False)))

    async def request_mcp() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            return await client.get("/mcp")

    response = asyncio.run(request_mcp())

    assert response.status_code == 404


def test_native_mcp_preserves_legacy_memory_code_and_recovery_without_writing(tmp_path: Path) -> None:
    app = create_server_app(
        settings=ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}"))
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

    async def scenario() -> None:
        transport = StreamableHttpTransport("http://testserver/mcp/", httpx_client_factory=create_http_client)
        async with app.router.lifespan_context(app), Client(transport) as client, create_http_client() as http:
            scope_id = (await http.get("/v1/scopes/default")).json()["scope_id"]
            result = await client.call_tool(
                "remember_memory",
                {
                    "scope_id": scope_id,
                    "kind": "fact",
                    "text": "Rejected collection CAS write",
                    "description": "Legacy rejection probe",
                    "expected_revision": 1,
                },
                raise_on_error=False,
            )
            assert result.is_error
            text = "\n".join(item.text for item in result.content if isinstance(item, TextContent))
            assert "legacy_memory_operation_unsupported" in text
            assert "powercontext setup" in text
            assert "fully restart the host" in text
            assert "do not drop collection CAS" in text
            inventory = await http.post("/v1/atomic-memory/list", json={"scope_id": scope_id})
            inventory.raise_for_status()
            assert inventory.json()["items"] == []

    asyncio.run(scenario())
