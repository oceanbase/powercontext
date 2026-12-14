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

"""A killed HTTP Server resumes from its last committed vector slice."""

import asyncio
import json
import multiprocessing
import signal
import socket
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from powercontext.builtin.inference.models import EmbeddingResult
from powercontext.server.factory import create_server_app
from tests.builtin.runtime.test_vector_backfill_pipeline import (
    pipeline_settings,
    read_progress,
    seed_pipeline_history,
    wait_for,
)
from tests.builtin.runtime.test_vector_online_backfill import PROFILE


def _record(path, identifiers):
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(identifiers) + "\n")


def _serve(config, port, recorded_calls, checkpoint_marker=None):
    import uvicorn

    from powercontext.builtin.runtime.vector_backfill import VectorBackfillManager

    original_publish = VectorBackfillManager._publish

    def observe_commit(self, state):
        original_publish(self, state)
        if checkpoint_marker and state.family == "atomic-memory" and state.progress.written == 5:
            # The manager publishes only after its vector/checkpoint transaction commits.
            # The parent observes this file without opening the embedded database.
            marker = Path(checkpoint_marker)
            pending = marker.with_suffix(".tmp")
            pending.write_text(json.dumps({"cursor": state.cursor}), encoding="utf-8")
            pending.replace(marker)

    if checkpoint_marker:
        VectorBackfillManager._publish = observe_commit

    class RecordingEmbedding:
        profile = PROFILE

        async def embed(self, texts, /):
            identifiers = [
                sha256(value.encode()).hexdigest()
                for value in texts
                if value.startswith("fact\nHistorical pipeline record ")
            ]
            if identifiers:
                await asyncio.to_thread(_record, recorded_calls, identifiers)
            return EmbeddingResult(vectors=tuple((1.0, 0.0, 0.0) for _ in texts))

    uvicorn.run(
        create_server_app(settings=config, embedding_model=RecordingEmbedding()),
        host="127.0.0.1",
        port=port,
        log_level="error",
        access_log=False,
    )


def _port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _wait_http(client, process, *, ready=False, timeout=45):
    def available():
        assert process.is_alive(), f"Server exited with status {process.exitcode}"
        try:
            response = client.get("/v1/capabilities")
        except httpx.TransportError:
            return None
        assert response.status_code == 200, response.text
        capabilities = response.json()
        if ready and capabilities["vector_backfill"]["atomic-memory"]["status"] != "ready":
            return None
        return capabilities

    return wait_for(available, timeout=timeout)


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="Requires an uncatchable process termination signal")
@pytest.mark.parametrize("concurrency", [1, 3])
def test_sigkill_between_write_slices_preserves_cursor_and_avoids_recomputing_committed_inputs(tmp_path, concurrency):
    path = tmp_path / "slice-recovery.db"
    records = seed_pipeline_history(path, 20)
    config = pipeline_settings(
        path,
        vector_backfill_request_max_items=20,
        vector_backfill_concurrency=concurrency,
        vector_backfill_write_pause_ms=10_000,
    )
    context = multiprocessing.get_context("spawn")
    port = _port()
    process = context.Process(target=_serve, args=(config, port, str(tmp_path / "before.jsonl")))
    process.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
            _wait_http(client, process)
            wait_for(
                lambda: (state := read_progress(path)) is not None and state["progress"]["written"] == 5,
                timeout=45,
            )
            response = client.post(
                "/v1/memory/search", json={"scope_id": "scope", "query": "Historical pipeline", "mode": "fts"}
            )
            assert response.status_code == 200 and response.json()["hits"], response.text
        process.kill()
        process.join(timeout=10)
        assert process.exitcode == -signal.SIGKILL
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=10)
        process.close()
    committed = read_progress(path)
    assert committed["cursor"] == ["scope", records[4][0]]
    assert committed["vectors"] == committed["progress"]["written"] == 5
    assert committed["progress"]["processed"] == 5

    resumed_calls = tmp_path / "after.jsonl"
    config = config.model_copy(
        update={"runtime": config.runtime.model_copy(update={"vector_backfill_write_pause_ms": 0})}
    )
    port = _port()
    process = context.Process(target=_serve, args=(config, port, str(resumed_calls)))
    process.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
            _wait_http(client, process, ready=True)
            assert read_progress(path)["status"] == "completed"
            found = client.post(
                "/v1/memory/search", json={"scope_id": "scope", "query": "Historical pipeline", "mode": "vector"}
            )
            assert found.status_code == 200 and found.json()["hits"], found.text
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=10)
        if process.is_alive():
            process.kill()
            process.join(timeout=10)
        process.close()
    actual = {item for line in resumed_calls.read_text().splitlines() for item in json.loads(line)}
    assert actual == {sha256(("fact\n" + text).encode()).hexdigest() for _, text in records[5:]}
    final = read_progress(path)
    assert final["vectors"] == final["progress"]["processed"] == final["progress"]["written"] == 20
