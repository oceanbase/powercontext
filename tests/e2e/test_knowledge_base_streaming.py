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

"""Contract v3 through TCP, Server, plugin hosts and supervised Worker processes."""

import asyncio
import hashlib
import json
from contextlib import AsyncExitStack

import psutil

from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE, running_server, wait_for
from tests.e2e.test_knowledge_base import FIXTURE_EMBEDDING, P, stage_kb_plugin

MAXIMUM = 50_000_000
FIXTURE = (
    FIXTURE_EMBEDDING
    + """
import asyncio
import hashlib
import os
from dataclasses import replace
from pathlib import Path
from pc_knowledge_base.content import PARSERS
from pc_knowledge_base.parser_contract import PreflightCounts, ResourceLimits

_root = Path(os.environ["POWERCONTEXT_KB_DATA_DIR"])
_markdown = PARSERS[".md"]

def _record(name, value):
    with (_root / name).open("a") as file:
        file.write(str(value) + chr(10))

def _count(data, limits):
    return PreflightCounts(pages=1001 if data.startswith(b"oversize") else 1000)

def _parse(data, limits):
    _record("parsed", hashlib.sha256(data).hexdigest())
    return _markdown.parse(b"baseline search evidence" if len(data) == 50_000_000 else data, limits)

_adapter = replace(_markdown, count=_count, parse=_parse, capability=_markdown.capability.model_copy(
    update={"extensions": (".sample",), "limits": ResourceLimits(input_bytes=50_000_000, pages=1000)}
))

class _Instrumented(_FixtureEmbedding):
    async def embed(self, values, query=False):
        if not query:
            text = values[0]
            if "resumable" in text:
                if (_root / "batch").exists() and not (_root / "interrupted").exists():
                    (_root / "interrupted").touch()
                    os._exit(42)
                _record("batch", len(values))
            if "holdwindow" in text:
                (_root / "busy").touch()
                async with asyncio.timeout(30):
                    while not (_root / "release").exists():
                        await asyncio.sleep(0.05)
            if "poisonpill" in text:
                _record("poison", os.getpid())
                os._exit(43)
            if "healthy" in text:
                _record("healthy", len(values))
            if "editedneedle" in text:
                _record("edit", len(values))
        return await super().embed(values, query)

_service.Embedding = _Instrumented

async def _setup(ctx):
    kb = await setup(ctx)
    if ctx.scope_id is None:
        _record("hosts", os.getpid())
    return _service.KnowledgeBase(ctx, kb.store, kb.snapshots, kb.embedding, parsers={**PARSERS, ".sample":_adapter})

plugin = plugin.model_copy(update={"setup": _setup})
"""
)


def stage(root):
    plugin = stage_kb_plugin(root / "plugins" / "knowledge-base") / "plugin.py"
    plugin.write_text(plugin.read_text() + FIXTURE)
    return {"POWERCONTEXT_KB_DATA_DIR": str(root / "data")}


async def call(client, method, path, **kwargs):
    response = await client.request(method, path, **kwargs)
    assert response.is_success, response.text
    return response.json()


async def create(client):
    space = await call(client, "GET", P + "/me/default-space")
    kb = await call(
        client,
        "POST",
        P + "/knowledge-bases",
        json={
            "space_scope_id": space["space_scope_id"],
            "title": "Streaming",
            "idempotency_key": "kb",
        },
    )
    return P + "/scopes/" + kb["scope_id"]


async def upload(client, base, key, content, *, path="test.sample", expected=200, **kwargs):
    response = await client.post(
        base + "/uploads", params={"relative_path": path, "idempotency_key": key}, content=content, **kwargs
    )
    assert response.status_code == expected, response.text
    return response.json()


async def settled(client, base, receipt, root):
    return await wait_for(
        lambda: call(client, "GET", base + "/imports/" + receipt["request_id"]),
        lambda r: r["state"] in {"failed", "completed"},
        log=root / "server.log",
    )


