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

"""Bounded immutable input and replay of pinned processing requests."""

import asyncio
import gzip
import hashlib
import json
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec, mock_open

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.content import (
    EXTENSIONS,
    PARSERS,
    SNAPSHOT_IO_CHUNK_BYTES,
    ContentError,
    Snapshots,
    temporary_file,
)
from pc_knowledge_base.parser_contract import ParseWarning, PreflightCounts
from pc_knowledge_base.service import KnowledgeBase
from pc_knowledge_base.store import Store

from powercontext.builtin.plugins.storage import SQLitePluginStorage
from powercontext.plugins import ApiError

pytest.importorskip("opendal")


def test_local_and_uploaded_snapshot_limits(tmp_path):
    assert EXTENSIONS == set(PARSERS) == {".md", ".markdown", ".html", ".htm", ".png", ".jpeg", ".jpg", ".webp"}
    assert {p.capability.limits.input_bytes for p in PARSERS.values()} == {16 * 1024 * 1024}
    snapshots = Snapshots(tmp_path / "snapshots", [tmp_path])
    file = tmp_path / "local.md"
    body = b"content" * 20000
    file.write_bytes(body)
    key, digest, size, head = snapshots.save_file(file, max_bytes=len(body))
    assert digest == hashlib.sha256(body).hexdigest() and head == body[:64]
    assert size == snapshots.size(key, digest) == len(body)
    assert snapshots.local_to_snapshot(str(tmp_path), file.name)[:4] == (key, digest, size, head)
    with pytest.raises(ContentError, match="exceeds"):
        snapshots.local_to_snapshot(str(tmp_path), file.name, max_bytes=len(body) - 1)
    with pytest.raises(ContentError, match="exceeds"):
        snapshots.save_file(file, max_bytes=1)
    with pytest.raises(ContentError, match="reference"):
        snapshots.size("temporary/test", digest)
    temporary = snapshots.root / "temporary"
    assert not list(temporary.iterdir())
    (temporary / "orphan").touch()
    with temporary_file(temporary, ".part") as active:
        active.touch()
        snapshots.cleanup_orphan_temporaries()
        assert active.exists()
    assert not list(temporary.iterdir())
    assert snapshots.read(key, digest) == body


@pytest.mark.parametrize("size", [0, 11, 12, 2 * SNAPSHOT_IO_CHUNK_BYTES])
def test_invalid_image_signature_stops_at_first_complete_header(tmp_path, size):
    snapshots = Snapshots(tmp_path / "snapshots", [])
    source = create_autospec(Path, instance=True)
    source.open = mock_open(read_data=b"x" * size)
    with pytest.raises(ContentError, match="Invalid image signature"):
        snapshots.save_file(source, source_format="webp")
    if size >= 12:
        source.open.return_value.read.assert_called_once_with(SNAPSHOT_IO_CHUNK_BYTES)
    assert not list((snapshots.root / "temporary").iterdir())
    assert not list((snapshots.root / "sha256").glob("*/*"))


class Writer:
    def __init__(self):
        self.history = {}
        self.sources = self
        self.caller = SimpleNamespace(principal_id="contributor")
        self.pending = []

    def reads(self, scope):
        return self

    async def require(self, *args, **kwargs):
        pass

    async def submit(self, scope, kind, evidence):
        ref = {"source_type": kind, "source_id": evidence.key}
        if kind == "knowledge-base-process":
            self.pending.append(SimpleNamespace(projection=evidence.model_dump(), ref=ref))
        return SimpleNamespace(model_dump=lambda **kwargs: ref)

    async def get(self, document, *, revision=None):
        revisions = self.history.get(document, {})
        return revisions.get(revision or len(revisions))

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def put(self, document, *, content, expected_revision, **kwargs):
        revisions = self.history.setdefault(document, {})
        assert len(revisions) == expected_revision
        revisions[expected_revision + 1] = SimpleNamespace(
            content=content, ref=SimpleNamespace(revision=expected_revision + 1), lifecycle_state="active"
        )


class Embedding:
    profile = "test-model"
    dimension = 2

    async def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]


@asynccontextmanager
async def library(tmp_path, writer, embedding=None, **kwargs):
    storage = SQLitePluginStorage(tmp_path / "plugin.db")
    embedding = embedding or Embedding()
    try:
        store = Store(storage, 2)
        await store.initialize()
        await store.add_resource(
            "s",
            "scope",
            "settings",
            {"chunking": {"max_chars": 360, "overlap": 0}, "embedding_profile": embedding.profile},
        )
        yield KnowledgeBase(writer, store, Snapshots(tmp_path / "snapshots", [tmp_path]), embedding, **kwargs)
    finally:
        await storage.aclose()


