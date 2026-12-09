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

from codecs import BOM_UTF8
from dataclasses import replace

import pytest

from evaluation.knowledge_base.__main__ import score_parse
from evaluation.knowledge_base.fixtures import generate
from pc_knowledge_base.content import chunk_document
from pc_knowledge_base.parse_csv import CSV_ADAPTER
from pc_knowledge_base.parse_txt import TXT_ADAPTER
from pc_knowledge_base.parser_contract import ContentError, ParsedDocument, ResourceLimits


@pytest.mark.parametrize("prefix", [b"", BOM_UTF8])
def test_txt_preserves_plain_text_and_character_positions(prefix):
    text = "# 标题\r\n\r\n* 😀\r下一行\n最后一行"
    document = TXT_ADAPTER.parse_document(prefix + (text + "\r\n").encode())
    (block,) = document.blocks
    assert block.text == text
    assert block.locator.model_dump() == {"kind": "characters", "characters": {"start": 0, "end": len(text)}}
    assert document.coverage.covered == document.coverage.total == 1


def test_txt_byte_limit_includes_bom():
    data = BOM_UTF8 + b"x" * (10_000_000 - len(BOM_UTF8))
    (block,) = TXT_ADAPTER.parse_document(data).blocks
    assert block.text == "x" * (10_000_000 - len(BOM_UTF8))
    with pytest.raises(ContentError, match="exceeds 10000000 bytes"):
        TXT_ADAPTER.parse_document(data + b"x")


@pytest.mark.parametrize("newline", ["\r", "\n", "\r\n"])
def test_csv_maps_multiline_fields_to_logical_records_and_columns(newline):
    field = f'你好, "世界"{newline}下一行'
    data = BOM_UTF8 + f'42,"你好, ""世界""{newline}下一行",,done{newline}7,ok'.encode()
    document = CSV_ADAPTER.parse_document(data)

    assert [block.text for block in document.blocks] == ["42", field, "done", "7", "ok"]
    assert [block.locator.model_dump() for block in document.blocks] == [
        {"kind": "records", "rows": {"start": row, "end": row + 1}, "columns": {"start": col, "end": col + 1}}
        for row, col in [(0, 0), (0, 1), (0, 3), (1, 0), (1, 1)]
    ]
    assert document.coverage.covered == document.coverage.total == 2
    assert not document.coverage.warnings


@pytest.mark.parametrize(
    ("adapter", "data", "message"),
    [
        (TXT_ADAPTER, b"\xff", "UTF-8"),
        (TXT_ADAPTER, b" \r\n", "non-whitespace"),
        (CSV_ADAPTER, b"\xff", "UTF-8"),
        (CSV_ADAPTER, b"", "non-whitespace"),
        (CSV_ADAPTER, b", ,", "non-whitespace"),
        (CSV_ADAPTER, b'a,b\r\n42,"unclosed\r\nfield', "physical line 3"),
    ],
)
def test_parser_rejects_invalid_or_empty_content(adapter, data, message):
    with pytest.raises(ContentError, match=message):
        adapter.parse_document(data)


@pytest.mark.parametrize(
    ("budget", "valid", "invalid", "message"),
    [
        ("input_bytes", b"ab", b"abc", "bytes"),
        ("rows", b"a\nb", b"a\nb\nc", "records"),
        ("columns", b"a,b", b"a,b,c", "columns"),
        ("cells", b"a,", b"a,,", "cells"),
        ("extracted_chars", b"ab", b"abc", "extracted characters"),
    ],
)
def test_csv_enforces_budget_at_boundary(budget, valid, invalid, message):
    limits = ResourceLimits(**({"input_bytes": 100} | {budget: 2}))
    adapter = replace(CSV_ADAPTER, capability=CSV_ADAPTER.capability.model_copy(update={"limits": limits}))

    assert adapter.parse_document(valid).blocks
    with pytest.raises(ContentError, match=message):
        adapter.parse_document(invalid)


@pytest.mark.parametrize(("name", "adapter"), [("cooling.txt", TXT_ADAPTER), ("shift.csv", CSV_ADAPTER)])
def test_parser_matches_evaluation_fixture_and_preserves_chunk_locators(name, adapter):
    files, expected = generate()
    document = adapter.parse_document(files[name], profile=adapter.profile())
    restored = ParsedDocument.model_validate_json(document.model_dump_json())
    assert restored == document
    assert score_parse({name: restored}, expected)
    chunks = chunk_document(restored, {"max_chars": 256, "overlap": 0})
    assert [chunk["text"] for chunk in chunks] == [block.text for block in restored.blocks]
    assert [chunk["source_locator"] for chunk in chunks] == [
        block.locator.model_dump(mode="json") for block in restored.blocks
    ]
