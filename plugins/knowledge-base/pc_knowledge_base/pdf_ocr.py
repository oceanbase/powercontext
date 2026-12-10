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

"""Bounded, strict OCR stages for complete PDF page rasters.

RapidOCR 3.10.0 supplies the pinned models and decoders. This adapter owns
preprocessing and stage validation; it never invokes the permissive high-level
pipeline, short-edge resizing or network model resolution.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path

import cv2
import numpy as np

from pc_knowledge_base.content import OCR_ASSETS

MAX_EDGE = 2000
PADDED_EDGE = 2016
MAX_TENSOR_BYTES = 48_771_072
MAX_CANDIDATES = 1000
TEXT_SCORE = 0.5


class OcrError(ValueError):
    """Only stable, content-free codes cross the native/model boundary."""

    def __init__(self, code="pdf_ocr_failed"):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class OcrRegion:
    text: str
    score: float
    polygon: tuple[tuple[float, float], ...]
    state: str  # recognized, empty or low_score: facts for later fusion
    characters: tuple[tuple[str, tuple[tuple[float, float], ...]], ...] = ()


def profile_config():
    return {
        "runtime": [
            (name, version(name))
            for name in (
                "rapidocr",
                "onnxruntime",
                "numpy",
                "opencv-python-headless",
                "pyclipper",
                "shapely",
                "omegaconf",
                "pyyaml",
            )
        ],
        "assets": OCR_ASSETS,
        "adapter": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "detector": {
            "padding": "right-bottom-white-32",
            "edge": PADDED_EDGE,
            "batch": 1,
            "dtype": "float32",
            "bytes": MAX_TENSOR_BYTES,
            "max_candidates": MAX_CANDIDATES,
            "thresh": 0.3,
            "box_thresh": 0.5,
            "unclip_ratio": 1.6,
            "dilation": True,
        },
        "classifier": {"shape": [1, 3, 48, 192], "threshold": 0.9},
        "recognizer": {"height": 48, "min_width": 320, "batch": 1, "bytes": MAX_TENSOR_BYTES, "text_score": TEXT_SCORE},
    }


def check_raster(image):
    if (
        not isinstance(image, np.ndarray)
        or image.dtype != np.uint8
        or image.ndim != 3
        or image.shape[2] != 3
        or not all(1 <= edge <= MAX_EDGE for edge in image.shape[:2])
        or image.nbytes != math.prod(image.shape)
        or image.nbytes > 12_000_000
    ):
        raise OcrError("pdf_ocr_input_limit")


def _tensor_plan(shape, *, detector=False):
    if (
        len(shape) != 4
        or shape[:2] != (1, 3)
        or not all(isinstance(x, int) and x > 0 for x in shape)
        or math.prod(shape) * 4 > MAX_TENSOR_BYTES
    ):
        raise OcrError("pdf_ocr_input_limit")
    if detector and (any(x > PADDED_EDGE or x % 32 for x in shape[2:])):
        raise OcrError("pdf_ocr_input_limit")


def detector_tensor(image):
    check_raster(image)
    height, width = image.shape[:2]
    padded_height, padded_width = (height + 31) // 32 * 32, (width + 31) // 32 * 32
    shape = (1, 3, padded_height, padded_width)
    _tensor_plan(shape, detector=True)
    # Validate before each allocating transform, using explicit float32 arithmetic.
    padded = np.full((padded_height, padded_width, 3), 255, dtype=np.uint8)
    padded[:height, :width] = image
    if padded.dtype != np.uint8 or padded.nbytes != padded_height * padded_width * 3:
        raise OcrError("pdf_ocr_input_limit")
    _tensor_plan(shape, detector=True)
    normalized = padded.astype(np.float32)
    normalized *= np.float32(1 / 255)
    normalized -= np.float32(0.5)
    normalized /= np.float32(0.5)
    if normalized.shape != padded.shape or normalized.dtype != np.float32 or normalized.nbytes != math.prod(shape) * 4:
        raise OcrError("pdf_ocr_input_limit")
    _tensor_plan(shape, detector=True)
    tensor = np.ascontiguousarray(normalized.transpose(2, 0, 1)[None])
    _check_tensor(tensor, shape, detector=True)
    return tensor


def _check_tensor(tensor, shape, *, detector=False):
    _tensor_plan(shape, detector=detector)
    if (
        not isinstance(tensor, np.ndarray)
        or tensor.shape != shape
        or tensor.dtype != np.float32
        or tensor.nbytes != math.prod(shape) * 4
        or not tensor.flags.c_contiguous
    ):
        raise OcrError("pdf_ocr_input_limit")


def _probabilities(output, shape):
    if (
        not isinstance(output, np.ndarray)
        or output.dtype != np.float32
        or output.shape != shape
        or not np.isfinite(output).all()
        or np.any(output < 0)
        or np.any(output > 1)
    ):
        raise OcrError()


def clip_polygon(polygon, width, height):
    """Clip the polygon, rather than clamping vertices and distorting its area."""
    points = list(polygon)
    for axis, boundary, greater in ((0, 0, True), (0, width, False), (1, 0, True), (1, height, False)):
        result = []
        if not points:
            return ()
        previous = points[-1]
        inside_previous = previous[axis] >= boundary if greater else previous[axis] <= boundary
        for current in points:
            inside = current[axis] >= boundary if greater else current[axis] <= boundary
            if inside != inside_previous:
                ratio = (boundary - previous[axis]) / (current[axis] - previous[axis])
                result.append(tuple(previous[i] + ratio * (current[i] - previous[i]) for i in (0, 1)))
            if inside:
                result.append(current)
            previous, inside_previous = current, inside
        points = result
    if len(points) < 3 or abs(cv2.contourArea(np.array(points, dtype=np.float32))) < 1:
        return ()
    return tuple((float(x), float(y)) for x, y in points)


class PdfOcr:
    def __init__(self):
        try:
            import rapidocr
            from onnxruntime import InferenceSession, SessionOptions  # ty: ignore[possibly-missing-import]
            from rapidocr.ch_ppocr_cls import TextClassifier
            from rapidocr.ch_ppocr_det import TextDetector
            from rapidocr.ch_ppocr_rec import TextRecognizer
            from rapidocr.utils.parse_parameters import ParseParams

            if version("rapidocr") != "3.10.0":
                raise OcrError()  # noqa: TRY301
            root = Path(rapidocr.__file__).parent
            for name, digest in OCR_ASSETS.items():
                if hashlib.sha256((root / name).read_bytes()).hexdigest() != digest:
                    raise OcrError()  # noqa: TRY301
            cfg = ParseParams.load(root / "config.yaml")
            cfg._set_flag("allow_objects", True)
            paths = ("PP-OCRv6_det_small.onnx", "ch_ppocr_mobile_v2.0_cls_mobile.onnx", "PP-OCRv6_rec_small.onnx")
            for section, filename in zip((cfg.Det, cfg.Cls, cfg.Rec), paths, strict=True):
                # Pre-created local sessions avoid the runtime's download resolver and
                # model-path operational logs. No document controls these paths.
                options = SessionOptions()
                options.enable_cpu_mem_arena = False
                section.session = InferenceSession(
                    str(root / "models" / filename), sess_options=options, providers=["CPUExecutionProvider"]
                )
            self.detector = TextDetector(cfg.Det)
            self.classifier = TextClassifier(cfg.Cls)
            self.recognizer = TextRecognizer(cfg.Rec)
        except OcrError:
            raise
        except Exception:
            raise OcrError() from None

    def detect(self, image):  # noqa: C901
        tensor = detector_tensor(image)
        shape = tensor.shape
        _check_tensor(tensor, shape, detector=True)
        output = self.detector.session(tensor)
        _probabilities(output, (1, 1, shape[2], shape[3]))
        post = self.detector.postprocess_op
        mask = (output[0, 0] > post.thresh).astype(np.uint8)
        if post.dilation_kernel is not None:
            mask = cv2.dilate(mask, post.dilation_kernel)
        contours = cv2.findContours(mask * 255, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)[-2]
        if len(contours) > MAX_CANDIDATES:
            raise OcrError("pdf_ocr_candidate_limit")
        boxes, scores = post(output, (shape[2], shape[3]))
        if (
            not isinstance(boxes, np.ndarray)
            or boxes.dtype.kind not in "if"
            or not isinstance(scores, (list, tuple))
            or len(boxes) != len(scores)
        ):
            raise OcrError()
        if len(boxes) == 0:
            if boxes.shape not in ((0,), (0, 4, 2)):
                raise OcrError()
            return ()
        if boxes.shape != (len(scores), 4, 2) or not np.isfinite(boxes).all():
            raise OcrError()
        height, width = image.shape[:2]
        results = []
        for box, score in zip(boxes, scores, strict=True):
            score = float(score)
            if not math.isfinite(score) or not 0 <= score <= 1:
                raise OcrError()
            points = np.asarray(box, dtype=np.float32)
            if (
                np.any(points < 0)
                or np.any(points[:, 0] > shape[3])
                or np.any(points[:, 1] > shape[2])
                or not cv2.isContourConvex(points)
                or cv2.contourArea(points) <= 0
            ):
                raise OcrError()
            polygon = clip_polygon(points.tolist(), width, height)
            if polygon:
                results.append((points, polygon))
        return tuple(results)

    def crop(self, image, points):
        # The detector frame is a right/bottom extension only: inverse mapping is
        # identity followed by clipping. Use real raster pixels for recognition.
        points = points.copy()
        points[:, 0] = np.clip(points[:, 0], 0, image.shape[1])
        points[:, 1] = np.clip(points[:, 1], 0, image.shape[0])
        width = max(1, int(max(np.linalg.norm(points[0] - points[1]), np.linalg.norm(points[2] - points[3]))))
        height = max(1, int(max(np.linalg.norm(points[0] - points[3]), np.linalg.norm(points[1] - points[2]))))
        if width > 2829 or height > 2829 or width * height * 3 > 24_000_000:
            raise OcrError("pdf_ocr_input_limit")
        destination = np.array(((0, 0), (width, 0), (width, height), (0, height)), dtype=np.float32)
        transform = cv2.getPerspectiveTransform(points, destination)
        crop = cv2.warpPerspective(
            image, transform, (width, height), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE
        )
        if crop.shape != (height, width, 3) or crop.dtype != np.uint8:
            raise OcrError("pdf_ocr_input_limit")
        # Carry the inverse projective mapping through crop and orientation changes.
        mapping = np.linalg.inv(transform)
        if height / width >= 1.5:
            crop = np.rot90(crop)
            mapping = mapping @ np.array(((0, -1, width), (1, 0, 0), (0, 0, 1)), dtype=np.float64)
        return crop, mapping

    def classify(self, crop):
        shape = (1, 3, 48, 192)
        tensor = self.normalized_crop(crop, shape)
        _check_tensor(tensor, shape)
        output = self.classifier.session(tensor)
        _probabilities(output, (1, 2))
        results = self.classifier.postprocess_op(output)
        if not isinstance(results, list) or len(results) != 1 or len(results[0]) != 2:
            raise OcrError()
        label, score = results[0]
        if label not in ("0", "180") or not math.isfinite(float(score)) or not 0 <= score <= 1:
            raise OcrError()
        rotated = label == "180" and score > 0.9
        return (cv2.rotate(crop, cv2.ROTATE_180) if rotated else crop), rotated

    def normalized_crop(self, crop, shape):
        if (
            not isinstance(crop, np.ndarray)
            or crop.ndim != 3
            or crop.shape[2] != 3
            or crop.dtype != np.uint8
            or not all(1 <= edge <= 2829 for edge in crop.shape[:2])
        ):
            raise OcrError("pdf_ocr_input_limit")
        _tensor_plan(shape)
        width = min(shape[3], math.ceil(shape[2] * crop.shape[1] / crop.shape[0]))
        # Check actual resize and normalization sizes before either allocation.
        _tensor_plan((1, 3, shape[2], width))
        resized = cv2.resize(crop, (width, shape[2]))
        if resized.shape != (shape[2], width, 3) or resized.dtype != np.uint8:
            raise OcrError("pdf_ocr_input_limit")
        _tensor_plan((1, 3, shape[2], width))
        normalized = resized.astype(np.float32)
        normalized *= np.float32(1 / 255)
        normalized -= np.float32(0.5)
        normalized /= np.float32(0.5)
        if (
            normalized.shape != resized.shape
            or normalized.dtype != np.float32
            or normalized.nbytes != 3 * shape[2] * width * 4
        ):
            raise OcrError("pdf_ocr_input_limit")
        _tensor_plan(shape)
        tensor = np.zeros(shape, dtype=np.float32)
        tensor[0, :, :, :width] = normalized.transpose(2, 0, 1)
        _check_tensor(tensor, shape)
        return tensor

    def recognize(self, crop, *, aligned=False):
        ratio = max(320 / 48, crop.shape[1] / crop.shape[0])
        shape = (1, 3, 48, int(48 * ratio))
        tensor = self.normalized_crop(crop, shape)
        _check_tensor(tensor, shape)
        output = self.recognizer.session(tensor)
        classes = len(self.recognizer.postprocess_op.character)
        if not isinstance(output, np.ndarray) or output.ndim != 3 or output.shape[0] != 1 or output.shape[1] < 1:
            raise OcrError()
        _probabilities(output, (1, output.shape[1], classes))
        results, _ = self.recognizer.postprocess_op(output, False)
        if not isinstance(results, list) or len(results) != 1 or len(results[0]) != 2:
            raise OcrError()
        text, score = results[0]
        if not isinstance(text, str) or not math.isfinite(float(score)) or not 0 <= score <= 1:
            raise OcrError()
        if not aligned:
            return text, float(score)
        # CTC activation columns are model-derived alignment, not pixel detections.
        indices = output[0].argmax(axis=1)
        selected = np.ones(len(indices), dtype=bool)
        selected[1:] = indices[1:] != indices[:-1]
        selected &= indices != 0
        positions = np.flatnonzero(selected)
        labels = [self.recognizer.postprocess_op.character[i] for i in indices[selected]]
        characters = []
        if "".join(labels) == text and all(len(label) == 1 for label in labels):
            resized_width = min(shape[3], math.ceil(48 * crop.shape[1] / crop.shape[0]))
            scale = shape[3] / resized_width / len(indices)
            for index, label in enumerate(labels):
                left = (positions[index - 1] + positions[index]) / 2 if index else max(0, positions[index] - 1)
                right = (
                    (positions[index] + positions[index + 1]) / 2 if index + 1 < len(labels) else positions[index] + 1
                )
                characters.append((label, max(0.0, float(left * scale)), min(1.0, float(right * scale))))
        return text, float(score), characters

    def __call__(self, image):
        try:
            results = []
            for points, polygon in self.detect(image):
                crop, mapping = self.crop(image, points)
                crop, rotated = self.classify(crop)
                if rotated:
                    mapping = mapping @ np.array(((-1, 0, crop.shape[1]), (0, -1, crop.shape[0]), (0, 0, 1)))
                text, score, alignment = self.recognize(crop, aligned=True)
                characters = []
                for label, left, right in alignment:
                    corners = np.array((
                        (left * crop.shape[1], 0, 1),
                        (right * crop.shape[1], 0, 1),
                        (right * crop.shape[1], crop.shape[0], 1),
                        (left * crop.shape[1], crop.shape[0], 1),
                    ))
                    mapped = corners @ mapping.T
                    mapped = mapped[:, :2] / mapped[:, 2:]
                    clipped = clip_polygon(mapped.tolist(), image.shape[1], image.shape[0])
                    if clipped:
                        characters.append((label, clipped))
                state = "empty" if not text.strip() else "low_score" if score < TEXT_SCORE else "recognized"
                results.append(OcrRegion(text, score, polygon, state, tuple(characters)))
            return tuple(results)
        except OcrError:
            raise
        except Exception:
            raise OcrError() from None