async def upload(kb, key, data, name="file.md"):
    return await kb.upload(
        SimpleNamespace(
            scope_id="s", query={"idempotency_key": [key], "relative_path": [name]}, body=data, body_file=None
        )
    )


def test_acceptance_never_counts_or_parses(tmp_path):
    def unexpected(*args):
        pytest.fail("acceptance ran the parser")

    adapter = replace(PARSERS[".md"], count=unexpected, parse=unexpected)

    async def scenario():
        writer = Writer()
        async with library(tmp_path, writer, parsers={**PARSERS, ".md": adapter}) as kb:
            file = tmp_path / "local.md"
            file.write_bytes(b"\xff")
            result = await kb.imports(
                SimpleNamespace(
                    scope_id="s", body=SimpleNamespace(root=str(tmp_path), paths=[file.name], idempotency_key="local")
                )
            )
            assert result["items"][0]["accepted"]
            assert (await upload(kb, "upload", b"\xff"))["accepted"]
            for name in ("a.png", "b.jpg", "c.webp"):
                with pytest.raises(ApiError, match="signature"):
                    await upload(kb, name, b"invalid", name)
            assert len(writer.pending) == 2
            assert len(list((kb.snapshots.root / "sha256").glob("*/*"))) == 1

    asyncio.run(scenario())


async def process(kb, writer):
    await kb.generate(SimpleNamespace(scope_id="s", sources=writer.pending), writer)
    writer.pending.clear()


def test_cache_reused_across_restart_and_rechunk_and_repairs_corruption(tmp_path):
    original = PARSERS[".md"]
    parses = []

    def parse(data, limits):
        parses.append(data)
        return original.parse(data, limits)

    async def scenario():
        writer = Writer()
        data = b"Read the checklist. " * 50
        adapter = replace(original, parse=parse)
        async with library(tmp_path, writer, parsers={".md": adapter}) as kb:
            receipt = await upload(kb, "one", data)
            await process(kb, writer)
            document = receipt["document_id"]
            first = (await writer.get(document)).content

        async with library(tmp_path, writer, parsers={".md": adapter}) as kb:

            async def again(key):
                await kb.accept("s", key, data, "file.md", first["collection_id"], "browser_upload", force=True)
                await process(kb, writer)

            await again("two")
            from pc_knowledge_base.models import Chunking

            await kb.settings_update(
                SimpleNamespace(scope_id="s", body=SimpleNamespace(version=1, chunking=Chunking(max_chars=180)))
            )
            await again("three")
            assert (await writer.get(document)).content["chunk_count"] > first["chunk_count"]
            assert len(parses) == 1
            (cache,) = (tmp_path / "parse-cache/v1").glob("*/*.json.gz")
            for i, damage in enumerate(("truncate", "checksum", "identity"), 2):
                envelope = json.loads(gzip.decompress(cache.read_bytes()))
                if damage == "truncate":
                    cache.write_bytes(cache.read_bytes()[:15])
                else:
                    if damage == "checksum":
                        envelope["document"]["blocks"][0]["text"] = "wrong"
                    else:
                        envelope["result_id"] = "0" * 64
                    cache.write_bytes(gzip.compress(json.dumps(envelope).encode()))
                await again(damage)
                assert len(parses) == i
                await again(damage + "-repaired")
                assert len(parses) == i
            profile = original.profile().model_copy(update={"version": "revised"})
            kb.parsers = {".md": replace(adapter, profile=lambda: profile)}
            await again("new-parser")
            assert len(parses) == 5
            assert (await writer.get(document)).content["parsed_result_id"] != first["parsed_result_id"]

    asyncio.run(scenario())


