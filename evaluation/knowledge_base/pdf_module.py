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

"""Measure PDF module parsing and in-memory page recovery against fixed sources.

Run with ``uv run python -m evaluation.knowledge_base.pdf_module --scale scan``.
This harness never registers the adapter or writes checkpoints to a service.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import resource
import shutil
import subprocess
import sys
from contextlib import closing
from importlib.metadata import version
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "plugins" / "knowledge-base"))
from pc_knowledge_base.parser_contract import (  # noqa: E402
    PageCheckpoint,
    read_parsed_document,
    serialize_parsed_document,
)
from pc_knowledge_base.pdf import ADAPTER  # noqa: E402

from evaluation.knowledge_base.__main__ import score_parse  # noqa: E402
from evaluation.knowledge_base.fixtures import canonical_text_bytes, generate, manifest, sha256  # noqa: E402


def main() -> int:  # noqa: C901
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scale", choices=("native", "scan"))
    parser.add_argument("--pages", type=int, default=1000)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    files, expected = generate()
    frozen = json.loads((Path(__file__).with_name("manifest.json")).read_text())
    observed = manifest(files, expected)
    for key in ("dataset_sha256", "expected_sha256", "generator_sha256", "raster_assets_sha256"):
        if observed[key] != frozen[key]:
            raise ValueError("Frozen fixture identity changed")  # noqa: TRY003
    if sha256(canonical_text_bytes(Path(__file__).with_name("__main__.py"))) != frozen["scorer_sha256"]:
        raise ValueError("Frozen scorer identity changed")  # noqa: TRY003
    source = files["drainage.pdf"]
    if args.scale:
        import pypdfium2 as pdfium

        if not 1 <= args.pages <= 1000:
            parser.error("--pages must be 1..1000")
        page_index = 0 if args.scale == "native" else 1
        with closing(pdfium.PdfDocument(source)) as reader, closing(pdfium.PdfDocument.new()) as writer:
            writer.import_pages(reader, [page_index] * args.pages)
            buffer = io.BytesIO()
            writer.save(buffer)
            source = buffer.getvalue()
    started = perf_counter()
    fresh = ADAPTER.parse_document(source)
    if args.scale:
        label = expected["drainage.pdf"]["blocks"][0 if args.scale == "native" else 1]["text"]
        if (
            len(fresh.blocks) != args.pages
            or any(block.text != label for block in fresh.blocks)
            or fresh.coverage.covered != args.pages
        ):
            raise ValueError("Scale fixture text or coverage differs")  # noqa: TRY003
    encoded = serialize_parsed_document(fresh)
    if read_parsed_document(encoded) != fresh:
        raise ValueError("PDF round-trip differs")  # noqa: TRY003
    parse_seconds = perf_counter() - started
    started = perf_counter()
    session = ADAPTER.open_session(source)
    try:
        count = session.preflight().pages
        if count is None:
            raise ValueError("Unknown PDF page count")  # noqa: TRY003
        checkpoints = tuple(PageCheckpoint.from_page(session.parse_page(i)) for i in range(0, count, 2))
        # Model the actual JSON boundary; no disk persistence/atomicity claim.
        restored = tuple(PageCheckpoint.model_validate_json(c.model_dump_json()) for c in checkpoints)
    finally:
        session.close()
    session = ADAPTER.open_session(source, restored_pages=restored)
    try:
        resumed = session.finalize(session.parse_page(i) for i in range(count))
        if serialize_parsed_document(resumed) != encoded:
            raise ValueError("Recovered PDF differs")  # noqa: TRY003
    finally:
        session.close()
    recovery_seconds = perf_counter() - started
    if not args.scale and not score_parse({"drainage.pdf": fresh}, expected):
        raise ValueError("Frozen PDF score failed")  # noqa: TRY003
    git_executable = shutil.which("git")
    if git_executable is None:
        raise RuntimeError("Git required for measurement identity")  # noqa: TRY003
    peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    report = {
        "status": "PASS",
        "case": args.scale or "frozen-pdf",
        "pages": count,
        "source_sha256": hashlib.sha256(source).hexdigest(),
        "input_bytes": len(source),
        "output_bytes": len(encoded),
        "output_sha256": hashlib.sha256(encoded).hexdigest(),
        "profile": fresh.profile.model_dump(mode="json"),
        "parse_seconds": parse_seconds,
        "recovery_seconds": recovery_seconds,
        "checkpoint_pages": len(restored),
        "peak_rss_bytes": peak_rss if sys.platform == "darwin" else peak_rss * 1024,
        "runtime": {name: version(name) for name in ("pypdfium2", "rapidocr", "onnxruntime", "numpy")},
        "python": sys.version,
        "code_sha": subprocess.check_output([git_executable, "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),  # noqa: S603
    }
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.report:
        args.report.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
