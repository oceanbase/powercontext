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

"""Capture sanitized synthetic Atomic Memory prepare receipts from a disposable local Server."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _request_json(
    port: int,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], Any]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        req_headers = dict(headers or {})
        payload_bytes: bytes | None = None
        if body is not None:
            payload_bytes = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload_bytes, headers=req_headers)
        response = conn.getresponse()
        raw = response.read()
        resp_headers = {key.lower(): value for key, value in response.getheaders()}
        parsed = json.loads(raw.decode("utf-8")) if raw else None
        return response.status, resp_headers, parsed
    finally:
        conn.close()


def _wait_until_ready(port: int, proc: subprocess.Popen[str], timeout_seconds: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stderr = proc.stderr.read() if proc.stderr is not None else ""
            stdout = proc.stdout.read() if proc.stdout is not None else ""
            raise RuntimeError(f"local PowerContext Server exited early: {stderr or stdout}")  # noqa: TRY003
        try:
            status, _, _ = _request_json(port, "GET", "/health/ready")
        except OSError:
            time.sleep(0.2)
            continue
        if status == 200:
            return
        time.sleep(0.2)
    raise TimeoutError("timed out waiting for disposable local PowerContext Server")  # noqa: TRY003


def _project_and_alias(
    scope_id: str,
    receipt: dict[str, Any] | None,
    *,
    scope_aliases: dict[str, str],
    artifact_aliases: dict[tuple[str, str], str],
    receipt_aliases: dict[str, str],
) -> dict[str, Any]:
    req_alias = scope_aliases.setdefault(scope_id, f"S{len(scope_aliases) + 1}")
    if receipt is None:
        return {"scope_id": req_alias, "receipt": None}
    raw_receipt_id = str(receipt["receipt_id"])
    r_alias = receipt_aliases.setdefault(raw_receipt_id, f"R{len(receipt_aliases) + 1}")
    selected_out: list[dict[str, Any]] = []
    for item in receipt["selected"]:
        if item["kind"] != "atomic-memory":
            continue
        src_scope = str(item["artifact_address"]["scope_id"])
        raw_artifact_id = str(item["artifact_address"]["artifact"]["artifact_id"])
        revision = int(item["artifact_address"]["artifact"]["revision"])
        src_alias = scope_aliases.setdefault(src_scope, f"S{len(scope_aliases) + 1}")
        art_alias = artifact_aliases.setdefault((src_scope, raw_artifact_id), f"M{len(artifact_aliases) + 1}")
        selected_out.append({
            "kind": "atomic-memory",
            "artifact_address": {
                "scope_id": src_alias,
                "artifact": {
                    "family": "atomic-memory",
                    "artifact_id": art_alias,
                    "revision": revision,
                },
            },
            "rendered_bytes": int(item["rendered_bytes"]),
            "truncated": bool(item["truncated"]),
        })
    return {
        "scope_id": req_alias,
        "receipt": {
            "receipt_id": r_alias,
            "selected": selected_out,
        },
    }


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(json.dumps(row, sort_keys=True) for row in rows) + "\n"
    path.write_text(content, encoding="utf-8")


def _prepare(
    port: int,
    scope_id: str,
    query: str,
    *,
    sections: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    assembly_sections = sections if sections is not None else [{"family": "memory", "limit": 5}]
    status, _, payload = _request_json(
        port,
        "POST",
        "/v1/context/prepare",
        body={
            "scope_id": scope_id,
            "query": query,
            "assembly": {"sections": assembly_sections},
            "include_receipt": True,
        },
    )
    if status != 200:
        raise RuntimeError(f"prepare failed with HTTP {status}")  # noqa: TRY003
    return payload.get("receipt")


def _run_capture_sequence(port: int, output_dir: Path) -> None:
    status, _, scope = _request_json(
        port,
        "POST",
        "/v1/scopes",
        body={
            "title": "Synthetic Receipt Fixture",
            "summary": "Disposable local scope for offline receipt selection analysis.",
            "idempotency_key": "receipt-selection-demo-scope",
        },
    )
    if status not in {200, 201}:
        raise RuntimeError(f"create scope failed with HTTP {status}")  # noqa: TRY003
    scope_id = str(scope["scope_id"])

    status, _, mem_a = _request_json(
        port,
        "POST",
        "/v1/memory/remember",
        body={
            "scope_id": scope_id,
            "kind": "constraint",
            "text": "Deployment checklist requires running database backup verification before schema updates.",
        },
    )
    if status not in {200, 201}:
        raise RuntimeError(f"remember memory A failed with HTTP {status}")  # noqa: TRY003
    artifact_a = str(mem_a["records"][0]["artifact"]["artifact_id"])

    status, _, _mem_b = _request_json(
        port,
        "POST",
        "/v1/memory/remember",
        body={
            "scope_id": scope_id,
            "kind": "fact",
            "text": "Staging deployment checklist uses loopback database verification before smoke checks.",
        },
    )
    if status not in {200, 201}:
        raise RuntimeError(f"remember memory B failed with HTTP {status}")  # noqa: TRY003

    scope_aliases: dict[str, str] = {}
    artifact_aliases: dict[tuple[str, str], str] = {}
    receipt_aliases: dict[str, str] = {}

    # Window 1: repeated question (two distinct receipt IDs), plus a valid empty selection.
    w1_receipts = [
        _prepare(port, scope_id, "deployment checklist"),
        _prepare(port, scope_id, "deployment checklist"),
        _prepare(port, scope_id, "deployment checklist", sections=[]),
    ]
    window_1 = [
        _project_and_alias(
            scope_id,
            receipt,
            scope_aliases=scope_aliases,
            artifact_aliases=artifact_aliases,
            receipt_aliases=receipt_aliases,
        )
        for receipt in w1_receipts
    ]

    # Revise memory A so Window 2 observes a revision change (rev 1 -> rev 2).
    status, headers, _head = _request_json(
        port,
        "GET",
        f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_a}",
    )
    if status != 200 or "etag" not in headers:
        raise RuntimeError(f"get memory A head failed with HTTP {status}")  # noqa: TRY003
    status, _, _updated = _request_json(
        port,
        "PUT",
        f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_a}",
        headers={"If-Match": headers["etag"]},
        body={
            "content": {
                "kind": "constraint",
                "text": "Deployment checklist requires backup checksum verification.",
            }
        },
    )
    if status != 200:
        raise RuntimeError(f"replace memory A failed with HTTP {status}")  # noqa: TRY003

    w2_receipts = [
        _prepare(port, scope_id, "deployment checklist"),
        _prepare(port, scope_id, "backup checksum"),
    ]
    window_2 = [
        _project_and_alias(
            scope_id,
            receipt,
            scope_aliases=scope_aliases,
            artifact_aliases=artifact_aliases,
            receipt_aliases=receipt_aliases,
        )
        for receipt in w2_receipts
    ]

    _write_jsonl(output_dir / "window-1.jsonl", window_1)
    _write_jsonl(output_dir / "window-2.jsonl", window_2)


def capture_fixtures(output_dir: Path) -> None:
    """Start a disposable SQLite Server, capture synthetic receipts, sanitize them, and shut down."""
    port = _find_free_port()
    with tempfile.TemporaryDirectory(prefix="pc-receipt-demo-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        env = {str(key): str(value) for key, value in os.environ.items()}
        env["POWERCONTEXT_HOME"] = str(tmp_path)
        env["POWERCONTEXT_SERVER_HTTP_HOST"] = "127.0.0.1"
        env["POWERCONTEXT_SERVER_HTTP_PORT"] = str(port)
        env["POWERCONTEXT_SERVER_METRICS_ENABLED"] = "false"
        env["POWERCONTEXT_SERVER_DATABASE"] = json.dumps({
            "kind": "sqlite",
            "url": f"sqlite+aiosqlite:///{tmp_path / 'demo.db'}",
        })
        proc = subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-c",
                "from powercontext.cli.app import main; raise SystemExit(main())",
                "server",
                "run",
                "--no-env-file",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _wait_until_ready(port, proc)
            _run_capture_sequence(port, output_dir)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "fixtures",
        help="Directory to write sanitized window-1.jsonl and window-2.jsonl fixtures.",
    )
    args = parser.parse_args()
    capture_fixtures(args.output_dir)
    print(f"Captured sanitized fixtures into {args.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