def test_same_parse_across_equal_dimension_embedding_profiles(tmp_path):
    class OtherModel(Embedding):
        profile = "other-model"

        async def embed(self, texts):
            return [[0.0, 1.0] for _ in texts]

    def unexpected_parse(*args):
        pytest.fail("an embedding change invalidated the parser cache")

    async def scenario():
        writer = Writer()
        data = b"Same source and parser"
        async with library(tmp_path, writer) as kb:
            receipt = await upload(kb, "first", data)
            await process(kb, writer)
            document = receipt["document_id"]
            first = (await writer.get(document)).content
            assert not await kb.store.cached_chunk_artifacts(
                "s", document, first["result_id"], embedding_profile=OtherModel.profile
            )
            key, result = receipt["request_id"], first["result_id"]
            vectors = await kb.store.cached_vectors("s", document, result, embedding_profile=Embedding.profile)
            head = kb.checkpoints.save(key, Embedding.profile, result, vectors, None)
            assert kb.checkpoints.load(key, Embedding.profile, result, Embedding.dimension) == (vectors, head)
            assert kb.checkpoints.load(key, OtherModel.profile, result, OtherModel.dimension) == ({}, None)

        # A separately configured library can share the parse cache without switching a live model.
        other = Writer()
        parsers = {".md": replace(PARSERS[".md"], parse=unexpected_parse)}
        async with library(tmp_path / "other", other, OtherModel(), parse_cache=kb.parse_cache, parsers=parsers) as kb2:
            await upload(kb2, "second", data)
            await process(kb2, other)
            second = (await other.get(document)).content
            assert second["parsed_result_id"] == first["parsed_result_id"]
            assert second["result_id"] != first["result_id"]
            vectors = await kb2.store.cached_vectors(
                "s", document, second["result_id"], embedding_profile=OtherModel.profile
            )
            assert list(vectors.values()) == [[0.0, 1.0]]

    asyncio.run(scenario())


async def status(kb, receipt):
    return await kb.status(SimpleNamespace(scope_id="s", path_params={"request_id": receipt["request_id"]}))


def test_worker_preflight_rejects_only_invalid_revisions(tmp_path):
    original = PARSERS[".md"]
    counted = []

    def count(data, limits):
        counted.append(data)
        if data == b"renderer":
            return PreflightCounts()
        if not data.isdigit():
            raise ContentError(data.decode())
        return PreflightCounts(pages=int(data))

    def parse(data, limits):
        output = original.parse(data, limits)
        warning = ParseWarning(code="unsupported_content", feature="notes")
        return replace(output, coverage=output.coverage.model_copy(update={"warnings": (warning,)}))

    adapter = replace(
        original,
        capability=original.capability.model_copy(
            update={"limits": original.capability.limits.model_copy(update={"pages": 1000})}
        ),
        count=count,
        parse=parse,
    )

    async def scenario():
        writer = Writer()
        async with library(tmp_path, writer, parsers={".md": adapter}) as kb:
            first = await upload(kb, "first", b"1000")
            await process(kb, writer)
            report = await status(kb, first)
            assert report["state"] == "completed" and report["preflight"]["pages"] == 1000
            assert report["warnings"][0]["feature"] == "notes"
            for key, category in [
                ("1001", "preflight_limit_exceeded"),
                ("Expanded bytes exceed limit", "preflight_limit_exceeded"),
                ("Pixel limit", "preflight_limit_exceeded"),
                ("Encrypted", "encrypted_unsupported"),
                ("renderer", "renderer_unavailable"),
                ("Corrupt input", "corrupt_input"),
            ]:
                receipt = await upload(kb, key, key.encode())
                await process(kb, writer)
                report = await status(kb, receipt)
                assert report["state"] == "failed" and report["error_category"] == category
                assert report["preflight"]["status"] == "failed"
                assert report["current_revision"] == 1 and report["published_revision"] is None
            assert len(counted) == 7 and len(list((tmp_path / "parse-cache/v1").glob("*/*.json.gz"))) == 1

    asyncio.run(scenario())


