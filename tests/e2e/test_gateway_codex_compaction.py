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


"""Real Codex local compaction, managed Gateway, SQLite Core and a loopback provider."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread, Timer

import pytest

from powercontext.client.gateway_compaction import (
    CodexAutoCompaction,
    CompactionHarness,
    codex_compaction_settings,
)
from tests.e2e.test_gateway_http1_lifecycle import (
    _KEY,
    _gateway,
    _lifecycle_core,
    _mount_replay_server,
    _open_session_epoch,
    _Provider,
    _read_first_block,
)
from tests.e2e.test_gateway_http1_lifecycle import (
    gateway_binary as gateway_binary,
)


def _run_codex(executable, directory, gateway, host, statuses):
    work = directory / "empty"
    home = directory / "codex"
    work.mkdir()
    home.mkdir()
    token = secrets.token_hex(32)

    class Relay(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            pass

        def do_POST(self):
            if self.path != "/v1/responses" or self.headers.get("Authorization") != "Bearer " + token:
                self.send_error(403)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            request, extra = controller.before_request(body)
            response = gateway.post(
                "/gateway/v1/responses",
                json=request,
                headers={**extra, "Authorization": "Bearer " + _KEY, "X-PowerContext-Conversation-ID": "session"},
            )
            statuses.append(response.status_code)
            self.send_response(response.status_code)
            self.send_header("Content-Type", response.headers["Content-Type"])
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

    with ThreadingHTTPServer(("127.0.0.1", 0), Relay) as relay:
        options = {
            "model": "test",
            "model_provider": "pc",
            "model_providers.pc.name": "PowerContext",
            "model_providers.pc.base_url": f"http://127.0.0.1:{relay.server_port}/v1",
            "model_providers.pc.env_key": "LOCAL_TEST_KEY",
            "model_providers.pc.request_max_retries": 0,
            "model_providers.pc.stream_max_retries": 0,
            **codex_compaction_settings(window_tokens=96000, reserve_tokens=32000),
        }
        command = [executable, "app-server"]
        for key, value in options.items():
            command.extend(["-c", f"{key}={json.dumps(value)}"])
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "CODEX_HOME": str(home), "LOCAL_TEST_KEY": token}
        worker = Thread(target=relay.serve_forever)
        worker.start()
        try:
            with subprocess.Popen(
                command,
                cwd=work,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            ) as proc:
                timer = Timer(60, proc.kill)
                timer.start()
                try:
                    controller = _start_thread(proc, host)
                    journal = "server"
                    for number in range(2):
                        _turn(proc, controller, number, journal)
                    assert host.thread_id == controller.thread
                finally:
                    timer.cancel()
                    proc.kill()
        finally:
            relay.shutdown()
            worker.join()


def _start_thread(proc, host):
    def rpc(method, params):
        proc.stdin.write(json.dumps({"id": 1, "method": method, "params": params}) + "\n")
        proc.stdin.flush()
        for line in proc.stdout:
            event = json.loads(line)
            if event.get("id") == 1:
                return event["result"]
        pytest.fail("Codex exited before RPC completion")

    rpc("initialize", {"clientInfo": {"name": "pc_test", "version": "1.0"}, "capabilities": {"experimentalApi": True}})
    proc.stdin.write('{"method":"initialized"}\n')
    tool = {
        "type": "function",
        "name": "lookup_port",
        "description": "Look up the port",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    }
    thread = rpc(
        "thread/start",
        {"approvalPolicy": "never", "sandbox": "read-only", "experimentalRawEvents": True, "dynamicTools": [tool]},
    )
    return CodexAutoCompaction(host, thread["thread"]["id"], max_output_tokens=64)


def _turn(proc, controller, number, journal):
    params = {"threadId": controller.thread, "input": [{"type": "text", "text": f"Alpha port {number}"}]}
    proc.stdin.write(json.dumps({"id": number + 2, "method": "turn/start", "params": params}) + "\n")
    proc.stdin.flush()
    for line in proc.stdout:
        event = json.loads(line)
        if event.get("method") == "item/tool/call":
            assert event["params"]["threadId"] == controller.thread
            assert event["params"]["tool"] == "lookup_port"
            result = controller.run_tool(
                event,
                journal,
                lambda: {"success": True, "contentItems": [{"type": "inputText", "text": "fixture result 8345"}]},
            )
            proc.stdin.write(json.dumps({"id": event["id"], "result": result}) + "\n")
            proc.stdin.flush()
        else:
            controller.observe(event)
        if event.get("method") == "turn/completed":
            assert event["params"]["turn"]["status"] == "completed"
            return
    pytest.fail("Codex stopped before completing the turn")


@pytest.mark.parametrize("mode", ["text", "tool", "mid_turn", "block_tool", "refuse_summary", "repeat", "twice"])
def test_native_auto_compaction(tmp_path, short_tmp_path, monkeypatch, gateway_binary, mode):
    executable = shutil.which("codex")
    if not executable:
        pytest.skip("requires Codex app-server with experimental raw events")
    _mount_replay_server(monkeypatch)
    protocol = "openai-responses"
    token = secrets.token_hex(32)
    uds = short_tmp_path / "core.sock"
    settings = {
        "PC_GATEWAY_STATE_TOKEN": token,
        "PC_GATEWAY_DEV_REPLAY_KEY": secrets.token_hex(32),
        "PC_GATEWAY_INJECTION": "on",
        "PC_GATEWAY_STEERING": "off",
        "PC_GATEWAY_SEDIMENT": "off",
    }
    sent = []
    statuses = []
    forbidden = {"block_tool": ["fixture result 8345"], "refuse_summary": ["Preserve the port."]}.get(mode, [])
    trigger = 2 if mode == "tool" else 1

    def reply(request):
        sent.append(request["input"])
        count = 85000 if len(sent) == trigger or (mode == "twice" and len(sent) == 3) else 1000
        provider.usage = {
            "input_tokens": count,
            "output_tokens": 1,
            "total_tokens": count + 1,
            "input_tokens_details": {"cached_tokens": 0},
        }
        if (len(sent) == 1 and mode not in ("text", "twice")) or (len(sent) == 3 and mode in ("repeat", "twice")):
            return {
                "id": f"fc_{len(sent)}",
                "type": "function_call",
                "name": "lookup_port",
                "arguments": "{}",
                "call_id": f"call_{len(sent)}",
                "status": "completed",
            }
        if mode == "twice" and len(sent) == 4:
            return "Keep the second port."
        return "Preserve the port." if len(sent) == trigger + 1 else "OK"

    with _Provider(protocol, reply) as provider:
        endpoint = f"http://127.0.0.1:{provider.server_port}/provider"
        worker = Thread(target=provider.serve_forever)
        worker.start()
        try:
            with (
                _lifecycle_core(
                    tmp_path, uds, endpoint, protocol, epoch_key=token, native_codex=True, forbidden_values=forbidden
                ) as (core, scope),
                _gateway(gateway_binary, tmp_path, uds, endpoint, scope, extra_env=settings) as (_, gateway, _),
            ):
                handle = _open_session_epoch(core, scope, protocol, token)
                core.post(
                    "/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": "Alpha port stays at 8123."}
                ).raise_for_status()
                host = CompactionHarness(
                    core, state_token=token, scope=scope, conversation="session", handle=handle, history=[]
                )
                if forbidden:
                    with pytest.raises(RuntimeError, match="compaction interrupted"):
                        _run_codex(executable, tmp_path, gateway, host, statuses)
                    assert len(sent) == (1 if mode == "block_tool" else 2)
                    assert statuses == [200, 403]
                    assert host.handle == handle
                    assert _read_first_block(core, scope, token, handle)["message_position"] >= 0
                    return
                if mode == "repeat":
                    with pytest.raises(RuntimeError, match="reconcile repeated"):
                        _run_codex(executable, tmp_path, gateway, host, statuses)
                    assert len(sent) == 3
                    return
                _run_codex(executable, tmp_path, gateway, host, statuses)
                assert host.handle != handle
                if mode == "twice":
                    assert len(sent) == 5
                    assert "Preserve the port." in json.dumps(sent[2])
                    assert "fixture result 8345" in json.dumps(sent[3])
                    assert "Keep the second port." in json.dumps(sent[4])
                    assert "function_call_output" not in json.dumps(sent[4])
                    assert _read_first_block(core, scope, token, host.handle)["message_position"] == len(sent[4]) - 1
                    return
                assert len(sent) == (3 if mode == "text" else 4)
                if mode != "text":
                    assert "fixture result 8345" in json.dumps(sent[trigger])
                    assert "function_call_output" not in json.dumps(sent[trigger + 1])
                assert "8123" in json.dumps(sent[trigger])
                assert "Preserve the port." in json.dumps(sent[trigger + 1])
                assert (
                    _read_first_block(core, scope, token, host.handle)["message_position"] == len(sent[trigger + 1]) - 1
                )
        finally:
            provider.shutdown()
            worker.join()


def test_native_adoption_during_queued_delivery(tmp_path, short_tmp_path, monkeypatch):
    """Exercise the UDS contract with the Gateway completion write deliberately held back."""
    _mount_replay_server(monkeypatch)
    protocol = "openai-responses"
    token = secrets.token_hex(32)
    epochs = "/_powercontext/private/gateway-epochs/"
    compaction = "/private/gateway-sessions/v1/compaction/"
    with _lifecycle_core(
        tmp_path,
        short_tmp_path / "core.sock",
        "http://127.0.0.1:8080/provider",
        protocol,
        epoch_key=token,
        native_codex=True,
    ) as (core, scope):
        handle = _open_session_epoch(core, scope, protocol, token)
        core.headers["X-PowerContext-Gateway-State"] = token
        generation = core.get(epochs + "process").raise_for_status().json()["generation"]
        session = {"scope_id": scope, "conversation_id": "powercontext:session", "generation": generation}

        def command(path, **fields):
            return core.post(path, json={**session, **fields}).raise_for_status()

        def start_delivery():
            current = command(epochs + "resolve", handle=handle).json()
            execution = command(epochs + "acquire", handle=handle, version=current["version"], owner="gateway").json()
            for step in ("sending", "before_release", "release_authorized"):
                command(epochs + "advance", execution=execution, step=step)
            return execution

        def evidence(item):
            source = {"handle": handle, "native_item": item, "history_digest": "a" * 64}
            ticket = command(compaction + "snapshot", **source).json()["ticket"]
            return {
                **session,
                **source,
                "ticket": ticket,
                "host_thread": "thread",
                "adopted_history": [{"role": "user", "content": [{"type": "input_text", "text": "summary"}]}],
                "summary_digest": sha256(b"summary").hexdigest(),
            }

        def adopt(body):
            return core.post(compaction + "adopt", json=body)

        stale = evidence("previous")
        previous = start_delivery()
        with ThreadPoolExecutor(max_workers=1) as pool:
            snapshot = pool.submit(evidence, "current")
            with pytest.raises(TimeoutError):
                snapshot.result(timeout=0.2)
            command(epochs + "advance", execution=previous, step="completed")
            body = snapshot.result(timeout=5)
        execution = start_delivery()
        assert adopt(stale).status_code == 409
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(adopt, body)
            with pytest.raises(TimeoutError):
                pending.result(timeout=0.2)
            command(epochs + "advance", execution=execution, step="completed")
            successor = pending.result(timeout=5).raise_for_status().json()
        assert successor["handle"] != handle
        assert adopt(body).raise_for_status().json() == successor

        handle = successor["handle"]
        interrupted = evidence("interrupted")
        execution = start_delivery()
        # Without a completion, the bounded wait must fail closed and leave the owner intact.
        assert adopt(interrupted).status_code == 409
        command(epochs + "advance", execution=execution, step="unknown")
        assert adopt(interrupted).status_code == 409
