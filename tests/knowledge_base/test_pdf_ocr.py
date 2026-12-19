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

"""Verify the PDF OCR adapter's real inference input and strict native failure boundary."""

import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("rapidocr")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.pdf_ocr import OcrError, PdfOcr  # noqa: E402


@pytest.fixture(scope="module")
def ocr():
    return PdfOcr()


@pytest.mark.parametrize("size", [(2000, 100), (2000, 1), (1, 2000), (100, 2000), (16, 2000), (2000, 2000), (1, 1)])
def test_real_detector_never_upscales_and_preserves_pixels(ocr, monkeypatch, size):
    width, height = size
    image = np.full((height, width, 3), 255, dtype=np.uint8)
    image[0, 0] = (0, 127, 255)
    engine = ocr.detector.session
    observed = []

    def infer(tensor):
        observed.append((tensor.shape, tensor.dtype, tensor.nbytes))
        assert tensor.shape == (1, 3, (height + 31) // 32 * 32, (width + 31) // 32 * 32)
        assert tensor.dtype == np.float32 and tensor.nbytes <= 48_771_072
        assert tensor[0, :, 0, 0].tolist() == pytest.approx([-1, -1 / 255, 1], abs=1e-6)
        assert (tensor[0, :, height:, :] == 1).all() and (tensor[0, :, :, width:] == 1).all()
        return engine(tensor)

    monkeypatch.setattr(ocr.detector, "session", infer)
    assert ocr(image) == ()
    assert len(observed) == 1  # externally declared page batch=1


@pytest.mark.parametrize(
    "image",
    [
        np.zeros((1, 2001, 3), dtype=np.uint8),
        np.zeros((2001, 1, 3), dtype=np.uint8),
        np.zeros((1, 1, 3), dtype=np.float64),
        np.zeros((1, 1, 4), dtype=np.uint8),
        np.zeros((0, 1, 3), dtype=np.uint8),
    ],
)
def test_oversized_or_wrong_dtype_is_rejected_before_inference(ocr, monkeypatch, image):
    def forbidden(_):
        pytest.fail("invalid input reached model inference")

    monkeypatch.setattr(ocr.detector, "session", forbidden)
    with pytest.raises(OcrError, match="pdf_ocr_input_limit"):
        ocr(image)


def test_raw_contour_saturation_is_not_silent_truncation(ocr, monkeypatch):
    def infer(tensor):
        output = np.zeros((1, 1, *tensor.shape[2:]), dtype=np.float32)
        output[0, 0, 4::8, 4::8] = 1
        return output

    monkeypatch.setattr(ocr.detector, "session", infer)
    with pytest.raises(OcrError, match="pdf_ocr_candidate_limit"):
        ocr(np.full((512, 512, 3), 255, dtype=np.uint8))


@pytest.mark.parametrize("stage", ["detector", "classifier", "recognizer"])
@pytest.mark.parametrize("failure", ["throw", "wrong-count", "nan"])
def test_model_errors_and_return_mismatches_are_hard_failures(ocr, monkeypatch, stage, failure):
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (1000, 240), "white")
    ImageDraw.Draw(image).text(
        (30, 40), "Verify backups before restarting.", font=ImageFont.load_default(size=36), fill="black"
    )
    stage_object = getattr(ocr, stage)
    engine = stage_object.session

    def infer(tensor):
        if failure == "throw":
            raise RuntimeError("private-provider-path-and-content")
        output = engine(tensor)
        if failure == "wrong-count":
            return np.concatenate((output, output), axis=0)
        output.flat[0] = np.nan
        return output

    monkeypatch.setattr(stage_object, "session", infer)
    with pytest.raises(OcrError) as caught:
        ocr(np.asarray(image))
    assert str(caught.value) == "pdf_ocr_failed"


def test_candidates_and_stage_gaps_are_clipped_out_of_padding(ocr, monkeypatch):
    # Candidates 0/1 cross the right edge; candidate 2 is entirely in padding.
    boxes = np.array(
        [
            [[60, 10], [96, 10], [96, 30], [60, 30]],
            [[10, 30], [40, 30], [40, 50], [10, 50]],
            [[80, 40], [95, 40], [95, 60], [80, 60]],
        ],
        dtype=np.int32,
    )
    monkeypatch.setattr(ocr.detector, "session", lambda tensor: np.zeros((1, 1, *tensor.shape[2:]), np.float32))
    monkeypatch.setattr(
        ocr.detector,
        "postprocess_op",
        type(
            "Post",
            (),
            {
                "thresh": 0.3,
                "dilation_kernel": None,
                "__call__": lambda self, output, shape: (boxes, [0.9, 0.9, 0.9]),
            },
        )(),
    )
    outputs = iter([("Clipped text", 0.3), ("", 0.0)])
    monkeypatch.setattr(
        ocr.recognizer,
        "postprocess_op",
        type(
            "Decode",
            (),
            {
                "character": ["blank", "x"],
                "__call__": lambda self, output, words: ([next(outputs)], []),
            },
        )(),
    )
    monkeypatch.setattr(ocr.recognizer, "session", lambda tensor: np.zeros((1, 5, 2), np.float32))
    results = ocr(np.full((64, 65, 3), 255, np.uint8))
    assert [r.state for r in results] == ["low_score", "empty"]
    assert results[0].polygon == ((60.0, 10.0), (65.0, 10.0), (65.0, 30.0), (60.0, 30.0))
    assert all(0 <= x <= 65 and 0 <= y <= 64 for r in results for x, y in r.polygon)


def test_missing_local_model_fails_without_download(monkeypatch):
    read = Path.read_bytes

    def read_asset(path):
        if path.name == "PP-OCRv6_det_small.onnx":
            raise FileNotFoundError("private-model-location")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", read_asset)
    with pytest.raises(OcrError, match=r"^pdf_ocr_failed$"):
        PdfOcr()


def test_recognizer_dynamic_width_is_checked_before_resize(ocr, monkeypatch):
    import cv2

    def forbidden(*args, **kwargs):
        pytest.fail("oversized recognizer plan reached resize")

    monkeypatch.setattr(cv2, "resize", forbidden)
    with pytest.raises(OcrError, match="pdf_ocr_input_limit"):
        ocr.recognize(np.full((1, 2829, 3), 255, np.uint8))


@pytest.mark.parametrize("boxes", [np.empty((0, 5, 2), np.int32), np.empty((0,), object)])
def test_malformed_empty_detection_is_not_normal_no_candidates(ocr, monkeypatch, boxes):
    monkeypatch.setattr(ocr.detector, "session", lambda tensor: np.zeros((1, 1, *tensor.shape[2:]), np.float32))
    monkeypatch.setattr(
        ocr.detector,
        "postprocess_op",
        type(
            "Post",
            (),
            {
                "thresh": 0.3,
                "dilation_kernel": None,
                "__call__": lambda self, output, shape: (boxes, []),
            },
        )(),
    )
    with pytest.raises(OcrError, match=r"^pdf_ocr_failed$"):
        ocr(np.full((32, 32, 3), 255, np.uint8))