def test_parse_cache_hit_preserves_preflight_counts_for_new_request(tmp_path):
    original = PARSERS[".md"]
    counted = []
    parsed = []

    def count(data, limits):
        counted.append(data)
        return PreflightCounts(pages=1000)

    def parse(data, limits):
        parsed.append(data)
        return original.parse(data, limits)

    adapter = replace(
        original,
        capability=original.capability.model_copy(
            update={"limits": original.capability.limits.model_copy(update={"pages": 1000})}
        ),
        count=count,
        parse=parse,
    )

    async def scenario():
        writer = Writer()
        data = b"abcd"
        async with library(tmp_path, writer, parsers={".md": adapter}) as kb:
            first = await upload(kb, "first", data, "first.md")
            await process(kb, writer)
            first_report = await status(kb, first)
            assert first_report["preflight"] == {"status": "passed", "input_bytes": 4, "pages": 1000}
            assert len(counted) == 1 and len(parsed) == 1

            # A distinct request under a different path reuses ParseCache and preserves source page counts.
            second = await upload(kb, "second", data, "second.md")
            await process(kb, writer)
            second_report = await status(kb, second)
            assert second_report["preflight"] == {"status": "passed", "input_bytes": 4, "pages": 1000}
            assert len(counted) == 1 and len(parsed) == 1

            # A legacy cache entry without persisted preflight reruns preflight without re-parsing.
            (cache,) = (tmp_path / "parse-cache/v1").glob("*/*.json.gz")
            envelope = json.loads(gzip.decompress(cache.read_bytes()))
            envelope.pop("preflight")
            envelope.pop("preflight_sha256")
            cache.write_bytes(gzip.compress(json.dumps(envelope).encode()))
            third = await upload(kb, "third", data, "third.md")
            await process(kb, writer)
            third_report = await status(kb, third)
            assert third_report["preflight"] == {"status": "passed", "input_bytes": 4, "pages": 1000}
            assert len(counted) == 2 and len(parsed) == 1

            # Tampered preflight counts fail integrity validation and trigger repair via re-parse.
            envelope = json.loads(gzip.decompress(cache.read_bytes()))
            envelope["preflight"]["pages"] = 999
            cache.write_bytes(gzip.compress(json.dumps(envelope).encode()))
            fourth = await upload(kb, "fourth", data, "fourth.md")
            await process(kb, writer)
            fourth_report = await status(kb, fourth)
            assert fourth_report["preflight"] == {"status": "passed", "input_bytes": 4, "pages": 1000}
            assert len(counted) == 3 and len(parsed) == 2

    asyncio.run(scenario())


def test_truncated_image_is_not_a_pixel_limit_failure(tmp_path):
    pytest.importorskip("rapidocr")

    async def scenario():
        writer = Writer()
        async with library(tmp_path, writer) as kb:
            receipt = await upload(kb, "truncated", b"\x89PNG\r\n\x1a\n", "truncated.png")
            await process(kb, writer)
            report = await status(kb, receipt)
            assert report["state"] == "failed" and report["error_category"] == "corrupt_input"
            assert not writer.history

    asyncio.run(scenario())


@pytest.mark.parametrize("interruption", [TimeoutError, asyncio.CancelledError])
def test_resume_only_missing_batches(tmp_path, interruption):
    writer = Writer()
    data = "\n\n".join(f"# Section {i}\n\nDetails {i}" for i in range(11)).encode()
    batches = []
    parsers = {".md": replace(PARSERS[".md"], count=lambda *_: PreflightCounts(pages=1000))}

    class Interrupted(Embedding):
        async def embed(self, texts):
            if len(batches) == 2:
                batches.append([])
                raise interruption()
            batches.append(texts)
            return await super().embed(texts)

    async def scenario():
        async with library(tmp_path, writer, Interrupted(), embedding_batch_size=3, parsers=parsers) as kb:
            receipt = await upload(kb, "long", data)
            with pytest.raises(interruption):
                await process(kb, writer)
            report = await status(kb, receipt)
            assert report["stage"] == "embedding" and report["embedded_chunks"] == 6
            assert report["preflight"]["pages"] == 1000
            assert not writer.history
        async with library(tmp_path, writer, Interrupted(), embedding_batch_size=3, parsers=parsers) as restarted:
            await process(restarted, writer)
            report = await status(restarted, receipt)
            assert report["state"] == "completed" and report["published_revision"] == 1
            assert report["preflight"]["pages"] == 1000
            assert report["total_chunks"] == len({t for batch in batches for t in batch}) == sum(map(len, batches))
            assert not list((tmp_path / "processing-checkpoints").iterdir())

    asyncio.run(scenario())


@pytest.mark.parametrize("crash", [False, True])
def test_exhausted_document_does_not_poison_window(tmp_path, crash):
    calls = []

    class Failing(Embedding):
        async def embed(self, texts):
            calls.append(texts)
            if "toxic" in texts[0]:
                if crash:
                    raise asyncio.CancelledError
                raise TimeoutError
            return await super().embed(texts)

    async def scenario():
        writer = Writer()
        async with library(tmp_path, writer, Failing()) as kb:
            poison = await upload(kb, "poison", b"toxic " * 50)
            small = await upload(kb, "small", b"safe", "small.md")
            for _ in range(3 if crash else 2):
                with pytest.raises(asyncio.CancelledError if crash else TimeoutError):
                    await process(kb, writer)
                assert not writer.history and (await status(kb, small))["stage"] == "prepared"
            await process(kb, writer)
            report = await status(kb, poison)
            assert report["error_category"] == "poison_pill_exhausted" and report["attempt_count"] == 3
            assert (await status(kb, small))["published_revision"] == 1
            assert len(calls) == 4 and "safe" in calls[0][0]

    asyncio.run(scenario())


