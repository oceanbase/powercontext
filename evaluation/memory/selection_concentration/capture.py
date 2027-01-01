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

"""Record two receipt windows from a disposable local Server seeded with synthetic memories.

    python3 evaluation/memory/selection_concentration/capture.py --url http://127.0.0.1:18748 --output DIR

Only point it at a throwaway Server: it creates two Scopes and writes synthetic Atomic Memories. Each window holds
a repeated question and a valid empty result; between the windows one memory gets a longer revision that recall
truncates, and one new memory is written. Each row is the projection documented for ``POST /v1/context/prepare``
with ``include_receipt=true``: the request Scope, the receipt ID, and the Atomic Memory selections. The files keep
raw IDs and are created readable by the current user only; run ``alias.py`` before sharing them.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

ATOMIC_MEMORY = "atomic-memory"
_REVISED = "Saffron orchard review moves to Friday. " + "Bring the pruning checklist and the ladder log. " * 50


class CaptureFailed(Exception):
    pass


class _Server:
    def __init__(self, base_url: str, token: str | None) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        # A loopback Server must not be reached through an inherited proxy.
        self.opener = build_opener(ProxyHandler({}))

    def call(self, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None) -> Any:
        request_headers = {"Accept": "application/json", **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        if self.token:
            request_headers["Authorization"] = f"Bearer {self.token}"
        request = Request(self.base_url + path, data=data, headers=request_headers, method=method)  # noqa: S310
        try:
            with self.opener.open(request, timeout=30) as response:
                return response.headers, json.load(response)
        except HTTPError as error:
            # Response bodies can repeat request content, so only the status is reported.
            raise CaptureFailed(f"{method} request failed with HTTP {error.code}") from None  # noqa: TRY003
        except (URLError, OSError, ValueError):
            raise CaptureFailed(f"{method} request did not return a JSON response") from None  # noqa: TRY003


def _project(scope_id: str, response: dict[str, Any]) -> dict[str, Any]:
    """The same fields as the documented jq filter."""
    receipt = response.get("receipt")
    if receipt is None:
        return {"scope_id": scope_id, "receipt": None}
    selected = [
        {key: item[key] for key in ("kind", "artifact_address", "rendered_bytes", "truncated")}
        for item in receipt["selected"]
        if item["kind"] == ATOMIC_MEMORY
    ]
    return {"scope_id": scope_id, "receipt": {"receipt_id": receipt["receipt_id"], "selected": selected}}


def capture(server: _Server, output: Path) -> None:
    run = uuid4().hex

    def scope(title: str, references: Sequence[str] = ()) -> str:
        body = {
            "title": title,
            "summary": "Synthetic notes for a selection concentration study",
            "idempotency_key": f"selection-concentration-{title}-{run}",
            "context_references": list(references),
        }
        return server.call("POST", "/v1/scopes", body)[1]["scope_id"]

    def remember(scope_id: str, text: str) -> str:
        body = {"scope_id": scope_id, "kind": "fact", "text": text}
        return server.call("POST", "/v1/memory/remember", body)[1]["records"][0]["artifact"]["artifact_id"]

    windows: list[list[str]] = [[], []]

    def prepare(window: int, scope_id: str, query: str) -> None:
        body = {"scope_id": scope_id, "query": query, "include_receipt": True}
        response = server.call("POST", "/v1/context/prepare", body)[1]
        row = _project(scope_id, response)
        windows[window - 1].append(json.dumps(row, separators=(",", ":")))
        receipt = row["receipt"]
        selected = [] if receipt is None else receipt["selected"]
        print(
            f"window {window} request {len(windows[window - 1])}: {response['status']}, "
            f"receipt {'missing' if receipt is None else 'present'}, {len(selected)} Atomic selections, "
            f"{sum(item['rendered_bytes'] for item in selected)} B, "
            f"{sum(item['truncated'] for item in selected)} truncated"
        )

    shared = scope("shared")
    request = scope("request", [shared])
    revised = remember(request, "Saffron orchard review is on Tuesday.")
    remember(request, "Orchard maps are printed on paper.")
    remember(request, "Cobalt labels use blue ink.")
    remember(shared, "Saffron orchard tools are kept in shed two.")

    for query in ("saffron orchard", "saffron orchard", "cobalt labels", "xylophonist"):
        prepare(1, request, query)

    path = f"/v1/scopes/{request}/artifacts/{ATOMIC_MEMORY}/{revised}"
    etag = server.call("GET", path)[0].get("ETag")
    if not etag:
        raise CaptureFailed("the Artifact read returned no ETag")  # noqa: TRY003
    server.call("PUT", path, {"content": {"kind": "fact", "text": _REVISED}}, {"If-Match": etag})
    remember(request, "Quince pruning starts in March.")

    for query in ("saffron orchard", "saffron orchard", "quince pruning", "xylophonist"):
        prepare(2, request, query)

    output.mkdir(parents=True, exist_ok=True)
    for number, lines in enumerate(windows, start=1):
        target = output / f"window-{number}.jsonl"
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.writelines(line + "\n" for line in lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record two receipt windows from a disposable local Server.")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="base URL of the disposable Server")
    parser.add_argument("--output", type=Path, required=True, help="directory for window-1.jsonl and window-2.jsonl")
    arguments = parser.parse_args(argv)
    try:
        capture(_Server(arguments.url, os.environ.get("POWERCONTEXT_TOKEN")), arguments.output)
    except (CaptureFailed, KeyError, IndexError, TypeError) as error:
        detail = str(error) if isinstance(error, CaptureFailed) else "unexpected response shape"
        print(f"error: capture failed: {detail}", file=sys.stderr)
        return 1
    except OSError:
        print("error: the windows cannot be written to the output directory", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
