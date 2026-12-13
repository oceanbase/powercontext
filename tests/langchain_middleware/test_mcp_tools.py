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

"""Requests LangChain sends when the Server's MCP tools are bound through ``powercontext_langchain``."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from langchain.agents import create_agent
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from mcp_catalog import server_mcp_tools
from powercontext_langchain import McpToolDefinitionsMiddleware, mcp_tool_definitions
from pydantic import SecretStr

APPLICATION_STRICT_TOOL = {
    "type": "function",
    "function": {
        "name": "application_strict_tool",
        "description": "An application tool bound in strict mode.",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
            "additionalProperties": False,
        },
        "strict": True,
    },
}


def _application_tool(city: str) -> str:
    """Report the weather of a city."""
    return f"sunny in {city}"


class _Responses:
    """A Responses API endpoint that records each request and replies with the scripted output items."""

    def __init__(self, *outputs: dict[str, Any]) -> None:
        self.requests: list[dict[str, Any]] = []
        self._outputs = list(outputs)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        message = {
            "id": "msg_capture",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "pong", "annotations": []}],
        }
        return httpx.Response(
            200,
            json={
                "id": f"resp_{len(self.requests)}",
                "object": "response",
                "created_at": 0,
                "model": "capture",
                "status": "completed",
                "output": [self._outputs.pop(0) if self._outputs else message],
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
            },
        )

    def model(self) -> ChatOpenAI:
        transport = httpx.MockTransport(self)
        return ChatOpenAI(
            model="capture",
            api_key=SecretStr("capture"),
            base_url="http://capture.invalid/v1",
            use_responses_api=True,
            max_retries=0,
            http_client=httpx.Client(transport=transport),
            http_async_client=httpx.AsyncClient(transport=transport),
        )


def _assert_catalog_sent_non_strict(request: dict[str, Any]) -> dict[str, dict[str, Any]]:
    catalog = server_mcp_tools()
    # The Responses API applies strict mode to a tool that omits `strict` and can then fail on these unions.
    assert '"anyOf"' in json.dumps([tool.inputSchema for tool in catalog])
    sent = {tool["name"]: tool for tool in request["tools"]}
    for tool in catalog:
        assert sent[tool.name]["type"] == "function"
        assert sent[tool.name]["strict"] is False
        assert sent[tool.name]["parameters"] == tool.inputSchema
    return {name: tool for name, tool in sent.items() if name not in {tool.name for tool in catalog}}


def test_bind_tools_sends_mcp_definitions_non_strict_and_leaves_other_tools_as_bound():
    responses = _Responses()
    application_tool = StructuredTool.from_function(_application_tool, name="application_tool")

    bound = responses.model().bind_tools([
        *mcp_tool_definitions(server_mcp_tools()),
        application_tool,
        APPLICATION_STRICT_TOOL,
    ])
    assert bound.invoke("Reply exactly pong.").text == "pong"

    [request] = responses.requests
    others = _assert_catalog_sent_non_strict(request)
    assert others.keys() == {"application_tool", "application_strict_tool"}
    assert "strict" not in others["application_tool"]
    assert others["application_strict_tool"]["strict"] is True


def _agent_tools(calls: list[tuple[str, dict[str, Any]]]) -> list[StructuredTool]:
    def tool(name: str, description: str, schema: dict[str, Any]) -> StructuredTool:
        def run(**arguments: Any) -> str:
            calls.append((name, arguments))
            return "tool result"

        return StructuredTool(name=name, description=description, args_schema=schema, func=run)

    return [tool(item.name, item.description or "", item.inputSchema) for item in server_mcp_tools()]


def test_create_agent_sends_mcp_tools_non_strict_and_still_executes_them():
    responses = _Responses({
        "id": "fc_capture",
        "type": "function_call",
        "call_id": "call_capture",
        "name": "list_scopes",
        "arguments": "{}",
        "status": "completed",
    })
    calls: list[tuple[str, dict[str, Any]]] = []
    mcp_tools = _agent_tools(calls)
    application_tool = StructuredTool.from_function(_application_tool, name="application_tool")
    agent = create_agent(
        responses.model(),
        [*mcp_tools, application_tool],
        middleware=[McpToolDefinitionsMiddleware(mcp_tools)],
    )

    result = agent.invoke({"messages": [{"role": "user", "content": "List the Scopes."}]})

    assert result["messages"][-1].text == "pong"
    assert calls == [("list_scopes", {})]
    assert len(responses.requests) == 2
    for request in responses.requests:
        others = _assert_catalog_sent_non_strict(request)
        assert others.keys() == {"application_tool"}
        assert "strict" not in others["application_tool"]


def test_create_agent_sends_mcp_tools_non_strict_on_async_model_calls():
    responses = _Responses()
    mcp_tools = _agent_tools([])
    agent = create_agent(responses.model(), mcp_tools, middleware=[McpToolDefinitionsMiddleware(mcp_tools)])

    result = asyncio.run(agent.ainvoke({"messages": [{"role": "user", "content": "Reply exactly pong."}]}))

    assert result["messages"][-1].text == "pong"
    [request] = responses.requests
    assert _assert_catalog_sent_non_strict(request) == {}
