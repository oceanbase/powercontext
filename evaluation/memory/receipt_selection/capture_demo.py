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

"""Capture sanitized two-window prepare receipts from a disposable local PowerContext Server.

Run from the repository root:

    uv run python evaluation/memory/receipt_selection/capture_demo.py \\
        --output-dir evaluation/memory/receipt_selection/fixtures

Starts a temporary SQLite-backed PowerContext Server on ``127.0.0.1`` with no external model
credentials, executes Window 1 and Window 2 ``POST /v1/context/prepare`` requests with
``include_receipt=true`` (covering a repeated question, a real 2,000-byte truncation, a
revision update, entries unique to each window, and valid empty selections), shuts down the
Server, and writes deterministically aliased JSONL fixtures.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import uvicorn

_REPO_ROOT = Path(__file__).resolve().parents[3]
if __package__ in {None, ""}:
    sys.path.insert(0, str(_REPO_ROOT))

from powercontext.builtin.persistence.sqlite import SQLiteConfig  # noqa: E402
from powercontext.client import PowerContextClient  # noqa: E402
from powercontext.http import (  # noqa: E402
    AtomicMemoryLifecycleRequest,
    CreateScopeRequest,
    RememberMemoryRequest,
    ReplaceArtifactRequest,
)
from powercontext.server.factory import create_server_app  # noqa: E402
from powercontext.server.settings import McpConfig, MetricsConfig, ServerSettings  # noqa: E402

_LONG_DEPLOY_TEXT = "Synthetic deploy checklist for migration lock verification and worker restart sequencing. " + (
    "Verify migration lock ownership and worker readiness before rolling restart. " * 30
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _project_and_sanitize(
    raw_rows: list[tuple[str, dict[str, Any]]],
    scope_map: dict[str, str],
    artifact_map: dict[str, str],
    receipt_counter_start: int,
) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for offset, (raw_scope_id, response_payload) in enumerate(raw_rows, start=receipt_counter_start):
        raw_receipt = response_payload.get("receipt")
        if raw_receipt is None:
            sanitized.append({"scope_id": scope_map[raw_scope_id], "receipt": None})
            continue
        selected_items: list[dict[str, Any]] = []
        for item in raw_receipt.get("selected", []):
            if item.get("kind") != "atomic-memory":
                continue
            addr = item["artifact_address"]
            art = addr["artifact"]
            selected_items.append({
                "kind": "atomic-memory",
                "artifact_address": {
                    "scope_id": scope_map[addr["scope_id"]],
                    "artifact": {
                        "family": "atomic-memory",
                        "artifact_id": artifact_map[art["artifact_id"]],
                        "revision": art["revision"],
                    },
                },
                "rendered_bytes": item["rendered_bytes"],
                "truncated": item["truncated"],
            })
        sanitized.append({
            "scope_id": scope_map[raw_scope_id],
            "receipt": {
                "receipt_id": f"R{offset}",
                "selected": selected_items,
            },
        })
    return sanitized


async def _prepare_raw(transport: httpx.AsyncClient, scope_id: str, query: str) -> dict[str, Any]:
    response = await transport.post(
        "/v1/context/prepare",
        json={
            "scope_id": scope_id,
            "query": query,
            "include_receipt": True,
        },
    )
    response.raise_for_status()
    return response.json()


async def _capture_sanitized_rows() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run a disposable local HTTP Server, capture two windows, stop it, and return sanitized rows."""
    with tempfile.TemporaryDirectory(prefix="powercontext-receipt-capture-") as tmp:
        db_path = Path(tmp) / "receipt_demo.db"
        app = create_server_app(
            settings=ServerSettings(
                database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
                mcp=McpConfig(enabled=False),
                metrics=MetricsConfig(enabled=False),
            )
        )
        port = _find_free_port()
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        server = uvicorn.Server(config)
        serve_task = asyncio.create_task(server.serve())
        base_url = f"http://127.0.0.1:{port}"

        try:
            async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as transport:
                for _ in range(100):
                    try:
                        health = await transport.get("/health/ready")
                        if health.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.05)

                client = PowerContextClient(base_url, http_client=transport, trust_transport_security=True)

                scope = await client.create_scope(
                    CreateScopeRequest(
                        title="Synthetic Receipt Window Scope",
                        summary="Disposable synthetic scope for offline receipt selection fixtures",
                        idempotency_key="receipt-selection-demo-scope",
                    )
                )
                scope_id = scope.scope_id

                m1 = (
                    (
                        await client.remember_memory(
                            RememberMemoryRequest(
                                scope_id=scope_id,
                                kind="fact",
                                text=(
                                    "Synthetic deploy checklist: check migration lock status, verify worker drains, "
                                    "and confirm schema revision before restarting workers."
                                ),
                            )
                        )
                    )
                    .records[0]
                    .artifact.artifact_id
                )
                m2 = (
                    (
                        await client.remember_memory(
                            RememberMemoryRequest(
                                scope_id=scope_id,
                                kind="fact",
                                text="Synthetic backup policy: retain seven daily snapshots in local storage.",
                            )
                        )
                    )
                    .records[0]
                    .artifact.artifact_id
                )
                m3 = (
                    (
                        await client.remember_memory(
                            RememberMemoryRequest(
                                scope_id=scope_id,
                                kind="fact",
                                text=_LONG_DEPLOY_TEXT,
                            )
                        )
                    )
                    .records[0]
                    .artifact.artifact_id
                )

                # Window 1: repeated question (two distinct receipt IDs), backup lookup, valid empty result.
                window_1_raw: list[tuple[str, dict[str, Any]]] = [
                    (scope_id, await _prepare_raw(transport, scope_id, "synthetic deploy checklist migration lock")),
                    (scope_id, await _prepare_raw(transport, scope_id, "synthetic deploy checklist migration lock")),
                    (scope_id, await _prepare_raw(transport, scope_id, "synthetic backup policy daily snapshots")),
                    (scope_id, await _prepare_raw(transport, scope_id, "unmatched synthetic quartz beacon")),
                ]

                # Between windows: revise M1 to revision 2, forget oversized M3, add M4 for Window 2 only.
                head = await transport.get(f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{m1}")
                head.raise_for_status()
                await client.replace_artifact(
                    scope_id,
                    "atomic-memory",
                    m1,
                    ReplaceArtifactRequest.model_validate({
                        "content": {
                            "kind": "fact",
                            "text": "Synthetic deploy checklist: check migration lock before restart.",
                        }
                    }),
                    expected_etag=head.headers["ETag"],
                )
                m3_state = await client.get_atomic_memory_state(scope_id, m3)
                await client.change_atomic_memory_lifecycle(
                    AtomicMemoryLifecycleRequest.model_validate({
                        "scope_id": scope_id,
                        "target": {
                            "artifact": m3_state.artifact.model_dump(mode="json"),
                            "state_version": m3_state.state_version,
                        },
                        "state": "forgotten",
                    })
                )
                m4 = (
                    (
                        await client.remember_memory(
                            RememberMemoryRequest(
                                scope_id=scope_id,
                                kind="fact",
                                text="Synthetic canary rollback rule: revert traffic if error budget spikes.",
                            )
                        )
                    )
                    .records[0]
                    .artifact.artifact_id
                )

                # Window 2: M1 revision 2, M2 revision 1, M4 revision 1 (window-2 only), valid empty result.
                window_2_raw: list[tuple[str, dict[str, Any]]] = [
                    (scope_id, await _prepare_raw(transport, scope_id, "synthetic deploy checklist migration lock")),
                    (scope_id, await _prepare_raw(transport, scope_id, "synthetic backup policy daily snapshots")),
                    (scope_id, await _prepare_raw(transport, scope_id, "synthetic canary rollback error budget")),
                    (scope_id, await _prepare_raw(transport, scope_id, "unmatched synthetic quartz beacon")),
                ]
        finally:
            server.should_exit = True
            await serve_task

    scope_map = {scope_id: "S1"}
    artifact_map = {m1: "M1", m2: "M2", m3: "M3", m4: "M4"}
    window_1_rows = _project_and_sanitize(window_1_raw, scope_map, artifact_map, receipt_counter_start=1)
    window_2_rows = _project_and_sanitize(window_2_raw, scope_map, artifact_map, receipt_counter_start=5)
    return window_1_rows, window_2_rows


def capture_fixtures(output_dir: Path) -> tuple[Path, Path]:
    """Capture sanitized two-window fixtures from a disposable local Server and write them to disk."""
    window_1_rows, window_2_rows = asyncio.run(_capture_sanitized_rows())
    output_dir.mkdir(parents=True, exist_ok=True)
    w1_path = output_dir / "window-1.jsonl"
    w2_path = output_dir / "window-2.jsonl"
    w1_path.write_text(
        "\n".join(json.dumps(row, separators=(",", ":")) for row in window_1_rows) + "\n",
        encoding="utf-8",
    )
    w2_path.write_text(
        "\n".join(json.dumps(row, separators=(",", ":")) for row in window_2_rows) + "\n",
        encoding="utf-8",
    )
    return w1_path, w2_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capture sanitized two-window prepare receipts from a local Server.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("evaluation/memory/receipt_selection/fixtures"),
        help="Directory to write sanitized window-1.jsonl and window-2.jsonl.",
    )
    args = parser.parse_args(argv)
    w1_path, w2_path = capture_fixtures(args.output_dir)
    print(f"captured window_1={w1_path} window_2={w2_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
