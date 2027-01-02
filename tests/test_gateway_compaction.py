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

import json
import multiprocessing
import os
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
@pytest.mark.parametrize("headers", [{}, {"x-powercontext-scope-id": "other"}])
def test_harness_requires_confirmed_no_send_and_never_retries_twice(confirmed, headers):
    calls = []
    history = [{"role": "user", "content": "x" * 2048}]

    def gateway(request):
        assert request.headers.get_list("X-PowerContext-Scope-ID") == ["scope"]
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
        response = harness.send(model, "/chat", {"messages": [{"role": "user", "content": "next"}]}, headers=headers)
        assert response.status_code == 400
        assert calls == (["/chat", "snapshot", "adopt", "/chat"] if confirmed else ["/chat"])
        if not confirmed:
            assert harness.history == history
            assert harness.handle == "first"


def test_first_turn_window_refusal_allows_shorter_input_after_recovery(tmp_path):
    options: _Options = {
        "state_token": secrets.token_hex(),
        "scope": "project",
        "conversation": "session",
        "checkpoint": HarnessCheckpoint(tmp_path / "host", secrets.token_bytes(32)),
    }
    long_input = [{"role": "user", "content": "long " * 2048}]
    shorter = [{"role": "user", "content": "short"}]
    answer = {"role": "assistant", "content": "ok"}
    sent = []

    def control(request):
        if request.method == "GET":
            return httpx.Response(200, json={"generation": "active"})
        assert request.url.path.endswith("/resolve")
        return httpx.Response(200, json={"handle": "first", "execution_state": "failed"})

    def gateway(request):
        sent.append(json.loads(request.content)["messages"])
        if len(sent) == 1:
            return httpx.Response(400, json=_WINDOW, headers={"X-PC-Window-Refusal": "no-send"})
        return httpx.Response(200, json={"choices": [{"message": answer}]})

    with (
        httpx.Client(transport=httpx.MockTransport(control), base_url="http://core") as core,
        httpx.Client(transport=httpx.MockTransport(gateway), base_url="http://gateway") as model,
    ):
        host = CompactionHarness(core, **options, handle="first", history=[])
        refusal = host.send(model, "/chat", {"messages": long_input}, headers={})
        assert refusal.status_code == 400 and refusal.json() == _WINDOW
        assert sent == [long_input]
        assert host.history == [] and host.deferred_user == []
        restored = CompactionHarness.recover(core, **options)
        assert restored.send(model, "/chat", {"messages": shorter}, headers={}).is_success
        assert sent == [long_input, shorter]
        assert restored.history == [*shorter, answer]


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


def test_native_trigger_reserves_headroom_and_includes_the_cold_turn_and_summary():
    from dataclasses import replace
    from fractions import Fraction

    from powercontext.client.gateway_compaction import CompactionTrial, codex_compaction_settings

    trial = CompactionTrial(
        trigger_tokens=5100,
        stable_input=33054,
        stable_cached=31761,
        compact_input=12276,
        compact_cached=7747,
        cached_price_bps=1000,
        summary_cost_tokens=0,
    )

    def limit(sample):
        return codex_compaction_settings(window_tokens=16000, reserve_tokens=2000, trial=sample)[
            "model_auto_compact_token_limit"
        ]

    assert trial.savings() == Fraction(-8346, 10)
    assert limit(None) == limit(trial) == 14000
    saving = replace(trial, cached_price_bps=2000)
    assert limit(saving) == 5100
    assert limit(replace(saving, summary_cost_tokens=1600)) == 14000
    assert limit(replace(saving, trigger_tokens=15500)) == 14000
    with pytest.raises(ValueError, match="usage"):
        limit(replace(trial, stable_cached=40000))


