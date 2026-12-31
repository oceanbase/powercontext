# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


"""通过隔离的本地测试服务生成两份已脱敏的回执样本。"""

import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.e2e.plugin_server import running_server

QUESTION = "How do we release this project?"
STEPS = "Project release steps: build the release artifact and publish a signed tag."
ROLLBACK = "Project release rollback: restore the previous release and verify monitoring."


async def capture(directory: Path):
    async with running_server(directory) as client:
        created = await client.post(
            "/v1/scopes",
            json={"title": "Release", "summary": "Project release procedure", "idempotency_key": "release"},
        )
        scope = created.raise_for_status().json()["scope_id"]
        artifacts = {}
        for alias, text in [("A", STEPS), ("B", ROLLBACK)]:
            response = await client.post(
                "/v1/memory/remember",
                json={"scope_id": scope, "kind": "constraint", "text": text},
            )
            artifacts[response.raise_for_status().json()["records"][0]["artifact"]["artifact_id"]] = alias
        receipts = {}

        async def prepare(query=QUESTION, budget=4096):
            response = await client.post(
                "/v1/context/prepare",
                json={
                    "scope_id": scope,
                    "query": query,
                    "include_receipt": True,
                    "max_bytes": budget,
                    "assembly": {"sections": [{"family": "memory", "limit": 2}]},
                },
            )
            receipt = response.raise_for_status().json()["receipt"]
            selected = []
            for item in receipt["selected"]:
                address = item["artifact_address"]
                artifact = address["artifact"]
                if address["scope_id"] != scope or item["kind"] != "atomic-memory":
                    raise ValueError
                selected.append({
                    "kind": "atomic-memory",
                    "artifact_address": {
                        "scope_id": "S",
                        "artifact": {
                            "family": "atomic-memory",
                            "artifact_id": artifacts[artifact["artifact_id"]],
                            "revision": artifact["revision"],
                        },
                    },
                    "rendered_bytes": item["rendered_bytes"],
                    "truncated": item["truncated"],
                })
            alias = receipts.setdefault(receipt["receipt_id"], f"R{len(receipts) + 1}")
            return {"scope_id": "S", "receipt": {"receipt_id": alias, "selected": selected}}

        before = [await prepare(), await prepare()]
        first = next(key for key, name in artifacts.items() if name == "A")
        path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{first}"
        current = (await client.get(path)).raise_for_status()
        changed = await client.put(
            path,
            headers={"If-Match": current.headers["etag"]},
            json={
                "content": {
                    "kind": "constraint",
                    "text": STEPS
                    + " Run integration tests before publishing. "
                    + "Review the signed release notes. " * 12,
                }
            },
        )
        changed.raise_for_status()
        before.append(await prepare())
        after = [await prepare(budget=900), await prepare(query="unrelatedzzzz")]
        return before, after


def main():
    parser = argparse.ArgumentParser(
        description="Capture two redacted synthetic windows from an isolated local Server."
    )
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        windows = asyncio.run(capture(Path(directory)))
    args.output.mkdir(parents=True, exist_ok=True)
    for name, window in zip(("before", "after"), windows, strict=True):
        with (args.output / f"{name}.jsonl").open("x", encoding="utf-8") as stream:
            for row in window:
                print(json.dumps(row, separators=(",", ":")), file=stream)


if __name__ == "__main__":
    main()
