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

import hashlib
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("defusedxml")

from evaluation.knowledge_base.fixtures import office

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.docx import DOCX_CAPABILITY, create_docx_adapter, parse_docx
from pc_knowledge_base.docx_renderer import RENDERER_ERROR, LibreOfficeRenderer
from pc_knowledge_base.parser_contract import ContentError, ParagraphLocator

fromstring = pytest.importorskip("defusedxml.ElementTree").fromstring

SCHEMA = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
REAL_RENDERER = pytest.mark.skipif(
    os.environ.get("PC_DOCX_RENDERER_ACCEPTANCE") != "1",
    reason="requires an explicitly pinned real LibreOffice/font environment",
)


def page_document(pages):
    paragraphs = []
    for page in range(pages):
        page_break = '<w:br w:type="page"/>' if page else ""
        paragraphs.append(f"<w:p><w:r>{page_break}<w:t>Page {page + 1}</w:t></w:r></w:p>")
    body = "".join(paragraphs) + '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/></w:sectPr>'
    return office(
        {
            "word/document.xml": (
                "wordprocessingml.document.main",
                f'<w:document xmlns:w="{SCHEMA}"><w:body>{body}</w:body></w:document>',
            )
        },
        "word/document.xml",
    )


def real_renderer():
    executable = Path(os.environ["PC_DOCX_TEST_SOFFICE"])
    font = os.environ["PC_DOCX_TEST_FONT"]
    return LibreOfficeRenderer(
        executable,
        os.environ["PC_DOCX_TEST_SOFFICE_VERSION"],
        {font: hashlib.sha256(Path(font).read_bytes()).hexdigest()},
        platform_identity=os.environ.get("PC_DOCX_TEST_PLATFORM"),
        timeout_seconds=float(os.environ.get("PC_DOCX_TEST_TIMEOUT", "180")),
    )


def test_missing_or_mismatched_renderer_is_a_deterministic_capability_error():
    renderer = LibreOfficeRenderer("/nonexistent/soffice", "26.8.3", {"missing-font": "a" * 64})
    with pytest.raises(ContentError, match=RENDERER_ERROR):
        renderer.count_pages(b"not reached")


@REAL_RENDERER
def test_real_renderer_counts_1000_and_1001_actual_pages():
    renderer = real_renderer()
    adapter = create_docx_adapter(renderer)
    thousand = page_document(1000)
    thousand_one = page_document(1001)

    assert adapter.preflight(thousand).pages == 1000
    count = adapter.count
    assert count is not None
    assert count(thousand_one, adapter.capability.limits).pages == 1001
    with pytest.raises(ContentError, match="Document exceeds 1000 pages"):
        adapter.preflight(thousand_one)

    print(
        "renderer=",
        renderer.identity(),
        "input_sha256=",
        {1000: hashlib.sha256(thousand).hexdigest(), 1001: hashlib.sha256(thousand_one).hexdigest()},
    )


@REAL_RENDERER
def test_real_renderer_counts_natural_text_flow_instead_of_explicit_breaks():
    renderer = real_renderer()
    lines = "".join(f"<w:t>Flowing line {line}</w:t>" + ("<w:br/>" if line < 399 else "") for line in range(400))
    data = office(
        {
            "word/document.xml": (
                "wordprocessingml.document.main",
                f'<w:document xmlns:w="{SCHEMA}"><w:body><w:p><w:r>{lines}</w:r></w:p>'
                '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/></w:sectPr></w:body></w:document>',
            )
        },
        "word/document.xml",
    )
    assert renderer.count_pages(data) > 1
    output = parse_docx(data, DOCX_CAPABILITY.limits)
    assert len(output.blocks) == 1
    assert output.blocks[0].locator == ParagraphLocator(paragraph=0)
    assert output.blocks[0].text.startswith("Flowing line 0\nFlowing line 1")


def test_fonts_conf_escapes_temporary_paths(tmp_path):
    root = tmp_path / "renderer&test"
    root.mkdir()
    font = root / "dummy.ttf"
    font.write_bytes(b"dummy")
    renderer = LibreOfficeRenderer(
        "/nonexistent/soffice",
        "26.8.3.1",
        {str(font): hashlib.sha256(b"dummy").hexdigest()},
    )
    config = renderer._prepare_fonts(root)

    parsed = fromstring(config.read_text())
    assert parsed.find("dir").text == str(root / "fonts")
    assert parsed.find("cachedir").text == str(root / "font-cache")


def test_renderer_environment_is_allowlisted(tmp_path, monkeypatch):
    monkeypatch.setenv("PC_DOCX_REVIEW_SECRET", "must-not-leak")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    font = tmp_path / "dummy.ttf"
    font.write_bytes(b"dummy")
    renderer = LibreOfficeRenderer(
        "/nonexistent/soffice",
        "26.8.3.1",
        {str(font): hashlib.sha256(b"dummy").hexdigest()},
    )

    environment = renderer._base_environment()
    assert "PC_DOCX_REVIEW_SECRET" not in environment
    assert environment["PATH"] == "/usr/bin:/bin"
    assert "HOME" not in environment