def test_native_summary_requires_matching_events_and_actual_adopted_history():
    from powercontext.client.gateway_compaction import CodexAutoCompaction

    def control(request):
        if request.method == "GET":
            return httpx.Response(200, json={"generation": "active"})
        assert request.url.path.endswith("/snapshot")
        return httpx.Response(200, json={"ticket": "handoff", "blocks": []})

    with httpx.Client(transport=httpx.MockTransport(control), base_url="http://core") as core:
        host = CompactionHarness(
            core, state_token=secrets.token_hex(), scope="scope", conversation="session", handle="old", history=[]
        )
        controller = CodexAutoCompaction(host, "thread")
        item = {"type": "contextCompaction", "id": "compact"}
        params = {"threadId": "thread", "turnId": "turn", "item": item}
        body = {"store": False, "input": [{"role": "user", "content": "prompt"}]}
        controller.observe({"method": "item/started", "params": {**params, "threadId": "other"}})
        with pytest.raises(TimeoutError):
            controller.before_request(body, timeout=0)
        controller.observe({"method": "item/started", "params": params})
        assert controller.before_request(body)[1] == {"X-PowerContext-Turn": "internal"}
        summary = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "retained"}]}
        controller.observe({"method": "rawResponseItem/completed", "params": {**params, "item": summary}})
        controller.observe({"method": "item/completed", "params": params})
        assert host.handle == "old"
        controller.observe({"method": "item/completed", "params": {**params, "item": {"type": "userMessage"}}})
        with pytest.raises(ValueError, match="adopted prefix"):
            controller.before_request(body)
        assert host.handle == "old"


def test_native_tool_continuation_requires_complete_matching_inline_results():
    from powercontext.client.gateway_compaction import CodexAutoCompaction

    with httpx.Client() as core:
        host = CompactionHarness(
            core, state_token=secrets.token_hex(), scope="scope", conversation="session", handle="old", history=[]
        )
        controller = CodexAutoCompaction(host, "thread", max_output_tokens=256)

        def observe(item):
            controller.observe({
                "method": "rawResponseItem/completed",
                "params": {"threadId": "thread", "turnId": "turn", "item": item},
            })

        first = {"type": "function_call", "call_id": "a", "name": "lookup", "arguments": "{}"}
        second = {**first, "call_id": "b"}
        a = {"type": "function_call_output", "call_id": "a", "output": "one"}
        b = {"type": "function_call_output", "call_id": "b", "output": "two"}
        request = {"input": [first, second, b, a], "store": False}
        for item in (first, second, b):
            observe(item)
        with pytest.raises(RuntimeError, match="unexpected tool continuation"):
            controller.before_request(request, timeout=0)
        observe(a)
        with pytest.raises(ValueError, match="tool history mismatch"):
            controller.before_request({**request, "input": [first, second, b, {**a, "output": "changed"}]})
        with pytest.raises(ValueError, match="output budget"):
            controller.before_request({**request, "max_output_tokens": 257})
        approved, headers = controller.before_request(request)
        assert approved == {**request, "max_output_tokens": 256}
        assert headers == {}
        with pytest.raises(RuntimeError, match="unexpected tool continuation"):
            controller.before_request(request, timeout=0)


def _dispatch(directory, key, execute, *, call="call", port=8123, handle="epoch", tool="lookup"):
    from powercontext.client.gateway_compaction import CodexAutoCompaction, ToolJournal

    with httpx.Client() as core:
        host = CompactionHarness(
            core, state_token=secrets.token_hex(), scope="scope", conversation="session", handle=handle, history=[]
        )
        controller = CodexAutoCompaction(host, "thread")
        identity = {"threadId": "thread", "turnId": "turn"}
        item = {"type": "function_call", "call_id": call, "name": "lookup", "arguments": json.dumps({"port": port})}
        controller.observe({"method": "rawResponseItem/completed", "params": {**identity, "item": item}})
        params = {**identity, "callId": call, "tool": tool, "arguments": {"port": port}}
        return controller.run_tool({"method": "item/tool/call", "params": params}, ToolJournal(directory, key), execute)


def _tool_worker(directory, key, started, resume):
    def execute():
        started.set()
        if not resume.wait(30):
            raise TimeoutError
        return {"success": True, "contentItems": [{"type": "inputText", "text": "private result"}]}

    _dispatch(directory, key, execute)


