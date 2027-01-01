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

"""Shared paged-parser production and readback contract."""

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base import content
from pc_knowledge_base.parser_contract import (
    BlockRange,
    Coverage,
    PageAsset,
    PageLocator,
    PageParseResult,
    PageReport,
    ParsedBlock,
    ParsedDocument,
    ParserProfile,
    ParseWarning,
    read_parsed_document,
    serialize_parsed_document,
)


def test_shared_document_readback_preserves_empty_page_and_chunk_source():
    digest = hashlib.sha256(b"immutable source").hexdigest()
    profile = ParserProfile(parser="synthetic", version="1", config_digest="a" * 64)
    document = ParsedDocument(
        source_digest=digest,
        format="pdf",
        profile=profile,
        coverage=Coverage(unit="page", covered=2, total=2),
        blocks=(ParsedBlock(text='中文😀 "quoted"', locator=PageLocator(page=0)),),
        page_count=2,
        pages=(
            PageReport(
                page=0,
                method="native",
                coverage_state="covered",
                block_range=BlockRange(start=0, end=1),
                asset=PageAsset(source_digest=digest, page=0),
            ),
            PageReport(
                page=1,
                method="blank",
                coverage_state="covered",
                block_range=BlockRange(start=1, end=1),
                asset=PageAsset(source_digest=digest, page=1),
            ),
        ),
    )
    encoded = serialize_parsed_document(document)
    assert document.schema_version == 1
    assert "中文😀".encode() in encoded
    assert read_parsed_document(encoded) == document
    assert ParsedDocument.model_validate_json(document.model_dump_json()) == document
    assert content.chunk_document(document, {"max_chars": 80, "overlap": 10})[0]["source_locator"] == {
        "kind": "page",
        "page": 0,
    }
    with pytest.raises(ValueError):
        read_parsed_document(encoded.replace(b'"schema_version":1', b'"schema_version":2'))
    with pytest.raises(ValueError):
        ParsedDocument.model_validate({**document.model_dump(), "pages": document.pages[::-1]})
    for missing in ("page_count", "pages"):
        invalid = document.model_dump()
        invalid.pop(missing)
        with pytest.raises(ValueError):
            ParsedDocument.model_validate(invalid)
    page = PageParseResult(
        source_digest=digest,
        profile=profile,
        page=0,
        blocks=document.blocks,
        report=document.pages[0].model_dump(exclude={"block_range"}),
    )
    assert PageParseResult.model_validate_json(page.model_dump_json()) == page


@pytest.mark.parametrize(
    ("source_format", "locator_json", "result_id"),
    [
        (
            "markdown",
            '{"kind":"lines","lines":{"end":1,"start":0}}',
            "6afc0303f79473e51a56ab252cd75d9981960bcf55e3b242230d417bbaa3ce25",
        ),
        (
            "png",
            '{"confidence":null,"index":0,"kind":"image","region":'
            '{"bounds":[0.0,0.0,100.0,100.0],"frame":"decoded_image",'
            '"native_polygon":[[0.0,0.0],[100.0,0.0],[100.0,50.0],[0.0,50.0]],'
            '"native_to_canonical":[0.01,0.0,0.0,0.0,0.01,0.0],"origin":"top_left",'
            '"reference_box":"image","unit":"pixel"}}',
            "308cc46a43078ba4ae5e59f46b6c94ae1496dee7c2a71175c89a64b177ac1605",
        ),
        (
            "pdf",
            '{"kind":"page","page":0,"region":null}',
            "65c7e3f27b4aa7f65053f411babdeb16a277cb5a2245634a68598504aea3faac",
        ),
    ],
)
def test_historical_documents_keep_json_and_result_identity(source_format, locator_json, result_id):
    encoded = (
        '{"blocks":[{"heading_path":[],"locator":' + locator_json + ',"references":[],"text":"Visible"}],'
        '"coverage":{"covered":1,"total":1,"unit":"block","warnings":[]},'
        '"format":"' + source_format + '","profile":{"config_digest":"' + "b" * 64 + '",'
        '"locator_version":1,"model_digest":null,"parser":"historical","version":"1"},'
        '"schema_version":1,"source_digest":"' + "a" * 64 + '"}'
    ).encode()
    document = read_parsed_document(encoded)
    assert document.result_id == result_id
    assert document.page_count is None and document.pages == ()
    assert serialize_parsed_document(document) == encoded
    assert json.loads(document.model_dump_json()) == json.loads(encoded)
    assert document.model_dump(mode="json") == json.loads(encoded)
    with pytest.raises(ValueError):
        read_parsed_document(encoded.replace(b'"schema_version":1', b'"schema_version":99'))
    with pytest.raises(ValueError):
        ParsedDocument.model_validate({**json.loads(encoded), "unknown_field": []})


