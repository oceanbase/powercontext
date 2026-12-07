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

"""Score the frozen PDF without changing its sources, labels or scorer."""

import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("pypdf")
pytest.importorskip("pypdfium2")
pytest.importorskip("rapidocr")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.parser_contract import read_parsed_document, serialize_parsed_document
from pc_knowledge_base.pdf import ADAPTER

from evaluation.knowledge_base.__main__ import read_results, score_parse
from evaluation.knowledge_base.fixtures import generate, manifest


def test_frozen_pdf_text_order_geometry_and_coverage_with_shared_readback(tmp_path):
    files, expected = generate()
    observed = manifest(files, expected)
    root = Path(__file__).resolve().parents[2] / "evaluation" / "knowledge_base"
    frozen = json.loads((root / "manifest.json").read_text())
    for key in ("dataset_sha256", "expected_sha256", "generator_sha256", "raster_assets_sha256"):
        assert observed[key] == frozen[key]
    document = ADAPTER.parse_document(files["drainage.pdf"])
    encoded = serialize_parsed_document(document)
    (tmp_path / "drainage.pdf.json").write_bytes(encoded)
    result = read_results(tmp_path, files, subset=True)["drainage.pdf"]
    assert result == document == read_parsed_document(encoded)
    assert result.schema_version == 1
    assert score_parse({"drainage.pdf": result}, expected)
