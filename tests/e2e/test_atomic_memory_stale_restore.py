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

"""Two clients review and restore the same Atomic Memory through the public HTTP API."""

from __future__ import annotations

import asyncio
import secrets
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import RuntimeConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings


@pytest.mark.parametrize("change", ["edit", "forget"])
def test_stale_preview_cannot_restore_over_another_clients_change(tmp_path: Path, change: str) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'restore.db'}"),
            runtime=RuntimeConfig(atomic_memory_preview_signing_secret=SecretStr(secrets.token_hex(32))),
            mcp=McpConfig(enabled=False),
        )
    )

    def client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")

    async def scenario() -> None:
        async with app.router.lifespan_context(app), client() as desktop, client() as phone:
            scope = (await desktop.get("/v1/scopes/default")).raise_for_status().json()["scope_id"]
            collection = f"/v1/scopes/{scope}/artifacts"
            created = await desktop.post(
                collection, json={"family": "atomic-memory", "content": {"kind": "decision", "text": "Test locally."}}
            )
            original = created.raise_for_status().json()
            identity = original["artifact_id"]
            path = f"{collection}/atomic-memory/{identity}"
            first = (await phone.get(path)).raise_for_status()
            edited = await phone.put(
                path,
                headers={"If-Match": first.headers["ETag"]},
                json={"content": {"kind": "decision", "text": "Test on a device."}},
            )
            assert edited.raise_for_status().json()["revision"] == 2

            request = {"scope_id": scope, "target": {"artifact_id": identity, "revision": original["revision"]}}
            previews = "/v1/atomic-memory/restoration-previews"
            restores = "/v1/atomic-memory/restorations"
            reviewed = (await phone.post(previews, json=request)).raise_for_status().json()
            assert reviewed["endpoint"]["revision"] == 2

            head = (await desktop.get(path)).raise_for_status()
            if change == "edit":
                response = await desktop.put(
                    path,
                    headers={"If-Match": head.headers["ETag"]},
                    json={"content": {"kind": "decision", "text": "Test both targets."}},
                )
                assert response.raise_for_status().json()["revision"] == 3
            else:
                state = (await desktop.get(f"{path}/state")).raise_for_status().json()
                target = {"artifact": state["artifact"], "state_version": state["state_version"]}
                response = await desktop.post(
                    "/v1/atomic-memory/lifecycle", json={"scope_id": scope, "target": target, "state": "forgotten"}
                )
                assert response.raise_for_status().json()["changed"]
                # A content ETag alone cannot detect that a restore would now reactivate the memory.
                assert (await desktop.get(path)).headers["ETag"] == head.headers["ETag"]

            before = (await desktop.get(f"{path}/state")).raise_for_status().json()
            if change == "forget":
                assert before["state"] == "forgotten"
                assert before["state_version"] > reviewed["endpoint"]["state_version"]
            content = (await desktop.get(path)).raise_for_status().json()["content"]
            stale = await phone.post(restores, json={**request, "preview_token": reviewed["preview_token"]})
            assert stale.status_code == 409, stale.text
            assert stale.json()["error"]["code"] == "preview_stale"
            assert (await phone.get(f"{path}/state")).raise_for_status().json() == before
            assert (await phone.get(path)).raise_for_status().json()["content"] == content

            # Review the changed endpoint before approving the same historical content again.
            fresh = (await phone.post(previews, json=request)).raise_for_status().json()
            current = before["artifact"]["revision"]
            assert fresh["endpoint"] == {
                "artifact_id": identity,
                "revision": current,
                "state_version": before["state_version"],
            }
            assert fresh["restore"] == [{"artifact_id": identity, "source_revision": 1, "creates_revision": True}]
            result = await phone.post(restores, json={**request, "preview_token": fresh["preview_token"]})
            restored = result.raise_for_status().json()
            assert restored["changed"]
            assert restored["restored"] == [{**before["artifact"], "revision": current + 1}]
            after = (await desktop.get(f"{path}/state")).raise_for_status().json()
            assert after["state"] == "active"
            assert after["artifact"] == restored["restored"][0]
            assert (await desktop.get(path)).raise_for_status().json()["content"] == first.json()["content"]
            historical = (await desktop.get(f"{path}/revisions/2")).raise_for_status().json()
            assert historical["content"] == head.json()["content"]

    asyncio.run(scenario())
