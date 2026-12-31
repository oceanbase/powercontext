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

"""Recreate the synthetic fixture on a disposable loopback Server. The report does not import this helper."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from uuid import uuid4

import httpx


def capture(client: httpx.Client, output: Path) -> None:
    scope = (
        client
        .post(
            "/v1/scopes",
            json={"title": "Receipt study", "summary": "Synthetic field notes", "idempotency_key": uuid4().hex},
        )
        .raise_for_status()
        .json()["scope_id"]
    )
    artifacts: dict[str, str] = {}
    receipts: dict[str, str] = {}

    def remember(alias: str, text: str) -> str:
        saved = client.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text})
        artifact = saved.raise_for_status().json()["records"][0]["artifact"]["artifact_id"]
        artifacts[artifact] = alias
        return artifact

    def prepare(query: str, budget: int) -> str:
        response = (
            client
            .post(
                "/v1/context/prepare",
                json={"scope_id": scope, "query": query, "include_receipt": True, "max_bytes": budget},
            )
            .raise_for_status()
            .json()
        )
        receipt = response["receipt"]
        receipt_id = receipts.setdefault(receipt["receipt_id"], f"R{len(receipts) + 1}")
        selected = []
        for item in receipt["selected"]:
            if item["kind"] != "atomic-memory":
                continue
            address = item["artifact_address"]
            if address["scope_id"] != scope:
                raise ValueError
            ref = address["artifact"]
            selected.append({
                "kind": item["kind"],
                "artifact_address": {
                    "scope_id": "local",
                    "artifact": {
                        "family": ref["family"],
                        "artifact_id": artifacts[ref["artifact_id"]],
                        "revision": ref["revision"],
                    },
                },
                "rendered_bytes": item["rendered_bytes"],
                "truncated": item["truncated"],
            })
        print(
            f"{receipt_id} {response['status']} · context {response['content_bytes']} B · "
            f"selected {sum(i['rendered_bytes'] for i in selected)} B · truncated {sum(i['truncated'] for i in selected)}"
        )
        row = {"scope_id": "local", "receipt": {"receipt_id": receipt_id, "selected": selected}}
        return json.dumps(row, separators=(",", ":")) + "\n"

    first = remember("A", "Saffron orchard review is on Tuesday.")
    remember("B", "Orchard maps are printed on paper.")
    remember("C", "Cobalt labels use blue ink.")
    before = prepare("saffron", 8000) + prepare("saffron", 8000)
    path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{first}"
    etag = client.get(path).raise_for_status().headers["ETag"]
    revised = "Saffron orchard review moves to Friday. " + "Reserve one seat. " * 40
    client.put(path, headers={"If-Match": etag}, json={"content": {"kind": "fact", "text": revised}}).raise_for_status()
    before += prepare("orchard", 8000) + prepare("xylophonist", 8000)
    after = prepare("saffron", 700) + prepare("cobalt", 700) + prepare("xylophonist", 700)
    output.mkdir(parents=True, exist_ok=True)
    (output / "before.jsonl").write_text(before, encoding="utf-8")
    (output / "after.jsonl").write_text(after, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int, help="port of a disposable local Server")
    parser.add_argument("output", type=Path, help="directory for before.jsonl and after.jsonl")
    args = parser.parse_args()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False) as http:
            capture(http, args.output)
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, OSError):
        message = "Capture failed. Check the disposable local Server, receipts and output directory."
        raise SystemExit(message) from None
