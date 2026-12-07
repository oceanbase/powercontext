"""Shared paged-parser production and readback contract."""

import hashlib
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
    ParsedDocumentV2,
    ParserProfile,
    read_parsed_document,
    serialize_parsed_document,
)


def test_v2_readback_preserves_empty_page_and_chunk_source():
    digest = hashlib.sha256(b"immutable source").hexdigest()
    profile = ParserProfile(parser="synthetic", version="1", config_digest="a" * 64)
    document = ParsedDocumentV2(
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
    assert "中文😀".encode() in encoded
    assert read_parsed_document(encoded) == document
    assert content.chunk_document(document, {"max_chars": 80, "overlap": 10})[0]["source_locator"] == {
        "kind": "page",
        "page": 0,
    }
    with pytest.raises(ValueError):
        read_parsed_document(encoded.replace(b'"schema_version":2', b'"schema_version":3'))
    with pytest.raises(ValueError):
        ParsedDocumentV2.model_validate({**document.model_dump(), "pages": document.pages[::-1]})
    page = PageParseResult(
        source_digest=digest,
        profile=profile,
        page=0,
        blocks=document.blocks,
        report=document.pages[0].model_dump(exclude={"block_range"}),
    )
    assert PageParseResult.model_validate_json(page.model_dump_json()) == page


def test_session_adapter_closes_and_preserves_failure_facts():
    from pc_knowledge_base.parser_contract import (
        ContentError,
        FormatCapability,
        ParseFailure,
        ParserAdapter,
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
            unit="page", covered=0, total=1001, warnings=({"code": "coverage_unknown", "feature": "unprocessed_pages"},)
        ),
    )
    closed = []

    class Session:
        def preflight(self):
            raise ContentError("pdf_page_limit", report=failure)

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
        adapter.parse_document(b"source")
    assert caught.value.report == failure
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
            assert caught.value.report.code == "pdf_output_limit"
            assert caught.value.report.limit_violation.model_dump() == {
                "resource": "output_bytes",
                "limit": budget,
                "observed": size,
            }
