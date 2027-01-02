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

"""Create two public projections using an isolated local Server and synthetic data."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.client import PowerContextClient
from powercontext.http import CreateScopeRequest, RememberMemoryRequest, ReplaceArtifactRequest
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, MetricsConfig, ServerSettings


async def collect(directory: Path, database: Path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
            mcp=McpConfig(enabled=False),
            metrics=MetricsConfig(enabled=False),
        )
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as transport,
    ):
        client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
        scope = await client.create_scope(
            CreateScopeRequest(title="Synthetic", summary="Receipt example", idempotency_key="example")
        )
        remembered = await client.remember_memory(
            RememberMemoryRequest(scope_id=scope.scope_id, kind="fact", text="The budget review is on Thursday.")
        )
        artifact = remembered.records[0].artifact
        ids: dict[str, str] = {}

        async def save(window: int) -> None:
            with (directory / f"window-{window}.jsonl").open("x", encoding="utf-8") as output:
                for query in ("budget review", "budget review", "xylophone"):
                    response = await transport.post(
                        "/v1/context/prepare",
                        json={"scope_id": scope.scope_id, "query": query, "include_receipt": True},
                    )
                    response.raise_for_status()
                    receipt = response.json()["receipt"]
                    alias = ids.setdefault(receipt["receipt_id"], f"R{len(ids) + 1}")
                    selected = []
                    for item in receipt["selected"]:
                        if item["kind"] != "atomic-memory":
                            continue
                        address = item["artifact_address"]
                        if (
                            address["scope_id"] != scope.scope_id
                            or address["artifact"]["artifact_id"] != artifact.artifact_id
                        ):
                            msg = "Unexpected selection outside the isolated example."
                            raise ValueError(msg)
                        selected.append({
                            "kind": item["kind"],
                            "artifact_address": {
                                "scope_id": "S1",
                                "artifact": {
                                    "artifact_id": "A",
                                    "family": item["kind"],
                                    "revision": address["artifact"]["revision"],
                                },
                            },
                            "rendered_bytes": item["rendered_bytes"],
                            "truncated": item["truncated"],
                        })
                    row = {"scope_id": "S1", "receipt": {"receipt_id": alias, "selected": selected}}
                    print(json.dumps(row, separators=(",", ":")), file=output)

        await save(1)
        head = await transport.get(f"/v1/scopes/{scope.scope_id}/artifacts/atomic-memory/{artifact.artifact_id}")
        head.raise_for_status()
        await client.replace_artifact(
            scope.scope_id,
            "atomic-memory",
            artifact.artifact_id,
            ReplaceArtifactRequest.model_validate({
                "content": {"kind": "fact", "text": "The budget review moved to Friday."}
            }),
            expected_etag=head.headers["ETag"],
        )
        await save(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as tmp:
        asyncio.run(collect(args.directory, Path(tmp) / "example.db"))