@pytest.mark.parametrize("method", ["preflight", "parse_document"])
@pytest.mark.parametrize("session_rejects", [True, False], ids=["session-limit", "adapter-limit"])
def test_session_adapter_closes_and_preserves_failure_facts(method, session_rejects):
    from pc_knowledge_base.parser_contract import (
        ContentError,
        FormatCapability,
        ParseFailure,
        ParserAdapter,
        PreflightCounts,
        ResourceLimits,
    )

    digest = hashlib.sha256(b"source").hexdigest()
    profile = ParserProfile(parser="synthetic", version="1", config_digest="a" * 64)
    failure = ParseFailure(
        source_digest=digest,
        profile=profile,
        code="pdf_page_limit",
        stage="preflight",
        page_count=1001,
        coverage=Coverage(
            unit="page",
            covered=0,
            total=1001,
            warnings=(ParseWarning(code="coverage_unknown", feature="unprocessed_pages"),),
        ),
    )
    closed = []

    class Session:
        def preflight(self):
            if session_rejects:
                raise ContentError("pdf_page_limit", report=failure)
            return PreflightCounts(pages=1001)

        def parse_page(self, page):
            pytest.fail("preflight failure must stop extraction")

        def finalize(self, pages):
            pytest.fail("preflight failure must stop finalization")

        def close(self):
            closed.append(True)

    adapter = ParserAdapter(
        capability=FormatCapability(
            format="pdf",
            extensions=(".pdf",),
            limits=ResourceLimits(input_bytes=50_000_000, pages=1000, output_bytes=100_000_000),
        ),
        profile=lambda: profile,
        session_factory=lambda data, limits, pinned, restored: Session(),
    )
    with pytest.raises(ContentError) as caught:
        getattr(adapter, method)(b"source")
    if session_rejects:
        assert caught.value.report == failure
    else:
        assert str(caught.value) == "Document exceeds 1000 pages"
    assert closed == [True]
    with pytest.raises(ValueError):
        ParserAdapter(adapter.capability, adapter.profile)


def test_session_entry_and_exact_utf8_output_budget():
    from pc_knowledge_base.parser_contract import (
        ContentError,
        FormatCapability,
        PageProcessingReport,
        PageResultAssembler,
        ParserAdapter,
        PreflightCounts,
        ResourceLimits,
    )

    data = b"source"
    digest = hashlib.sha256(data).hexdigest()
    profile = ParserProfile(parser="synthetic", version="1", config_digest="a" * 64)
    page = PageParseResult(
        source_digest=digest,
        profile=profile,
        page=0,
        blocks=(ParsedBlock(text='中文😀\\\n"\t' * 4, locator=PageLocator(page=0)),),
        report=PageProcessingReport(
            page=0, method="native", coverage_state="covered", asset=PageAsset(source_digest=digest, page=0)
        ),
    )
    assembly = PageResultAssembler(digest, profile, 1, 100_000_000)
    assembly.add(page)
    expected = assembly.finish()
    size = len(serialize_parsed_document(expected))
    assert assembly.output_bytes == size

    class Session:
        def __init__(self, source, limits, pinned, restored):
            assert source == data and pinned == profile and restored == ()
            self.assembly = PageResultAssembler(digest, pinned, 1, limits.output_bytes)

        def preflight(self):
            return PreflightCounts(pages=1)

        def parse_page(self, index):
            assert index == 0
            self.assembly.add(page)
            return page

        def finalize(self, pages):
            assert tuple(pages) == (page,)
            return self.assembly.finish()

        def close(self):
            pass

    for budget in (size + 1, size, size - 1):
        adapter = ParserAdapter(
            FormatCapability(
                format="pdf",
                extensions=(".pdf",),
                limits=ResourceLimits(input_bytes=10, pages=1000, output_bytes=budget),
            ),
            lambda: profile,
            session_factory=Session,
        )
        if budget >= size:
            assert adapter.parse_document(data) == expected
        else:
            with pytest.raises(ContentError) as caught:
                adapter.parse_document(data)
            assert caught.value.report is not None
            assert caught.value.report.code == "pdf_output_limit"
            assert caught.value.report.limit_violation is not None
            assert caught.value.report.limit_violation.model_dump() == {
                "resource": "output_bytes",
                "limit": budget,
                "observed": size,
            }


