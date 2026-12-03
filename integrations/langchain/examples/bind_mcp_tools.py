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

"""Bind the PowerContext Server's MCP tools to a LangChain model on the OpenAI Responses API.

The example lists the tool catalog of a running Server over MCP, binds every tool to ``ChatOpenAI`` with its JSON
Schema unchanged, and answers one prompt, executing the MCP tools the model calls. The tools are bound with
``strict=False``: when ``strict`` is left out, the Responses API applies strict mode to each function tool and can
fail a request that carries the full catalog. Run it against a Server started with ``powercontext server run``::

    OPENAI_API_KEY=sk-... uv run --with langchain-openai --with mcp python \
        integrations/langchain/examples/bind_mcp_tools.py "Which PowerContext Scope is the default?"

``POWERCONTEXT_MCP_URL`` selects the Server's MCP endpoint, ``POWERCONTEXT_MCP_AUTHORIZATION`` its Authorization
header, and ``OPENAI_MODEL`` the model. ``OPENAI_BASE_URL`` targets another provider of the Responses API.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Sequence

from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.runnables import Runnable
from langchain_openai import ChatOpenAI
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import TextContent, Tool

MAX_MODEL_CALLS = 8


def bind_mcp_tools(model: ChatOpenAI, tools: Sequence[Tool]) -> Runnable[LanguageModelInput, AIMessage]:
    """Bind MCP tools as non-strict function tools that keep the Server's input schemas."""
    definitions = [
        {"name": tool.name, "description": tool.description or "", "parameters": tool.inputSchema} for tool in tools
    ]
    # The default strict=None omits the field, and the Responses API then treats every tool as strict.
    return model.bind_tools(definitions, strict=False)


async def answer(session: ClientSession, model: ChatOpenAI, prompt: str) -> str:
    """Answer one prompt, returning each MCP tool result to the model until it stops calling tools."""
    bound = bind_mcp_tools(model, (await session.list_tools()).tools)
    messages: list[BaseMessage] = [HumanMessage(prompt)]
    for _ in range(MAX_MODEL_CALLS):
        reply = await bound.ainvoke(messages)
        if not reply.tool_calls:
            return reply.text
        messages.append(reply)
        for call in reply.tool_calls:
            result = await session.call_tool(call["name"], call["args"])
            text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
            messages.append(ToolMessage(text, tool_call_id=call["id"], status="error" if result.isError else "success"))
    return "The model was still calling tools after the example's limit."


async def main(prompt: str) -> None:
    url = os.environ.get("POWERCONTEXT_MCP_URL", "http://127.0.0.1:8000/mcp/")
    authorization = os.environ.get("POWERCONTEXT_MCP_AUTHORIZATION")
    headers = {"Authorization": authorization} if authorization else None
    model = ChatOpenAI(model=os.environ.get("OPENAI_MODEL", "gpt-4.1-mini"), use_responses_api=True)
    async with streamablehttp_client(url, headers=headers) as (read, write, _), ClientSession(read, write) as session:
        await session.initialize()
        print(await answer(session, model, prompt))


if __name__ == "__main__":
    asyncio.run(main(" ".join(sys.argv[1:]) or "Which PowerContext Scope is the default?"))