@pytest.mark.parametrize("remove", [False, True])
def test_local_edit_reuses_vectors_and_postings_and_preserves_history(tmp_path, monkeypatch, remove):
    from pc_knowledge_base import store as storage

    from tests.knowledge_base.test_retrieval_optimization import indexed_library
    from tests.knowledge_base.test_revision_evidence import edit_chunk

    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            await ingest(
                "src", "c", "notes.md", "\n\n".join(f"# Section {i}\n\noriginal content {i}" for i in range(24))
            )
            head = await kb.ctx.reads("s1").get("src")
            previous = head.content["result_id"]
            before = await store.blocks("s1", "src", previous)
            assert len(before) >= 20
            embedded, segmented = [], []
            embed = kb.embedding.embed
            tokens = storage.tokens

            async def recorded(values):
                embedded.extend(values)
                return await embed(values)

            def segment(text, **kwargs):
                segmented.append(text)
                return tokens(text, **kwargs)

            monkeypatch.setattr(kb.embedding, "embed", recorded)
            monkeypatch.setattr(storage, "tokens", segment)
            new = await edit_chunk(
                kb, store, index=10, new=None if remove else lambda text: text.replace("original", "fresh")
            )
            assert new != previous
            assert len(embedded) == len(segmented) == (0 if remove else 1)
            if not remove:
                assert "fresh" in segmented[0]
            assert await store.blocks("s1", "src", previous) == before
            after = await store.blocks("s1", "src", new)
            assert before[10]["text"] not in [b["text"] for b in after]

    asyncio.run(scenario())


def test_soft_deadline_persists_the_completed_batch_and_rejects_wrong_dimension(tmp_path):
    writer = Writer()
    calls = []

    class Delayed(Embedding):
        async def embed(self, texts):
            calls.append(texts)
            if len(calls) == 1:
                await asyncio.sleep(1.05)
            if len(calls) == 2:
                return [[1.0] for _ in texts]
            return await super().embed(texts)

    async def scenario():
        async with library(tmp_path, writer, Delayed(), embedding_batch_size=1, soft_time_budget_seconds=1) as kb:
            receipt = await upload(kb, "delayed", b"# First\n\nbody\n\n# Second\n\nbody")
            with pytest.raises(TimeoutError, match="budget"):
                await process(kb, writer)
            assert not writer.history and (await status(kb, receipt))["embedded_chunks"] == 1
            with pytest.raises(RuntimeError, match="Invalid embedding"):
                await process(kb, writer)
            assert not writer.history
            await process(kb, writer)
            assert (await status(kb, receipt))["published_revision"] == 1
            assert len(calls) == 3 and calls[0] != calls[1] == calls[2]

    asyncio.run(scenario())


def test_first_chunk_identifiers_follow_the_new_title_even_when_prefix_is_unchanged(tmp_path):
    from pc_knowledge_base.content import identifier_token
    from pc_knowledge_base.store import chunks

    from tests.knowledge_base.test_retrieval_optimization import indexed_library
    from tests.knowledge_base.test_revision_evidence import edit_chunk

    async def scenario():
        async with indexed_library(tmp_path) as (kb, store, ingest):
            prefix = "long heading " * 6
            await ingest("src", "c", "notes.md", f"Introduction.\n\n# {prefix}old_table\n\nBody")
            head = await kb.ctx.reads("s1").get("src")
            previous = head.content["result_id"]
            new = await edit_chunk(kb, store, index=1, new=lambda text: text.replace("old_table", "new_table"))
            for result, expected, removed in ((previous, "old_table", "new_table"), (new, "new_table", "old_table")):
                row = await store.one(chunks, scope_id="s1", document_id="src", result_id=result, ordinal=0)
                assert identifier_token(expected) in row["tokens"].split()
                assert identifier_token(removed) not in row["tokens"].split()

    asyncio.run(scenario())
