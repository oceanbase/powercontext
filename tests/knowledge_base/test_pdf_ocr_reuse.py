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

"""Verify reuse with real OCR and a PDF adapter registered only for the test."""

import asyncio
import sys
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("pypdfium2")
pytest.importorskip("rapidocr")
from pdf_fixtures import pdf_bytes, scanned_pdf, text

from powercontext.builtin.plugins.storage import SQLitePluginStorage

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.content import PARSERS, Snapshots
from pc_knowledge_base.pdf import ADAPTER
from pc_knowledge_base.pdf_ocr import OcrError, PdfOcr
from pc_knowledge_base.service import KnowledgeBase
from pc_knowledge_base.store import Store


class PublicationRecorder:
    def __init__(self):
        self.publications = {}

    async def get(self, document, *, revision=None):
        return None

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def put(self, document, *, content, **_):
        self.publications[document] = content


@pytest.fixture
def ocr_initializations(monkeypatch):
    initializations = []
    initialize = PdfOcr.__init__

    def counted(engine):
        initialize(engine)
        initializations.append(True)

    monkeypatch.setattr(PdfOcr, "__init__", counted)
    return initializations


def test_worker_reuses_pdf_ocr_within_a_batch_and_recovers_from_failure(tmp_path, monkeypatch, ocr_initializations):
    pytest.importorskip("opendal")
    monkeypatch.setitem(PARSERS, ".pdf", ADAPTER)
    recognize = PdfOcr.__call__
    calls = 0

    def fail_one_document(engine, image):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OcrError()
        return recognize(engine, image)

    monkeypatch.setattr(PdfOcr, "__call__", fail_one_document)

    class Embedding:
        profile = "test-embedding"

        async def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]

    async def scenario():
        async with aclosing(SQLitePluginStorage(tmp_path / "plugin.db")) as storage:
            store = Store(storage, 2)
            await store.initialize()
            snapshots = Snapshots(tmp_path / "snapshots", [])
            embedding = Embedding()
            kb = KnowledgeBase(None, store, snapshots, embedding)
            writer = PublicationRecorder()
            await store.add_resource("scope", "scope", "settings", {"embedding_profile": embedding.profile})
            profile = ADAPTER.profile().model_dump(mode="json")
            labels = {
                "first": "Verify backups before restarting.",
                "second": "Check the filters before startup.",
                "fault": "Confirm pressure before opening.",
                "recovered": "Inspect the valves before testing.",
                "next-batch": "Confirm airflow before closing.",
            }
            sources = []
            for document, label in labels.items():
                snapshot, digest = snapshots.save(scanned_pdf(label))
                original = {"source_id": document, "source_type": "knowledge-base-file"}
                pinned = {
                    "document_id": document,
                    "base_revision": 0,
                    "snapshot": snapshot,
                    "content_digest": digest,
                    "relative_path": f"{document}.pdf",
                    "chunking": {"max_chars": 360, "overlap": 40},
                    "embedding_profile": embedding.profile,
                    "parser_profile": profile,
                }
                await store.add_resource(
                    "scope", "request", document, {"pinned": pinned, "original_source": original, "state": "pending"}
                )
                sources.append(
                    SimpleNamespace(
                        ref=document,
                        projection={"key": document, "payload": {"request_key": document, "original_source": original}},
                    )
                )
            await kb.generate(SimpleNamespace(scope_id="scope", sources=sources[:-1]), writer)
            assert len(ocr_initializations) == 2
            failed = await store.resource("scope", "request", "fault")
            assert (failed["value"]["state"], failed["value"]["error"]) == ("failed", "pdf_ocr_failed")
            assert writer.publications.keys() == {"first", "second", "recovered"}
            await kb.generate(SimpleNamespace(scope_id="scope", sources=sources[-1:]), writer)
            assert len(ocr_initializations) == 3
            assert writer.publications.keys() == labels.keys() - {"fault"}
            for document, manifest in writer.publications.items():
                blocks = await store.blocks("scope", document, manifest["result_id"])
                assert [block["text"] for block in blocks] == [labels[document]]
                assert manifest["parser_profile"] == profile
                assert manifest["parse_coverage"]["covered"] == 1

    asyncio.run(scenario())


def test_pdf_batch_loads_ocr_only_for_scans_and_replaces_it_on_profile_change(ocr_initializations):
    from pc_knowledge_base.pdf import PdfOcrBatch

    batch = PdfOcrBatch()
    adapter = batch.bind(ADAPTER)
    scan = scanned_pdf()
    changed_profile = ADAPTER.profile().model_copy(update={"version": "different"})
    changed = batch.bind(replace(ADAPTER, profile=lambda: changed_profile))

    adapter.parse_document(pdf_bytes([text("Native text", 30, 450)]))
    assert not ocr_initializations
    first = adapter.parse_document(scan)
    assert adapter.parse_document(scan) == first
    assert len(ocr_initializations) == 1
    updated = changed.parse_document(scan)
    assert updated.profile == changed_profile and updated.blocks == first.blocks
    assert len(ocr_initializations) == 2
    assert adapter.parse_document(scan) == first
    assert len(ocr_initializations) == 3
