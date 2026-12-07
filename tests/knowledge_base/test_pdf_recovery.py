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

"""Complete-page recovery through the shared parser session boundary."""

import sys
from pathlib import Path

import pytest

pytest.importorskip("pypdf")
pytest.importorskip("pypdfium2")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))

from pc_knowledge_base.parser_contract import (
    ContentError,
    PageCheckpoint,
    read_parsed_document,
    serialize_parsed_document,
)
from pc_knowledge_base.pdf import ADAPTER
from test_pdf import pdf_bytes, text


def test_recovery_of_noncontiguous_pages_matches_fresh_document_and_survives_json():
    source = pdf_bytes([text("First", 30, 450), text("Second", 30, 450), text("Third", 30, 450)])
    fresh = ADAPTER.parse_document(source)
    session = ADAPTER.open_session(source)
    try:
        saved = PageCheckpoint.from_page(session.parse_page(2))
        checkpoint = PageCheckpoint.model_validate_json(saved.model_dump_json())
    finally:
        session.close()
    resumed = ADAPTER.open_session(source, restored_pages=(checkpoint,))
    try:
        assert resumed.preflight().pages == 3
        pages = [resumed.parse_page(i) for i in range(3)]
        result = resumed.finalize(pages)
        assert result == fresh
        assert read_parsed_document(serialize_parsed_document(result)) == fresh
        assert pages[2] == checkpoint.page_result
    finally:
        resumed.close()


@pytest.mark.parametrize("damage", ["source", "profile", "page", "digest", "schema", "payload", "raster", "duplicate"])
def test_corrupt_or_foreign_checkpoints_cannot_be_reused(damage):
    source = pdf_bytes([text("Kept", 30, 450), text("Next", 30, 450)])
    session = ADAPTER.open_session(source)
    try:
        checkpoint = PageCheckpoint.from_page(session.parse_page(0))
    finally:
        session.close()
    if damage == "source":
        checkpoint = checkpoint.model_copy(update={"source_digest": "f" * 64})
    elif damage == "profile":
        checkpoint = checkpoint.model_copy(
            update={"profile": checkpoint.profile.model_copy(update={"version": "other"})}
        )
    elif damage == "page":
        checkpoint = checkpoint.model_copy(update={"page": 1})
    elif damage == "digest":
        checkpoint = checkpoint.model_copy(update={"payload_digest": "0" * 64})
    elif damage == "schema":
        checkpoint = checkpoint.model_copy(update={"schema_version": 99})
    elif damage == "payload":
        result = checkpoint.page_result
        checkpoint = checkpoint.model_copy(
            update={
                "page_result": result.model_copy(
                    update={"blocks": (result.blocks[0].model_copy(update={"text": "corrupt"}),)}
                )
            }
        )
    elif damage == "raster":
        result = checkpoint.page_result
        from pc_knowledge_base.parser_contract import RasterSize

        report = result.report.model_copy(
            update={"method": "ocr", "raster_size": RasterSize.model_construct(width=2001, height=1)}
        )
        checkpoint = checkpoint.model_copy(update={"page_result": result.model_copy(update={"report": report})})
    values = (checkpoint, checkpoint) if damage == "duplicate" else (checkpoint,)
    resumed = ADAPTER.open_session(source, restored_pages=values)
    try:
        for _ in range(2):
            with pytest.raises(ContentError) as caught:
                resumed.preflight()
            assert caught.value.report is not None and caught.value.report.code == "pdf_profile_mismatch"
    finally:
        resumed.close()