def test_real_pending_warning_is_counted_in_complete_output():
    from pc_knowledge_base.parser_contract import (
        ContentError,
        PageProcessingReport,
        PageResultAssembler,
        ParseWarning,
    )

    digest = "a" * 64
    profile = ParserProfile(parser="synthetic", version="1", config_digest="a" * 64)
    page = PageParseResult(
        source_digest=digest,
        profile=profile,
        page=0,
        blocks=(ParsedBlock(text="Visible text", locator=PageLocator(page=0)),),
        report=PageProcessingReport(
            page=0,
            method="ocr",
            coverage_state="gap",
            asset=PageAsset(source_digest=digest, page=0),
            warnings=(ParseWarning(code="coverage_unknown", feature="unprocessed_pages", locator=PageLocator(page=0)),),
        ),
    )
    assembly = PageResultAssembler(digest, profile, 1, 100_000_000)
    assembly.add(page)
    size = len(serialize_parsed_document(assembly.finish()))
    assert assembly.output_bytes == size
    too_small = PageResultAssembler(digest, profile, 1, size - 1)
    with pytest.raises(ContentError):
        too_small.add(page)


def test_complete_json_at_one_hundred_million_bytes_is_admitted():
    from pc_knowledge_base.parser_contract import ContentError, PageProcessingReport, PageResultAssembler

    digest = "a" * 64
    profile = ParserProfile(parser="synthetic", version="1", config_digest="a" * 64)
    text = '中文😀\n\t"\\'
    page = PageParseResult(
        source_digest=digest,
        profile=profile,
        page=0,
        blocks=(ParsedBlock(text=text, locator=PageLocator(page=0)),),
        report=PageProcessingReport(
            page=0, method="native", coverage_state="covered", asset=PageAsset(source_digest=digest, page=0)
        ),
    )
    probe = PageResultAssembler(digest, profile, 1, 100_000_000)
    probe.add(page)
    overhead = len(serialize_parsed_document(probe.finish()))
    at_limit = page.model_copy(
        update={"blocks": (page.blocks[0].model_copy(update={"text": text + "a" * (100_000_000 - overhead)}),)}
    )
    admitted = PageResultAssembler(digest, profile, 1, 100_000_000)
    admitted.add(at_limit)
    assert admitted.output_bytes == 100_000_000
    assert len(serialize_parsed_document(admitted.finish())) == 100_000_000
    too_large = at_limit.model_copy(
        update={"blocks": (at_limit.blocks[0].model_copy(update={"text": at_limit.blocks[0].text + "a"}),)}
    )
    refused = PageResultAssembler(digest, profile, 1, 100_000_000)
    with pytest.raises(ContentError) as caught:
        refused.add(too_large)
    assert caught.value.report is not None
    assert caught.value.report.limit_violation is not None
    assert caught.value.report.limit_violation.observed == 100_000_001
    assert caught.value.report.code == "pdf_output_limit"
