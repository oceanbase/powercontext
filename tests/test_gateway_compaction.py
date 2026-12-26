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

import httpx
import pytest

from powercontext.client.gateway_compaction import CompactionHarness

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
