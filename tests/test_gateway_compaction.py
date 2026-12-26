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

import secrets
from typing import TypedDict

import httpx
import pytest

from powercontext.client.gateway_compaction import CompactionHarness, HarnessCheckpoint


class _Options(TypedDict):
    scope: str
    conversation: str
    state_token: str
    checkpoint: HarnessCheckpoint


_WINDOW = {
    "decision": "withhold",
    "reason_codes": ["context_window_exceeded"],
    "error": {"code": "context_length_exceeded"},
}


@pytest.mark.parametrize("confirmed", [False, True])
def test_harness_requires_confirmed_no_send_and_never_retries_twice(confirmed):
    calls = []
    history = [{"role": "user", "content": "x" * 2048}]

    def gateway(request):
        calls.append(request.url.path)
        return httpx.Response(400, json=_WINDOW, headers={"X-PC-Window-Refusal": "no-send"} if confirmed else {})

    def control(request):
        if request.method == "GET":
            return httpx.Response(200, json={"generation": "active"})
        operation = request.url.path.split("/")[-1]
        calls.append(operation)
        if operation == "snapshot":
            return httpx.Response(200, json={"ticket": "handoff", "blocks": []})
        return httpx.Response(200, json={"handle": "successor"})

    with (
        httpx.Client(transport=httpx.MockTransport(control), base_url="http://core") as core,
        httpx.Client(transport=httpx.MockTransport(gateway), base_url="http://gateway") as model,
    ):
        harness = CompactionHarness(
            core,
            state_token=secrets.token_hex(),
            scope="scope",
            conversation="session",
            handle="first",
            history=history,
        )
        response = harness.send(model, "/chat", {"messages": [{"role": "user", "content": "next"}]}, headers={})
        assert response.status_code == 400
        assert calls == (["/chat", "snapshot", "adopt", "/chat"] if confirmed else ["/chat"])
        if not confirmed:
            assert harness.history == history
            assert harness.handle == "first"


def test_codex_handoff_recovers_only_the_accepted_thread_and_transfers_once(tmp_path):
    from functools import partial

    from powercontext.client.gateway_compaction import stage_codex_summary

    calls = []

    def rpc(method, params):
        calls.append(method)
        if method == "thread/inject_items":
            item = params["items"][0]
            assert item["role"] == "assistant"
            assert "old text" in item["content"][0]["text"]
            return {}
        if method == "turn/start":
            assert params == {"threadId": "accepted", "input": [{"type": "text", "text": "next"}]}
            return {"turn": {"id": "one"}}
        return {"thread": {"id": "accepted"}}

    def control(request):
        import json

        if request.method == "GET":
            return httpx.Response(200, json={"generation": "active"})
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(200, json={"ticket": "handoff", "blocks": []})
        if request.url.path.endswith("/adopt"):
            assert json.loads(request.content)["host_thread"] == "accepted"
            calls.append("adopt")
        return httpx.Response(200, json={"handle": "successor", "execution_state": "idle"})

    def gateway(request):
        calls.append("gateway")
        return httpx.Response(400, json=_WINDOW, headers={"X-PC-Window-Refusal": "no-send"})

    options: _Options = {
        "state_token": secrets.token_hex(),
        "scope": "scope",
        "conversation": "session",
        "checkpoint": HarnessCheckpoint(tmp_path / "host", secrets.token_bytes(32)),
    }
    with (
        httpx.Client(transport=httpx.MockTransport(control), base_url="http://core") as core,
        httpx.Client(transport=httpx.MockTransport(gateway), base_url="http://gateway") as model,
    ):
        host = CompactionHarness(
            core,
            **options,
            handle="first",
            history=[{"role": "user", "content": "old text" * 500}],
            stage_thread=partial(stage_codex_summary, rpc),
        )
        host.send(model, "/chat", {"messages": [{"role": "user", "content": "next"}]}, headers={})
        restored = CompactionHarness.recover(core, **options)
        assert restored.resume_codex(rpc) == "accepted"
        assert restored.start_deferred_turn(rpc) == "one"
        with pytest.raises(RuntimeError, match="no confirmed"):
            CompactionHarness.recover(core, **options).start_deferred_turn(rpc)
        assert calls == ["gateway", "thread/start", "thread/inject_items", "adopt", "thread/resume", "turn/start"]


def test_corrupt_or_uncertain_checkpoint_never_reissues_a_model_call(tmp_path):
    from cryptography.exceptions import InvalidTag

    path = tmp_path / "host"
    options: _Options = {
        "state_token": secrets.token_hex(),
        "scope": "scope",
        "conversation": "session",
        "checkpoint": HarnessCheckpoint(path, secrets.token_bytes(32)),
    }

    def lose_reply(request):
        raise httpx.ReadTimeout("lost")

    with httpx.Client(transport=httpx.MockTransport(lose_reply), base_url="http://gateway") as model:
        host = CompactionHarness(model, **options, handle="first", history=[])
        with pytest.raises(httpx.ReadTimeout):
            host.send(model, "/chat", {"messages": [{"role": "user", "content": "next"}]}, headers={})
        with pytest.raises(RuntimeError, match="unresolved model send"):
            CompactionHarness.recover(model, **options)
        with pytest.raises(InvalidTag):
            other = options.copy()
            other["conversation"] = "other"
            CompactionHarness.recover(model, **other)
        path.write_bytes(path.read_bytes()[:-1])
        with pytest.raises(InvalidTag):
            CompactionHarness.recover(model, **options)
