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

"""A merge records the Sources that its caller names as additional evidence."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings


def _fact(name: str) -> dict[str, str]:
    return {"kind": "fact", "text": f"The {name} fact."}


def _lesson(name: str) -> dict[str, str]:
    return {"situation": name, "action": f"Check {name}.", "outcome": "It worked.", "lesson": f"Always check {name}."}


@pytest.mark.parametrize(
    ("family", "content", "dedicated"),
    (("atomic-memory", _fact, True), ("atomic-memory", _fact, False), ("experience", _lesson, False)),
    ids=("atomic-memory route", "generic route, atomic-memory", "generic route, experience"),
)
def test_merge_records_the_source_references_of_the_request(tmp_path: Path, family, content, dedicated: bool) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'merge.db'}"), mcp=McpConfig(enabled=False)
        )
    )

    async def scenario() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            scope_id = (await client.get("/v1/scopes/default")).json()["scope_id"]
            artifacts = f"/v1/scopes/{scope_id}/artifacts"
            captured = await client.post(
                "/v1/sources/content",
                json={"scope_id": scope_id, "source_id": "note", "content": "Why both facts agree.\nChecked twice."},
            )
            assert captured.status_code == 202, captured.text
            inputs = []
            for name in ("first", "second"):
                created = await client.post(artifacts, json={"family": family, "content": content(name)})
                assert created.status_code == 201, created.text
                state = await client.get(f"{artifacts}/{family}/{created.json()['artifact_id']}/governance")
                inputs.append((state.json()["artifact"], state.json()["state_version"]))
            source = {"source_id": "note", "locator": {"kind": "line_range", "start_line": 1, "end_line": 1}}
            if dedicated:
                path = "/v1/atomic-memory/merges"
                body = {
                    "scope_id": scope_id,
                    "inputs": [{"artifact": ref, "state_version": version} for ref, version in inputs],
                }
            else:
                path = f"{artifacts}/{family}/merges"
                body = {
                    "inputs": [
                        {"artifact_id": ref["artifact_id"], "revision": ref["revision"], "state_version": version}
                        for ref, version in inputs
                    ]
                }
            merged = await client.post(
                path, json={**body, "content": content("combined"), "source_refs": [{"name": "content", **source}]}
            )
            assert merged.status_code == 200, merged.text
            known = {ref["artifact_id"] for ref, _ in inputs}
            (result,) = {item["artifact"]["artifact_id"] for item in merged.json()["records"]} - known
            stored = await client.get(f"{artifacts}/{family}/{result}")
            assert stored.status_code == 200, stored.text
            assert {"source_type": "content", **source} in stored.json()["sources"]

    asyncio.run(scenario())