@pytest.mark.parametrize("restore_all", [True, False])
def test_restored_and_new_pages_share_exact_complete_output_budget(restore_all):
    from dataclasses import replace

    source = pdf_bytes([text("Budget first", 30, 450), text("Next", 30, 450)])
    fresh = ADAPTER.parse_document(source)
    budget = len(serialize_parsed_document(fresh))
    session = ADAPTER.open_session(source)
    try:
        checkpoints = tuple(PageCheckpoint.from_page(session.parse_page(i)) for i in range(2))
    finally:
        session.close()
    for limit in (budget, budget - 1):
        adapter = replace(
            ADAPTER,
            capability=ADAPTER.capability.model_copy(
                update={"limits": ADAPTER.capability.limits.model_copy(update={"output_bytes": limit})}
            ),
        )
        restored = checkpoints if restore_all else checkpoints[:1]
        resumed = adapter.open_session(source, restored_pages=restored)
        try:
            if limit == budget:
                assert resumed.finalize(resumed.parse_page(i) for i in range(2)) == fresh
            else:
                with pytest.raises(ContentError) as caught:
                    resumed.finalize(resumed.parse_page(i) for i in range(2))
                report = caught.value.report
                assert report is not None and report.code == "pdf_output_limit"
                assert report.limit_violation is not None
                assert report.limit_violation.observed == budget
                assert report.limit_violation.limit == budget - 1
                assert len(report.completed_pages) == 1
                assert "Next" not in report.model_dump_json()
        finally:
            resumed.close()


def test_checkpoint_with_recomputed_digest_still_obeys_profile_raster_contract():
    from pc_knowledge_base.parser_contract import RasterSize

    source = pdf_bytes([text("Body", 30, 450)])
    session = ADAPTER.open_session(source)
    try:
        page = session.parse_page(0)
    finally:
        session.close()
    modified = page.model_copy(
        update={
            "report": page.report.model_copy(update={"method": "ocr", "raster_size": RasterSize(width=10, height=10)})
        }
    )
    checkpoint = PageCheckpoint.from_page(modified)
    resumed = ADAPTER.open_session(source, restored_pages=(checkpoint,))
    try:
        with pytest.raises(ContentError) as caught:
            resumed.preflight()
        assert caught.value.report is not None and caught.value.report.code == "pdf_profile_mismatch"
    finally:
        resumed.close()


def test_recomputed_checkpoint_cannot_change_warning_coordinate_contract():
    from pc_knowledge_base.parser_contract import Geometry, PageLocator

    source = pdf_bytes([text("Cell one", 40, 420) + "20 380 350 90 re S\n20 400 m 370 400 l S 195 380 m 195 470 l S"])
    session = ADAPTER.open_session(source)
    try:
        page = session.parse_page(0)
    finally:
        session.close()
    warning = page.report.warnings[0]
    false_region = Geometry(
        origin="bottom_left",
        unit="point",
        reference_box="crop_box",
        frame="unrotated_page",
        bounds=(0, 0, 1, 1),
        native_to_canonical=(1, 0, 0, 0, -1, 1),
        native_polygon=((0, 0), (1, 0), (1, 1), (0, 1)),
    )
    warning = warning.model_copy(update={"locator": PageLocator(page=0, region=false_region)})
    page = page.model_copy(update={"report": page.report.model_copy(update={"warnings": (warning,)})})
    session = ADAPTER.open_session(source, restored_pages=(PageCheckpoint.from_page(page),))
    try:
        with pytest.raises(ContentError) as caught:
            session.preflight()
        assert caught.value.report is not None and caught.value.report.code == "pdf_profile_mismatch"
    finally:
        session.close()


def test_recovery_cannot_relabel_crop_frame_as_media_frame():
    import io

    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import NameObject, RectangleObject

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes([text("Cropped body", 50, 450)]))))
    writer.pages[0][NameObject("/CropBox")] = RectangleObject((20, 20, 380, 480))
    output = io.BytesIO()
    writer.write(output)
    source = output.getvalue()
    session = ADAPTER.open_session(source)
    try:
        page = session.parse_page(0)
    finally:
        session.close()
    from pc_knowledge_base.parser_contract import PageLocator

    block = page.blocks[0]
    assert isinstance(block.locator, PageLocator) and block.locator.region is not None
    region = block.locator.region.model_copy(update={"reference_box": "media_box"})
    locator = block.locator.model_copy(update={"region": region})
    page = page.model_copy(update={"blocks": (block.model_copy(update={"locator": locator}),)})
    session = ADAPTER.open_session(source, restored_pages=(PageCheckpoint.from_page(page),))
    try:
        with pytest.raises(ContentError) as caught:
            session.preflight()
        assert caught.value.report is not None and caught.value.report.code == "pdf_profile_mismatch"
    finally:
        session.close()