async def stream(byte, size):
    chunk = byte * 65536
    for _ in range(size // len(chunk)):
        yield chunk
    if size % len(chunk):
        yield chunk[: size % len(chunk)]


async def check_backpressure(client, base, spool):
    async with AsyncExitStack() as stack:
        for _ in range(4):
            _, writer = await asyncio.open_connection("127.0.0.1", client.base_url.port)
            stack.push_async_callback(writer.wait_closed)
            stack.callback(writer.close)
            writer.write(
                (
                    f"POST {base}/uploads HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {ADMIN_AUTHORIZATION_VALUE}\r\n"
                    "Content-Length: 1000\r\n\r\npartial"
                ).encode()
            )
            await writer.drain()
        await wait_for(lambda: asyncio.sleep(0, len(list(spool.rglob("*.spool")))), lambda n: n == 4)
        error = await upload(client, base, "busy", b"test", expected=503)
        assert error["error"]["code"] == "server_overloaded"
    await wait_for(lambda: asyncio.sleep(0, list(spool.rglob("*.spool"))), lambda files: not files)


async def concurrent_uploads(client, base, root):
    server = json.loads((root / "server-port.json").read_text())["pid"]
    hosts = {int(pid) for pid in (root / "data/hosts").read_text().split()}
    processes = {pid: psutil.Process(pid) for pid in {server, *hosts}}
    baseline = {pid: p.memory_info().rss for pid, p in processes.items()}
    peak = baseline.copy()
    requests = asyncio.gather(
        upload(client, base, "first", stream(b"a", MAXIMUM), headers={"Content-Length": str(MAXIMUM)}),
        upload(client, base, "second", stream(b"b", MAXIMUM), path="second.sample"),
    )
    while not requests.done():
        for pid, process in processes.items():
            peak[pid] = max(peak[pid], process.memory_info().rss)
        await asyncio.sleep(0.01)
    receipts = await requests
    for pid, start in baseline.items():
        print("Server" if pid == server else "Host", "RSS peak", peak[pid], "growth", peak[pid] - start)
        assert peak[pid] - start < MAXIMUM
    for byte, receipt in zip((b"a", b"b"), receipts, strict=True):
        assert receipt["accepted"]
        checksum = hashlib.sha256()
        async for chunk in stream(byte, MAXIMUM):
            checksum.update(chunk)
        digest = checksum.hexdigest()
        path = root / "data/snapshots/sha256" / digest[:2] / digest
        with path.open("rb") as snapshot:
            assert hashlib.file_digest(snapshot, "sha256").hexdigest() == digest
    return receipts


def test_stream_limits_memory_and_restart(tmp_path):
    env = stage(tmp_path)
    spool = tmp_path / "home/plugin-upload-spool"
    data = tmp_path / "data"

    async def scenario():
        async with running_server(tmp_path, tmp_path / "plugins", extra_env=env) as client:
            base = await create(client)
            await check_backpressure(client, base, spool)
            first, second = await concurrent_uploads(client, base, tmp_path)
            assert not list(spool.rglob("*.spool"))
            for receipt in (first, second):
                report = await settled(client, base, receipt, tmp_path)
                assert report["published_revision"] == 1 and report["preflight"]["pages"] == 1000
            await upload(client, base, "over", stream(b"c", MAXIMUM + 1), expected=413)
            await upload(
                client,
                base,
                "declared",
                stream(b"d", MAXIMUM + 1),
                headers={"Content-Length": str(MAXIMUM + 1)},
                expected=413,
            )
            for name in ("limit.md", "limit.png"):
                await upload(client, base, name, stream(b"x", 16 * 1024 * 1024 + 1), path=name, expected=422)
            assert not list(spool.rglob("*.spool"))
            assert len(list((data / "snapshots/sha256").glob("*/*"))) == 2
            failed = await upload(client, base, "failed", b"oversize")
            report = await settled(client, base, failed, tmp_path)
            assert report["error_category"] == "preflight_limit_exceeded" and report["current_revision"] == 1
            document = base + "/documents/" + first["document_id"]
            history = await call(client, "GET", document + "/revisions/1/chunks")
            assert history["total"] == 1
            found = await call(client, "POST", base + "/retrieve", json={"query": "baseline", "mode": "fts"})
            assert first["document_id"] in {hit["document"]["artifact_id"] for hit in found["hits"]}
        orphan = spool / "999-aaaaaaaaaaaa"
        orphan.mkdir()
        orphan.with_suffix(".lock").touch()
        (orphan / "old.spool").touch()
        leftovers = [data / name / "temporary/orphan" for name in ("parse-cache", "snapshots")]
        for path in leftovers:
            path.touch()
        checkpoints = data / "processing-checkpoints"
        for key in (first["request_id"], "0" * 64):
            (checkpoints / key).mkdir(exist_ok=True)
            (checkpoints / key / "embeddings.json").touch()
        cache_files = set((data / "parse-cache/v1").glob("*/*.json.gz"))
        assert len(cache_files) == 2
        env["POWERCONTEXT_SERVER_PLUGIN_API_MAX_BODY_BYTES"] = "2000000"
        async with running_server(tmp_path, tmp_path / "plugins", extra_env=env) as client:
            # Server readiness can precede completion of the plugin host's setup.
            await call(client, "GET", base + "/settings")
            assert not orphan.exists() and not any(file.exists() for file in leftovers)
            assert not list(checkpoints.iterdir())
            await upload(client, base, "lower", stream(b"x", 2000001), expected=413)
            replay = await call(client, "POST", document + "/reprocess", json={"idempotency_key": "again"})
            assert (await settled(client, base, replay, tmp_path))["published_revision"] == 2
            assert set((data / "parse-cache/v1").glob("*/*.json.gz")) == cache_files
            assert len((data / "parsed").read_text().splitlines()) == 2

    asyncio.run(scenario())


def test_worker_crash_resume_edit_and_history(tmp_path):
    env = stage(tmp_path)
    data = tmp_path / "data"
    content = "\n\n".join(f"# Section {i}\n\nresumable entry {i}" for i in range(80)).encode()

    async def scenario():
        async with running_server(tmp_path, tmp_path / "plugins", extra_env=env) as client:
            base = await create(client)
            receipt = await upload(client, base, "long", content, path="long.sample")
            await wait_for(lambda: asyncio.sleep(0, (data / "interrupted").exists()), bool, log=tmp_path / "server.log")
            partial = await call(client, "GET", base + "/imports/" + receipt["request_id"])
            assert partial["embedded_chunks"] == 64 and partial["current_revision"] is None
            checkpoint = data / "processing-checkpoints" / receipt["request_id"]
            assert (checkpoint / "embeddings.json").is_file()
        async with running_server(tmp_path, tmp_path / "plugins", extra_env=env) as client:
            report = await settled(client, base, receipt, tmp_path)
            assert report["published_revision"] == 1 and report["attempt_count"] == 2
            assert report["preflight"] == partial["preflight"]
            assert (data / "batch").read_text().splitlines() == ["64", "16"]
            assert len((data / "parsed").read_text().splitlines()) == 1
            await wait_for(lambda: asyncio.sleep(0, checkpoint.exists()), lambda exists: not exists)
            document = receipt["document_id"]
            scope = base.split("/")[-1]
            revisions = base + f"/documents/{document}/revisions"
            listing = await call(client, "GET", revisions + "/1/chunks")
            chunk = listing["items"][10]["chunk_id"]
            old = await call(client, "GET", revisions + "/1/chunks/" + chunk)
            await call(
                client,
                "PUT",
                f"/v1/scopes/{scope}/artifacts/document/{document}",
                json={
                    "content": {
                        "operation": "edit_chunk",
                        "chunk_id": chunk,
                        "text": old["text"].replace("resumable", "editedneedle"),
                    }
                },
                headers={"If-Match": '"revision:1"'},
            )
            assert (data / "edit").read_text().splitlines() == ["1"]
            assert await call(client, "GET", revisions + "/1/chunks/" + chunk) == old
            hits = await call(client, "POST", base + "/retrieve", json={"query": "editedneedle", "mode": "fts"})
            assert hits["hits"][0]["document"]["revision"] == 2
            retry = await call(
                client, "POST", base + f"/documents/{document}/reprocess", json={"idempotency_key": "reject"}
            )
            rejected = await settled(client, base, retry, tmp_path)
            assert rejected["error_category"] == "conflict" and rejected["current_revision"] == 2

    asyncio.run(scenario())


def test_three_worker_crashes_release_same_window_and_advance_cursor(tmp_path):
    env = stage(tmp_path)
    data = tmp_path / "data"

    async def scenario():
        async with running_server(tmp_path, tmp_path / "plugins", extra_env=env) as client:
            base = await create(client)
            await upload(client, base, "gate", b"holdwindow", path="gate.md")
            await wait_for(lambda: asyncio.sleep(0, (data / "busy").exists()), bool, log=tmp_path / "server.log")
            try:
                bad = await upload(client, base, "poison", b"poisonpill " * 20, path="poison.md")
                good = await upload(client, base, "small", b"healthy", path="small.md")
            finally:
                (data / "release").touch()
            await wait_for(lambda: asyncio.sleep(0, (data / "poison").exists()), bool, log=tmp_path / "server.log")
            partial = await call(client, "GET", base + "/imports/" + good["request_id"])
            assert partial["stage"] == "prepared" and partial["current_revision"] is None
            # The default Supervisor retries after 30, 60 and 120 seconds, with up to 20% jitter.
            report = await wait_for(
                lambda: call(client, "GET", base + "/imports/" + bad["request_id"]),
                lambda r: r["state"] == "failed",
                seconds=300,
                log=tmp_path / "server.log",
            )
            assert report["error_category"] == "poison_pill_exhausted" and report["attempt_count"] == 3
            assert len(set((data / "poison").read_text().splitlines())) == 3
            assert (await settled(client, base, good, tmp_path))["published_revision"] == 1
            assert (data / "healthy").read_text().splitlines() == ["1"]
            found = await call(client, "POST", base + "/retrieve", json={"query": "healthy", "mode": "fts"})
            assert found["hits"][0]["document"]["artifact_id"] == good["document_id"]
            followup = await upload(client, base, "after", b"later", path="after.md")
            assert (await settled(client, base, followup, tmp_path))["published_revision"] == 1

    asyncio.run(scenario())
