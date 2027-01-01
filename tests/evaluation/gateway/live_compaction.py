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
"""Opt-in Codex subscription benchmark against the isolated #3509 checkout.

Run one arm per process. Only the loopback fixture and synthetic traces enter the model.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import secrets
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
from compaction_workload import STAGES, expected, prompts, trace

MODEL = "gpt-6-luna"
TARGET = "https://chatgpt.com/backend-api/codex/responses"
PROTO = "openai-responses"
CALL_LIMIT = 32


def emit(event, **data):
    print(json.dumps({"event": event, **data}), flush=True)


class CurrentRequests:
    """Bind HTTP dispatch to the corresponding app-server notification."""

    def __init__(self):
        self.ready = queue.Queue()
        self.pending = None
        self.tools = set()
        self.condition = threading.Condition()

    def observe(self, method, params):
        with self.condition:
            self._observe(method, params)
            self.condition.notify_all()

    def _observe(self, method, params):
        item = params.get("item", {})
        kind = item.get("type")
        if kind == "contextCompaction" and method == "item/started":
            if self.pending or not item.get("id"):
                message = "ambiguous compaction start"
                raise ValueError(message)
            self.pending = (params["turnId"], item["id"])
            self.ready.put("summary")
        elif kind == "contextCompaction" and method == "item/completed":
            if self.pending != (params["turnId"], item["id"]):
                message = "unmatched compaction completion"
                raise ValueError(message)
            self.pending = None
            if self.tools:
                self.tools.clear()
                self.ready.put("continuation")
        elif method == "item/completed" and kind == "userMessage":
            if self.pending:
                message = "user message during compaction"
                raise ValueError(message)
            self.ready.put("user")
        elif method == "rawResponseItem/completed" and kind == "function_call_output":
            self.tools.add(item["call_id"])

    def classify(self, body):
        last = body["input"][-1]
        if last.get("type") == "function_call_output":
            with self.condition:
                if not self.condition.wait_for(lambda: last["call_id"] in self.tools, timeout=5) or self.pending:
                    message = "unconfirmed tool continuation"
                    raise ValueError(message)
                self.tools.clear()
            return "continuation"
        kind = self.ready.get(timeout=5)
        if (kind == "summary") != bool(self.pending):
            message = "ambiguous request ordering"
            raise ValueError(message)
        return kind


def counters(gw):
    response = gw.get("/gateway/metrics")
    response.raise_for_status()
    values = dict(line.split()[:2] for line in response.text.splitlines() if line.startswith("powercontext_gateway_"))
    return tuple(
        int(values["powercontext_gateway_" + name])
        for name in (
            'prepare_total{result="prepared"}',
            'prepare_total{result="failed"}',
            "injected_contexts_total",
            "injected_bytes_total",
        )
    )


def seed(core, scope):
    prepared = {}
    stage = " ".join(STAGES)
    keywords = sorted({w for _, prompt, _ in prompts() for w in re.findall("[a-z0-9]+", prompt.lower())})
    text = f"Alpha port stays at 8123. Runbook for {stage}. Search keywords: " + " ".join(keywords)
    core.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text}).raise_for_status()
    for index, (_, prompt, _) in enumerate(prompts()):
        value = (
            core
            .post("/v1/context/prepare", json={"scope_id": scope, "query": prompt, "max_bytes": 8192})
            .raise_for_status()
            .json()
        )
        prepared[index] = "\n".join(line for line in value["content"].splitlines() if "8123" in line)

        emit(event="seed", turn=index, bytes=len(prepared[index].encode()))
        if "8123" not in prepared[index]:
            message = "empty recall"
            raise RuntimeError(message)
    return prepared


def start_session(core, scope, key):
    path = "/_powercontext/private/gateway-epochs"
    h = {"X-PowerContext-Gateway-State": key}
    session = "native"
    gen = core.get(path + "/process", headers=h).raise_for_status().json()["generation"]
    handle = (
        core
        .post(
            path + "/open",
            headers=h,
            json={
                "scope_id": scope,
                "conversation_id": "powercontext:" + session,
                "generation": gen,
                "establishment_reference": "sample-" + session,
                "expires_at": int(time.time()) + 3600,
                "compatibility": json.dumps([PROTO, "model", MODEL, "epoch-v1"], separators=(",", ":")),
            },
        )
        .raise_for_status()
        .json()["handle"]
    )
    return handle


def snapshot(core, scope, key, host, old, turn):
    headers = {"X-PowerContext-Gateway-State": key}
    gen = (
        core
        .get("/_powercontext/private/gateway-epochs/process", headers=headers)
        .raise_for_status()
        .json()["generation"]
    )
    rows = []
    after = None
    while True:
        page = (
            core
            .post(
                "/private/gateway-sessions/v1/blocks/read",
                headers=headers,
                json={
                    "scope_id": scope,
                    "conversation_id": "powercontext:native",
                    "generation": gen,
                    "handle": host.handle,
                    "after": after,
                },
            )
            .raise_for_status()
            .json()
        )
        rows.extend(page["blocks"])
        after = page["next_after"]
        if not after:
            break
    if not rows and host.handle == old:
        message = "missing injection"
        raise RuntimeError(message)
    emit(
        event="history",
        turn=turn,
        adopted=old != host.handle,
        blocks=len(rows),
        nonempty=sum(bool(x["content"]) for x in rows),
    )


def run(directory, arm, threshold):  # noqa: C901 - one isolated lifecycle for the app-server and relay
    from contextlib import ExitStack

    t: Any = import_module("tests.e2e.test_gateway_http1_lifecycle")
    client_module = import_module("powercontext.client.gateway_compaction")
    key = secrets.token_hex(32)
    local = secrets.token_hex(24)
    marker = secrets.token_hex(8)
    turn = -1
    current = CurrentRequests()
    model_lock = threading.Lock()
    controller = None
    remaining = CALL_LIMIT
    real_server = t._running_server

    def isolated(d, uds, env):
        env["POWERCONTEXT_SERVER_INFERENCE"] = json.dumps({
            "protection": {
                "mode": "enforcing",
                "targets": {
                    "model": {
                        "model": MODEL,
                        "endpoint": TARGET,
                        "protocol": PROTO,
                        "allow_streaming": True,
                        "allowed_cache_retention": ["provider-default"],
                        "context_window_tokens": 220000,
                        "max_output_tokens": 1024,
                        "validated_utf8_token_bound": True,
                    }
                },
            }
        })
        return real_server(d, uds, env)

    class Relay(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002 - standard library override
            pass

        def data(self, obj):
            data = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/health":
                return self.data({"status": "ok", "auth_mode": "dev", "version": "0.6.0"})
            self.send_error(404)

        def do_POST(self):
            if self.headers.get("Authorization") != "Bearer " + local and self.headers.get("X-API-Key") != local:
                self.send_error(403)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/v1/search/search" and arm == "managed":
                uri = f"viking://user/default/memories/alpha{turn}.md"
                hit = uri not in body.get("exclude_uris", [])
                emit(event="recall", turn=turn, hit=hit)
                return self.data({"entries": [{"uri": uri}] if hit else [], "rendered": prepared[turn] if hit else ""})
            if self.path != ("/v1/responses" if arm == "managed" else "/gateway/v1/responses") or remaining <= 0:
                self.send_error(403)
                return
            if not model_lock.acquire(blocking=False):
                emit("failure", kind="concurrent_dispatch")
                self.send_error(409)
                return
            try:
                self.forward(body)
            except Exception as error:
                emit("failure", kind=type(error).__name__)
                raise
            finally:
                model_lock.release()

        def forward(self, body):  # noqa: C901 - keep dispatch and usage on the same request
            nonlocal remaining
            remaining -= 1
            summary = arm == "managed" and not body.get("stream")
            if arm == "managed":
                emit(
                    event="assembly",
                    turn=turn,
                    summary=summary,
                    cut="gateway-compaction" in str(body["input"]),
                    recall="Alpha port stays at 8123." in str(body["input"]),
                )
                body["stream"] = True
            body["instructions"] = "Trial " + marker + "\n" + body.get("instructions", "")
            body["prompt_cache_key"] = marker
            kind = None
            try:
                if arm == "current":
                    kind = current.classify(body)
                    summary = kind == "summary"
                if controller is not None:
                    body, extra = controller.before_request(body)
                else:
                    body["max_output_tokens"] = 1024
                    extra = {"X-PowerContext-Turn": "internal"} if summary else {}
            except Exception as e:
                emit("failure", kind=type(e).__name__)
                self.send_error(409)
                return
            dispatch = CALL_LIMIT - remaining
            baseline = counters(gw) if kind else None
            emit("dispatch", turn=turn, summary=bool(extra), dispatch=dispatch, kind=kind)
            start = time.monotonic()
            res = gw.post(
                "/gateway/v1/responses",
                json=body,
                headers={**extra, "Authorization": "Bearer " + t._KEY, "X-PowerContext-Conversation-ID": "native"},
                timeout=80,
            )
            if baseline is not None:
                delta = [a - b for a, b in zip(counters(gw), baseline, strict=True)]
                emit(
                    "injection", dispatch=dispatch, prepared=delta[0], failed=delta[1], contexts=delta[2], size=delta[3]
                )
            if res.status_code != 200:
                emit("failure", status=res.status_code, turn=turn)
            response = None
            for line in res.text.splitlines():
                if (
                    line.startswith("data:")
                    and "response.completed" in line
                    and json.loads(line[5:]).get("type") == "response.completed"
                ):
                    response = json.loads(line[5:])["response"]
                    u = response["usage"]
                    emit(
                        event="request",
                        dispatch=dispatch,
                        turn=turn,
                        summary=bool(extra),
                        input=u["input_tokens"],
                        cached=u["input_tokens_details"]["cached_tokens"],
                        output=u["output_tokens"],
                        ms=round(1000 * (time.monotonic() - start)),
                    )
            if res.status_code == 200 and response is None:
                self.send_error(502)
                return
            if arm == "managed" and summary and response is not None:
                return self.data(response)
            self.send_response(res.status_code)
            self.send_header("Content-Type", res.headers["content-type"])
            self.send_header("Content-Length", str(len(res.content)))
            self.end_headers()
            self.wfile.write(res.content)

    with ExitStack() as stack:
        patch = stack.enter_context(pytest.MonkeyPatch.context())
        t._mount_replay_server(patch)
        patch.setattr(t, "_running_server", isolated)
        uds = directory / "c.sock"
        settings = {
            "PC_GATEWAY_INJECTION": "off" if arm == "managed" else "on",
            "PC_GATEWAY_STEERING": "off",
            "PC_GATEWAY_SEDIMENT": "off",
            "PC_GATEWAY_PREFIX_EXTRACTION": "off",
            "PC_GATEWAY_SUBSCRIPTION": "codex",
            "PC_GATEWAY_SUBSCRIPTION_CREDENTIALS": str(Path.home() / ".codex/auth.json"),
            "PC_GATEWAY_MAX_ATTEMPTS": "1",
        }
        if arm == "native":
            settings.update(PC_GATEWAY_STATE_TOKEN=key, PC_GATEWAY_DEV_REPLAY_KEY=secrets.token_hex(32))
        core, scope = stack.enter_context(t._lifecycle_core(directory, uds, TARGET, PROTO, epoch_key=key))
        prepared = seed(core, scope)
        handle = start_session(core, scope, key)
        _, gw, _ = stack.enter_context(
            t._gateway(Path(os.environ["GATEWAY_BINARY"]), directory, uds, TARGET, scope, extra_env=settings)
        )
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Relay))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        bridge = f"http://127.0.0.1:{server.server_port}"
        url = bridge + "/gateway"
        if arm == "managed":
            url = stack.enter_context(
                import_module("openviking_arm").managed(
                    directory, bridge, local, MODEL, threshold, lambda **data: emit("cut", turn=turn, **data)
                )
            )
        d = directory
        work = d / "empty"
        work.mkdir()
        home = d / "codex"
        home.mkdir()
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "CODEX_HOME": str(home), "PC_TEST_KEY": local}
        opts = ["codex", "app-server", "-c", 'model="' + MODEL + '"']
        for v in [
            'web_search="disabled"',
            'model_provider="pc"',
            'model_providers.pc.name="PowerContext"',
            'model_providers.pc.base_url="' + url + '/v1"',
            'model_providers.pc.env_key="PC_TEST_KEY"',
            'model_providers.pc.http_headers={"X-PowerContext-Conversation-ID"="native"}',
            "model_providers.pc.request_max_retries=0",
            "model_providers.pc.stream_max_retries=0",
            'model_reasoning_effort="none"',
        ]:
            opts += ["-c", v]

        opts += [
            "-c",
            "model_auto_compact_token_limit=" + str(110000 if arm == "managed" else threshold),
            "-c",
            'model_auto_compact_token_limit_scope="total"',
        ]
        proc = stack.enter_context(
            subprocess.Popen(
                opts,
                cwd=work,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
        )
        stdin, stdout = proc.stdin, proc.stdout
        assert stdin is not None and stdout is not None

        def start():
            rpc(
                "initialize",
                {"clientInfo": {"name": "pc_dev", "version": "1.0"}, "capabilities": {"experimentalApi": True}},
            )
            send({"method": "initialized"})

        def send(obj):
            stdin.write(json.dumps(obj) + "\n")
            stdin.flush()

        def rpc(method, params):
            send({"method": method, "params": params, "id": 1})
            for line in stdout:
                o = json.loads(line)
                if o.get("id") == 1 and "method" not in o:
                    if "error" in o:
                        raise RuntimeError(method)
                    return o["result"]
            raise RuntimeError

        def stop():
            proc.terminate()
            try:
                proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

        try:
            start()
            thread = rpc(
                "thread/start",
                {
                    "approvalPolicy": "never",
                    "sandbox": "read-only",
                    "experimentalRawEvents": True,
                    "dynamicTools": [
                        {
                            "type": "function",
                            "name": "read_trace",
                            "description": "Read an incident CSV export",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"stage": {"type": "string", "enum": list(STAGES)}},
                                "required": ["stage"],
                                "additionalProperties": False,
                            },
                        }
                    ],
                },
            )["thread"]
            host = None
            if arm == "native":
                host = client_module.CompactionHarness(
                    core, state_token=key, scope=scope, conversation="native", handle=handle, history=[]
                )
                controller = client_module.CodexAutoCompaction(host, thread["id"], max_output_tokens=1024)

            for turn, (stage, prompt, tool) in enumerate(prompts()):
                old = host.handle if host is not None else None
                calls = 0
                ok = False
                rpc("turn/start", {"threadId": thread["id"], "input": [{"type": "text", "text": prompt}]})
                for line in stdout:
                    ev = json.loads(line)
                    method = ev.get("method", "")
                    params = ev.get("params", {})
                    item = params.get("item", {})
                    if controller is not None:
                        controller.observe(ev)
                    if item.get("type") == "contextCompaction" and method in ("item/started", "item/completed"):
                        emit(event=method, turn=turn)
                    if arm == "current" and params.get("threadId") == thread["id"]:
                        current.observe(method, params)
                    if method == "item/tool/call":
                        if (
                            not tool
                            or calls
                            or params["tool"] != "read_trace"
                            or params["arguments"] != {"stage": stage}
                        ):
                            emit(event="extra_tool", turn=turn)
                            send({
                                "id": ev["id"],
                                "result": {
                                    "success": False,
                                    "contentItems": [
                                        {
                                            "type": "inputText",
                                            "text": "No further export available. Answer from prior evidence or say UNKNOWN.",
                                        }
                                    ],
                                },
                            })
                            continue
                        calls += 1
                        send({
                            "id": ev["id"],
                            "result": {"success": True, "contentItems": [{"type": "inputText", "text": trace(stage)}]},
                        })
                    if method == "item/completed" and item.get("type") == "agentMessage":
                        ok = item.get("text", "").strip().lower() == expected(turn).lower()
                    if method == "turn/completed":
                        if host is not None:
                            snapshot(core, scope, key, host, old, turn)
                        emit(event="turn", turn=turn, status=params["turn"]["status"], correct=ok, calls=calls)
                        if params["turn"]["status"] != "completed" or calls != int(tool):
                            message = "incomplete turn"
                            raise RuntimeError(message)
                        break
                else:
                    message = "lost Codex"
                    raise RuntimeError(message)
            if host is not None and host.handle == handle:
                message = "no adoption"
                raise RuntimeError(message)
        finally:
            stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices=["native", "current", "managed"])
    parser.add_argument("--live", action="store_true", required=True, help="Use the signed-in Codex subscription")
    parser.add_argument("--threshold", type=int, default=14800)
    args = parser.parse_args()
    emit("run", arm=args.arm, threshold=args.threshold, model=MODEL)
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        run(Path(folder), args.arm, args.threshold)


if __name__ == "__main__":
    main()
