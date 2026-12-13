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

"""Bind the PowerContext Server's MCP tools to OpenAI-compatible models without strict mode."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Protocol

from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from typing_extensions import override


class McpTool(Protocol):
    """The fields of an MCP ``Tool``, as an MCP client's ``list_tools`` returns it."""

    name: str
    description: str | None
    inputSchema: dict[str, Any]


def mcp_tool_definitions(tools: Iterable[McpTool | BaseTool]) -> list[dict[str, Any]]:
    """Return non-strict function tool definitions that keep each tool's input schema.

    The OpenAI Responses API applies strict mode to a function tool that omits ``strict``, and a request carrying the
    Server's full MCP catalog can then fail. Each returned definition sets ``strict`` to false itself, so
    ``model.bind_tools([*mcp_tool_definitions(tools), *other_tools])`` leaves the other tools as the caller bound them.
    """
    return [_definition(tool) for tool in tools]


class McpToolDefinitionsMiddleware(AgentMiddleware):
    """Send the given ``create_agent`` tools to the model as non-strict definitions.

    ``create_agent`` binds its tools itself, so the caller cannot choose their definitions. For each model call this
    middleware replaces the given tools, by name, with their :func:`mcp_tool_definitions`. The agent still executes the
    tools it was created with, and tools that were not given keep their definitions.
    """

    def __init__(self, tools: Iterable[BaseTool]) -> None:
        self._definitions = {tool.name: _definition(tool) for tool in tools}

    @override
    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        return handler(self._with_definitions(request))

    @override
    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        return await handler(self._with_definitions(request))

    def _with_definitions(self, request: ModelRequest[Any]) -> ModelRequest[Any]:
        tools = [
            self._definitions.get(tool.name, tool) if isinstance(tool, BaseTool) else tool for tool in request.tools
        ]
        return request.override(tools=tools)


def _definition(tool: McpTool | BaseTool) -> dict[str, Any]:
    if isinstance(tool, BaseTool):
        function = dict(convert_to_openai_tool(tool)["function"])
    else:
        function = {"name": tool.name, "description": tool.description or "", "parameters": tool.inputSchema}
    return {"type": "function", "function": {**function, "strict": False}}