@pytest.mark.skipif(os.name != "posix", reason="local POSIX journal")
@pytest.mark.parametrize("crash", [False, True])
def test_tool_receipt_survives_process_exit_and_prevents_reexecution(tmp_path, crash):
    from cryptography.exceptions import InvalidTag

    context = multiprocessing.get_context("spawn")
    started, resume = context.Event(), context.Event()
    key = secrets.token_bytes(32)
    worker = context.Process(target=_tool_worker, args=(tmp_path, key, started, resume))

    def unexpected():
        pytest.fail("tool executed again")

    worker.start()
    try:
        assert started.wait(15)
        with pytest.raises(RuntimeError, match="unresolved"):
            _dispatch(tmp_path, key, unexpected)
        if crash:
            worker.terminate()
        else:
            resume.set()
        worker.join(15)
        assert not worker.is_alive()
        if crash:
            with pytest.raises(RuntimeError, match="unresolved"):
                _dispatch(tmp_path, key, unexpected)
        else:
            assert worker.exitcode == 0
            assert _dispatch(tmp_path, key, unexpected, handle="successor") == {
                "success": True,
                "contentItems": [{"type": "inputText", "text": "private result"}],
            }
        with pytest.raises(ValueError, match="dynamic tool request mismatch"):
            _dispatch(tmp_path, key, unexpected, tool="different")
        with pytest.raises(ValueError, match="conflicting"):
            _dispatch(tmp_path, key, unexpected, port=1234)
        with pytest.raises(RuntimeError, match="reconcile"):
            _dispatch(tmp_path, key, unexpected, call="replacement")
        with pytest.raises(InvalidTag):
            _dispatch(tmp_path, secrets.token_bytes(32), unexpected)
        assert all(b"private result" not in file.read_bytes() for file in tmp_path.iterdir())
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join()


@pytest.mark.parametrize("mode", ["between_turns", "mid_turn", "after_compaction"])
def test_native_adoption_binds_retained_users_across_instruction_groups(mode):
    from powercontext.client.gateway_compaction import CodexAutoCompaction

    def control(request):
        if request.method == "GET":
            return httpx.Response(200, json={"generation": "active"})
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(200, json={"ticket": "handoff", "blocks": []})
        assert json.loads(request.content)["adopted_history"] == retained
        return httpx.Response(200, json={"handle": "next"})

    retained = [
        {"role": "user", "content": [{"type": "input_text", "text": text}]}
        for text in ("first", "second", "wrapped\nsummary")
    ]
    policy = {"role": "developer", "content": "policy"}
    context = {"role": "developer", "content": "context"}
    history = [policy, context, *retained]
    if mode == "after_compaction":
        history = [policy, retained[0], context, *retained[1:]]
    elif mode == "between_turns":
        history.append({"role": "user", "content": "new"})
    with httpx.Client(transport=httpx.MockTransport(control), base_url="http://core") as core:
        host = CompactionHarness(
            core, state_token=secrets.token_hex(), scope="scope", conversation="session", handle="old", history=[]
        )
        controller = CodexAutoCompaction(host, "thread")
        params = {"threadId": "thread", "turnId": "turn", "item": {"type": "contextCompaction", "id": "cut"}}
        prompt = retained[:2]
        if mode != "between_turns":
            call = {"type": "function_call", "call_id": "a", "name": "lookup", "arguments": "{}"}
            result = {"type": "function_call_output", "call_id": "a", "output": "one"}
            for item in (call, result):
                controller.observe({"method": "rawResponseItem/completed", "params": {**params, "item": item}})
            prompt = [*prompt, call, result, {"role": "user", "content": "summarize"}]
        controller.observe({"method": "item/started", "params": params})
        controller.before_request({"store": False, "input": prompt})
        summary = {"role": "assistant", "content": [{"type": "output_text", "text": "summary"}]}
        controller.observe({"method": "rawResponseItem/completed", "params": {**params, "item": summary}})
        controller.observe({"method": "item/completed", "params": params})
        if mode == "between_turns":
            controller.observe({"method": "item/completed", "params": {**params, "item": {"type": "userMessage"}}})
        controller.before_request({"store": False, "input": history})
        assert host.handle == "next"
