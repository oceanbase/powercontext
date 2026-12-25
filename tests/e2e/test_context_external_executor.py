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

"""The reference adapter preserves scan modes at actual model I/O without permits."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from examples.context_protection.external_executor import ExecutionRefused, TrustedTarget, execute_checked_json
from powercontext.client import PowerContextClient
from powercontext.http import ModelJsonPayload
from tests.e2e.test_access_control_regressions import _scope, _server
from tests.e2e.test_context_check_authorization import _inference
from tests.e2e.test_rfc2086_transport_acceptance import RecordingHandler, upstream

_SECRET = "synthetic-forbidden-value"  # noqa: S105 - synthetic fixture


def _response(text: str) -> bytes:
    return (
        json.dumps(
            {
                "model": "test",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "stop",
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    ).encode()


def _payload(content: str) -> ModelJsonPayload:
    return ModelJsonPayload.model_validate({
        "schema": "powercontext.model-json-payload.v1",
        "headers": {"content-type": "application/json"},
        "body": json.dumps(
            {"model": "test", "max_tokens": 64, "messages": [{"role": "user", "content": content}]},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    })


@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory"])
def test_external_executor_non_enforcing_modes_deliver_without_output_scans(tmp_path, mode, monkeypatch):
    async def scenario(server):
        async with _server(tmp_path, inference=_inference(mode)) as (_, http, _):
            scope = await _scope(http)
            client = PowerContextClient("http://localhost", http_client=http)
            phases = []
            check = client.check_context

            async def record(request):
                phases.append(str(request.root.phase))
                return await check(request)

            monkeypatch.setattr(client, "check_context", record)
            payload = _payload(_SECRET)
            result = await execute_checked_json(
                powercontext=client,
                target=TrustedTarget(
                    protocol="openai-chat",
                    privacy_mode=mode,
                    endpoint=f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                ),
                scope_id=scope,
                payload=payload,
            )
            assert result == _response(_SECRET)
            assert server.received == [payload.body.encode()]
            assert phases == ([] if mode == "disabled" else ["before_send"])

    with upstream(_response(_SECRET)) as server:
        asyncio.run(scenario(server))


def test_external_executor_preserves_bytes_and_withholds_blocked_input_and_output(tmp_path):
    safe_output = _response("继续使用端口 8123。保留字面模板 {{PROJECT_abcdefgh}}。")

    async def scenario(server):
        async with _server(tmp_path, inference=_inference()) as (_, http, _):
            scope = await _scope(http)
            client = PowerContextClient("http://localhost", http_client=http)
            target = TrustedTarget(
                protocol="openai-chat",
                privacy_mode="enforcing",
                endpoint=f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
            )
            payload = _payload("当前任务: 保留端口 8123。")

            async def invoke(value):
                return await execute_checked_json(powercontext=client, target=target, scope_id=scope, payload=value)

            assert await invoke(payload) == safe_output
            assert server.received == [payload.body.encode()]
            with pytest.raises(ExecutionRefused, match="content_scan_refused") as blocked:
                await invoke(_payload(_SECRET))
            assert _SECRET not in str(blocked.value)
            assert server.received == [payload.body.encode()]
            server.body = _response(_SECRET)
            with pytest.raises(ExecutionRefused, match="content_scan_refused"):
                await invoke(payload)
            assert server.received == [payload.body.encode()] * 2
            server.status = 500
            server.body = json.dumps({"error": {"message": "private diagnostic"}}).encode()
            with pytest.raises(ExecutionRefused, match="upstream_http_error") as failed:
                await invoke(payload)
            assert "private diagnostic" not in str(failed.value)
            assert len(server.received) == 3

    with upstream(safe_output) as server:
        asyncio.run(scenario(server))


def test_external_executor_timeout_does_not_retry_model(tmp_path, monkeypatch):
    release = threading.Event()
    payload = _payload("safe")

    def hold_response(handler):
        # Record the handoff before withholding the response until the client times out.
        handler.server.received.append(handler.rfile.read(int(handler.headers["Content-Length"])))
        release.wait()

    monkeypatch.setattr(RecordingHandler, "do_POST", hold_response)

    async def scenario(server):
        async with _server(tmp_path, inference=_inference("disabled")) as (_, http, _):
            scope = await _scope(http)
            client = PowerContextClient("http://localhost", http_client=http)
            target = TrustedTarget(
                protocol="openai-chat",
                privacy_mode="disabled",
                endpoint=f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                # This budget includes transport setup, not just the response wait.
                timeout_seconds=5,
            )
            try:
                async with asyncio.timeout(15):
                    with pytest.raises(ExecutionRefused, match="execution_unavailable_or_uncertain"):
                        await execute_checked_json(powercontext=client, target=target, scope_id=scope, payload=payload)
            finally:
                release.set()
            assert server.received == [payload.body.encode()]

    with upstream(_response("safe")) as server:
        asyncio.run(scenario(server))
