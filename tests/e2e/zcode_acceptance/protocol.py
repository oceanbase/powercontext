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

"""Observe the real Server wire and provide a deterministic host model protocol."""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import Callable, Iterator
from hashlib import sha256
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in strings(item)]
    return []


def _call_identity(value: Any) -> str:
    """A tool call ID as hosts may replay it: without separators."""
    return re.sub(r"[^A-Za-z0-9]", "", value) if isinstance(value, str) else ""


def decode_response(raw: bytes) -> dict[str, Any]:
    """Decode JSON or the MCP streamable-HTTP SSE result."""
    try:
        return json.loads(raw)
    except ValueError:
        for line in raw.decode("utf-8", errors="replace").splitlines():
            if line.startswith("data: "):
                try:
                    value = json.loads(line[6:])
                except ValueError:
                    continue
                if isinstance(value, dict) and ("result" in value or "error" in value):
                    return value
    return {}


class WireEvidence:
    """Keep request/response bodies in memory only; never record auth headers."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self.received_paths: list[str] = []
        self.arrivals: list[dict[str, Any]] = []

    def calls(self, name: str, start: int = 0) -> list[dict[str, Any]]:
        # Body-reading middleware exposes tools/call payloads on redirects too.
        # Count only correlated JSON-RPC responses, including failures.
        return [
            item
            for item in self.records[start:]
            if item["request"].get("method") == "tools/call"
            and item["request"].get("params", {}).get("name") == name
            and "id" in item["request"]
            and item["response"].get("id") == item["request"]["id"]
            and ("result" in item["response"] or "error" in item["response"])
        ]

    def result(self, name: str, start: int = 0) -> dict[str, Any]:
        calls = self.calls(name, start)
        assert calls, f"native_mcp_call_missing_{name}"
        result = calls[-1]["response"].get("result", {})
        assert not result.get("isError", False), f"native_mcp_tool_error_{name}"
        content = result.get("structuredContent")
        if isinstance(content, dict):
            return content
        for block in result.get("content", []):
            if block.get("type") == "text":
                try:
                    value = json.loads(block["text"])
                except ValueError:
                    continue
                if isinstance(value, dict):
                    return value
        message = f"native_mcp_object_result_missing_{name}"
        raise AssertionError(message)


class CaptureResponseGate:
    """Withhold one accepted capture receipt until its owning host turn has completed."""

    def __init__(self, content: str, *, release_timeout: float = 185) -> None:
        self.content = content
        self.release_timeout = release_timeout
        self.accepted = threading.Event()
        self._released = threading.Event()
        self.receipt: dict[str, Any] | None = None
        self.release_timed_out = False

    def release(self) -> None:
        self._released.set()

    async def hold(self, response: dict[str, Any]) -> None:
        source = response.get("source", {})
        assert response.get("status") == "accepted" and source.get("name") == "content", (
            "capture_gate_accepted_receipt_missing"
        )
        assert isinstance(source.get("source_id"), str) and source["source_id"], "capture_gate_source_identity_missing"
        assert isinstance(response.get("position"), int) and response["position"] > 0, (
            "capture_gate_source_position_missing"
        )
        self.receipt = {
            "source": {"name": "content", "source_id": source["source_id"]},
            "position": response["position"],
        }
        self.accepted.set()
        if not await asyncio.to_thread(self._released.wait, self.release_timeout):
            self.release_timed_out = True
            raise AssertionError("capture_response_gate_release_timeout")

    def evidence(self) -> dict[str, Any]:
        return {
            "target_content_digest": "sha256:" + sha256(self.content.encode()).hexdigest(),
            "accepted": self.accepted.is_set(),
            "accepted_receipt": self.receipt,
            "explicitly_released": self._released.is_set(),
            "release_timed_out": self.release_timed_out,
        }


class ObserveServer:
    def __init__(self, app: ASGIApp, evidence: WireEvidence) -> None:
        self.app = app
        self.evidence = evidence
        self.event_loop: asyncio.AbstractEventLoop | None = None
        self.capture_response_gate: CaptureResponseGate | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:  # noqa: C901
        self.event_loop = asyncio.get_running_loop()
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        self.evidence.received_paths.append(scope["path"])
        arrived = {"path": scope["path"], "request": {}}
        self.evidence.arrivals.append(arrived)
        request_body = bytearray()
        response_body = bytearray()
        status = 0
        held_messages: list[Message] = []
        gate = self.capture_response_gate if scope["path"] == "/v1/sources/content" else None
        hold_response = False

        async def receive_observed() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                request_body.extend(message.get("body", b""))
                assert len(request_body) <= 1_048_576, "acceptance request exceeded evidence limit"
                if not message.get("more_body", False):
                    arrived["request"] = decode_response(bytes(request_body)) if request_body else {}
            return message

        async def send_observed(message: Message) -> None:
            nonlocal status, hold_response
            if message["type"] == "http.response.start":
                status = message["status"]
                hold_response = bool(gate and status == 202 and arrived["request"].get("content") == gate.content)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))
                assert len(response_body) <= 1_048_576, "acceptance response exceeded evidence limit"
                if not message.get("more_body", False):
                    self.evidence.records.append({
                        "path": scope["path"],
                        "status": status,
                        "request": decode_response(bytes(request_body)) if request_body else {},
                        "response": decode_response(bytes(response_body)),
                    })
            if hold_response:
                held_messages.append(message)
            else:
                await send(message)

        await self.app(scope, receive_observed, send_observed)
        if hold_response:
            assert gate is not None
            await gate.hold(decode_response(bytes(response_body)))
            for message in held_messages:
                await send(message)


ToolAction = tuple[str, dict[str, Any] | Callable[[], dict[str, Any]]]


class HostModelFixture:
    """Return native function calls; never execute a PowerContext operation itself."""

    def __init__(self) -> None:
        self.actions: list[ToolAction] = []
        self.step = 0
        self.call_prefix = uuid4().hex
        self.pending: dict[str, Any] | None = None
        self.failure_code: str | None = None
        self.requests: list[dict[str, Any]] = []
        # The headers of each request in `requests`, at the same index; Starlette lowercases their names.
        self.request_headers: list[dict[str, str]] = []
        self.generation_requests: list[dict[str, Any]] = []
        self.default_answer = "Synthetic operation complete."
        self.answer_from_context = False
        # Prompt usage to report in streamed replies, which otherwise carry none; a host that compacts on reported usage
        # compacts once this crosses its threshold.
        self.streamed_prompt_tokens: int | None = None
        self.app = FastAPI()
        self.app.post("/v1/chat/completions")(self.complete)

    def plan(self, actions: list[ToolAction] | None = None, *, recall: bool = False) -> None:
        self.actions = actions or []
        self.step = 0
        self.call_prefix = uuid4().hex
        self.pending = None
        self.failure_code = None
        self.answer_from_context = recall

    async def complete(self, request: Request) -> Response:
        body = await request.json()
        if body["model"] == "memory-fixture":
            return self.generate_memory(body)
        self.requests.append(body)
        self.request_headers.append(dict(request.headers))
        if self.failure_code:
            return JSONResponse({"error": {"message": self.failure_code}}, status_code=400)
        # OpenClaw strips the separators from a tool call ID before it replays the call.
        acknowledged = self.pending is not None and any(
            message.get("role") == "tool"
            and _call_identity(message.get("tool_call_id")) == _call_identity(self.pending["tool_calls"][0]["id"])
            for message in body.get("messages", [])
        )
        # Replayed requests must not execute argument factories for the next action
        # before the host delivers the previous result. Tool-free title requests
        # are independent of the controlled conversation.
        if body.get("tools") and self.pending is not None and not acknowledged:
            delta = self.pending
        elif body.get("tools") and self.step < len(self.actions):
            operation, arguments = self.actions[self.step]
            tool = next(
                (
                    item["function"]["name"]
                    for item in body.get("tools", [])
                    if item["function"]["name"] == operation or item["function"]["name"].endswith("__" + operation)
                ),
                None,
            )
            try:
                assert tool is not None, "fixture_tool_unavailable"
                encoded_arguments = json.dumps(arguments if isinstance(arguments, dict) else arguments())
            except Exception as error:
                # A failed prerequisite is terminal, not a retryable provider outage.
                # Preserve fixed assertion codes without leaking native tool output.
                code = str(error) if isinstance(error, AssertionError) else ""
                self.failure_code = code if re.fullmatch(r"[a-z][a-z0-9_]{0,95}", code) else "fixture_action_failed"
                return JSONResponse({"error": {"message": self.failure_code}}, status_code=400)
            self.step += 1
            delta = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": f"call-{self.call_prefix}-{self.step}",
                        "type": "function",
                        "function": {
                            "name": tool,
                            "arguments": encoded_arguments,
                        },
                    }
                ],
            }
            self.pending = delta
        else:
            answer = self.default_answer
            if self.answer_from_context:
                contexts = [
                    text
                    for text in strings(body.get("messages", []))
                    if "PowerContext context for this request." in text
                ]
                match = re.search(r"verification color is (\w+-\d+)", "\n".join(contexts))
                answer = match[1] if match else "No prepared evidence received."
            delta = {"role": "assistant", "content": answer}
        finish = "tool_calls" if "tool_calls" in delta else "stop"

        if not body.get("stream"):
            return JSONResponse({
                "id": "synthetic-completion",
                "object": "chat.completion",
                "created": 1,
                "model": "zcode-protocol-fixture",
                "choices": [{"index": 0, "message": delta, "finish_reason": finish}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            })

        return StreamingResponse(self._chunks(delta, finish), media_type="text/event-stream")

    def _chunks(self, delta: dict[str, Any], finish: str) -> Iterator[str]:
        payloads: list[dict[str, Any]] = [
            {"choices": [{"index": 0, "delta": value, "finish_reason": reason}]}
            for value, reason in ((delta, None), ({}, finish))
        ]
        if self.streamed_prompt_tokens is not None:
            tokens = self.streamed_prompt_tokens
            payloads.append({
                "choices": [],
                "usage": {"prompt_tokens": tokens, "completion_tokens": 20, "total_tokens": tokens + 20},
            })
        for payload in payloads:
            yield (
                "data: "
                + json.dumps({
                    "id": "synthetic-completion",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "zcode-protocol-fixture",
                    **payload,
                })
                + "\n\n"
            )
        yield "data: [DONE]\n\n"

    def generate_memory(self, body: dict[str, Any]) -> JSONResponse:
        """Public inference protocol for real scheduler worker processes, not an injected Runtime pipeline."""
        self.generation_requests.append(body)
        payload: dict[str, Any] | None = None
        for text in strings(body.get("messages", [])):
            try:
                value = json.loads(text)
            except ValueError:
                continue
            if isinstance(value, dict) and "evidence" in value:
                payload = value
                break
        assert payload is not None or not body.get("tools"), "generation_input_missing"
        payload = payload or {"evidence": []}
        if "proposal" in payload:
            proposal, related = payload["proposal"], payload["related"]
            duplicate = next(
                (item for item in related if (item["kind"], item["text"]) == (proposal["kind"], proposal["text"])),
                None,
            )
            value = {
                "action": "noop" if duplicate else "create",
                "compared_ids": [item["item_id"] for item in related],
                "target_ids": [duplicate["item_id"]] if duplicate else [],
                "content": None
                if duplicate
                else {
                    "kind": proposal["kind"],
                    "text": proposal["text"],
                    "description": "Synthetic project verification color",
                },
                "evidence_ids": [] if duplicate else proposal["evidence_ids"],
                "reason": "Already represented" if duplicate else "Independent synthetic source evidence",
            }
        else:
            candidates = []
            for item in payload["evidence"]:
                match = re.search(
                    r"In the synthetic (\w+) project, the verification color is (\w+-\d+)\.",
                    "\n".join(strings(item["content"])),
                )
                if match:
                    candidates.append({
                        "kind": "fact",
                        "text": match[0],
                        "description": f"{match[1]} project verification color",
                        "evidence_ids": [item["evidence_id"]],
                    })
            value = {"candidates": candidates}
        output = json.dumps(value)
        tools = body.get("tools", [])
        message = {"role": "assistant", "content": output}
        if tools:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "generation-result",
                        "type": "function",
                        "function": {"name": tools[0]["function"]["name"], "arguments": output},
                    }
                ],
            }
        return JSONResponse({
            "id": "synthetic-generation",
            "object": "chat.completion",
            "created": 1,
            "model": "memory-fixture",
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tools else "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130},
        })
