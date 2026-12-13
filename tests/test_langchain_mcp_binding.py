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

"""The documented LangChain binding of the Server's MCP catalog on the OpenAI Responses API."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx
from langchain_openai import ChatOpenAI
from mcp_catalog import server_mcp_tools
from pydantic import SecretStr


def _example():
    path = Path(__file__).resolve().parents[1] / "integrations/langchain/examples/bind_mcp_tools.py"
    spec = importlib.util.spec_from_file_location("langchain_bind_mcp_tools_example", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_example_binding_sends_each_mcp_tool_non_strict_with_its_schema_unchanged():
    catalog = server_mcp_tools()
    # The Responses API applies strict mode to a tool that omits `strict` and can then fail on these unions.
    assert '"anyOf"' in json.dumps([tool.inputSchema for tool in catalog])
    requests: list[dict[str, Any]] = []

    def capture(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "resp_capture",
                "object": "response",
                "created_at": 0,
                "model": "capture",
                "status": "completed",
                "output": [
                    {
                        "id": "msg_capture",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "pong", "annotations": []}],
                    }
                ],
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
            },
        )

    model = ChatOpenAI(
        model="capture",
        api_key=SecretStr("capture"),
        base_url="http://capture.invalid/v1",
        use_responses_api=True,
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(capture)),
    )

    reply = _example().bind_mcp_tools(model, catalog).invoke("Reply exactly pong.")

    assert reply.text == "pong"
    [request] = requests
    sent = {tool["name"]: tool for tool in request["tools"]}
    assert sent.keys() == {tool.name for tool in catalog}
    for tool in catalog:
        assert sent[tool.name]["type"] == "function"
        assert sent[tool.name]["strict"] is False
        assert sent[tool.name]["parameters"] == tool.inputSchema
