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

"""Exercise native host handoff request mapping and response envelopes."""

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from integration_guidance_handoff import HandoffFixture
from integration_guidance_native import NativeHandoffSession

from evaluation.integration_guidance.handoff import handoff_payload


@pytest.mark.parametrize("host", ["pi", "opencode"])
def test_native_adapter_handoff_uses_real_request_mapping_and_response_envelopes(host: str) -> None:
    root = Path(__file__).resolve().parents[1]
    if not shutil.which("node") or not (root / "integrations" / host / "plugins/powercontext/node_modules").is_dir():
        pytest.skip("Install the host package dependencies and Node 22.19+ for native adapter qualification")

    async def scenario() -> None:
        session, fixture = NativeHandoffSession(host), HandoffFixture()
        try:
            capture = await session.call(
                "pc_capture_source", {"source_id": "aurora", "content": "README complete"}, fixture
            )
            source = capture["data"]["source"]
            draft = await session.call(
                "pc_handoff_prepare",
                {
                    "objective": "Document Aurora",
                    "evidence": [{"kind": "source", "source_ref": source}],
                    "boundary_source": json.dumps(source),
                    "scope_id": "foreign-scope",
                },
                fixture,
            )
            request = session.requests[-1]["payload"]
            assert request["scope_id"] == "fixture-scope"
            assert "boundary_source" not in request
            prepared = await session.call("pc_handoff_finalize", {"draft": draft["data"]}, fixture)
            assert fixture.carrier_returned(json.dumps(prepared["data"]))
            assert prepared["data"]["schema"] == "powercontext.prepared-handoff.v1"
        finally:
            await session.close()

    asyncio.run(scenario())


def test_dsh_controlled_native_handoff_uses_only_mcp_tools_and_preserves_complete_carriers() -> None:
    if not shutil.which("node"):
        pytest.skip("Native guidance evaluation requires Node 22.19+")

    async def scenario() -> None:
        session, fixture = NativeHandoffSession("dsh"), HandoffFixture()
        try:
            reply = await session.call("mcp__powercontext__handoff_current_work", handoff_payload(), fixture)
            assert len(session.requests) == 1  # The high-level operation captures its own boundary.
            assert set(reply["data"]) == {"boundary", "handoff"}
            assert fixture.carrier_returned(json.dumps(reply["data"]["handoff"]))
            assert not fixture.carrier_returned(json.dumps(reply["data"]))

            fixture = HandoffFixture()
            capture = await session.call(
                "mcp__powercontext__capture_content_source",
                {"scope_id": "fixture-scope", "source_id": "aurora", "content": "README complete"},
                fixture,
            )
            source = capture["data"]["source"]
            activated = await session.call(
                "mcp__powercontext__activate_handoff",
                {"scope_id": "fixture-scope", "objective": "Document Aurora", "boundary_source": source},
                fixture,
            )
            finalized = await session.call(
                "mcp__powercontext__finalize_handoff",
                {"scope_id": "fixture-scope", "draft": activated["data"]["draft"]},
                fixture,
            )
            assert fixture.carrier_returned(json.dumps(finalized["data"]))
            with pytest.raises(RuntimeError, match="no MCP tool"):
                await session.call("mcp__powercontext__prepare_handoff", {}, fixture)
        finally:
            await session.close()

    asyncio.run(scenario())


def test_openclaw_handoff_adapter_preserves_generated_source_identity() -> None:
    root = Path(__file__).resolve().parents[1]
    if not (root / "integrations/openclaw/plugins/memory-powercontext/dist/index.js").is_file():
        pytest.skip("Build the OpenClaw package and use Node 24.15+ for native adapter qualification")
    node = os.environ.get("POWERCONTEXT_GUIDANCE_NODE") or shutil.which("node")
    if not node:
        pytest.skip("Node is not installed")
    version = subprocess.run([node, "--version"], capture_output=True, text=True, check=True, timeout=10).stdout
    if tuple(int(part) for part in version.strip().lstrip("v").split(".")[:2]) < (24, 15):
        pytest.skip("The pinned OpenClaw SDK requires Node 24.15+")

    async def scenario() -> None:
        session, fixture = NativeHandoffSession("openclaw"), HandoffFixture()
        try:
            reply = await session.call(
                "powercontext_handoff_current_work",
                {
                    "handoff": handoff_payload()["handoff"],
                    "scope_id": "foreign-scope",
                },
                fixture,
            )
            request = session.requests[-1]["payload"]
            assert request["scope_id"] == "fixture-scope"
            assert request["source_id"].startswith("openclaw-handoff-boundary-")
            assert fixture.carrier_returned(json.dumps(reply["handoff"]))
        finally:
            await session.close()

    asyncio.run(scenario())
