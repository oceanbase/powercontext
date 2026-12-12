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


"""Time the retired Python analyzer and the installed native entry point."""

import argparse
import hashlib
import json
import re
import statistics
import sys
import time
import unicodedata
from pathlib import Path

import jieba

CRATE = Path(__file__).resolve().parents[1]
ROOT = CRATE.parents[2]

_HAN_RANGES = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f"
_LEXICAL_RUN = re.compile(rf"([{_HAN_RANGES}]+)|[^{_HAN_RANGES}]+")
_WORD = re.compile(r"\w+(?:['’]\w+)*")  # noqa: RUF001

jieba.default_logger.setLevel(40)
_TOKENIZER = jieba.Tokenizer()


def encode(word):
    if word.isascii() and word.isalnum() and 3 <= len(word) <= 80 and not word.startswith(("pcu", "pch")):
        return word
    raw = word.encode("utf-8")
    return "pcu" + raw.hex() if len(raw) <= 40 else "pch" + hashlib.sha256(raw).hexdigest()


def python_reference(value):
    """Retired pre-migration analyzer, retained only as the timing baseline."""

    normalized = unicodedata.normalize("NFC", value).casefold()
    words = []
    for run in _LEXICAL_RUN.finditer(normalized):
        if run[1] is not None:
            tokens = _TOKENIZER.tokenize(run[0], HMM=False)
        else:
            tokens = [(word[0], word.start(), word.end()) for word in _WORD.finditer(run[0])]
        words.extend(word for word, _start, _end in tokens)
    return " ".join(encode(word) for word in words)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "output/lexical-production/benchmark.json")
    args = parser.parse_args()
    from powercontext import _lexical
    from powercontext.builtin.artifacts.search import TEXT_ANALYZER_VERSION, analyze_text

    if analyze_text is not _lexical.analyze_text:
        message = "The timed entry point must be the native analyzer"
        raise AssertionError(message)
    if _lexical.__file__ is None:
        message = "Native module has no build identity"
        raise RuntimeError(message)

    metadata = json.loads((CRATE / "results/reference.json").read_text(encoding="utf-8"))
    groups = {
        locale: [
            (ROOT / path).read_text(encoding="utf-8")[:16000]
            for path in metadata["doc_paths"]
            if path.startswith(f"docs/{locale}/")
        ]
        for locale in ["zh", "en"]
    }
    groups["short_query_1000"] = ["PowerContext Server 地址是什么？"] * 1000  # noqa: RUF001 - actual query punctuation.
    rows = []
    for name, texts in groups.items():
        for text in texts:
            if python_reference(text) != analyze_text(text):
                message = "Do not time mismatching behavior"
                raise AssertionError(message)
        timings = {"python": [], "rust": []}
        for number in range(9):
            order = [("python", python_reference), ("rust", analyze_text)]
            for side, function in order[:: 1 if number % 2 else -1]:
                started = time.perf_counter()
                outputs = [function(text) for text in texts]
                timings[side].append((time.perf_counter() - started) * 1000)
                if not outputs:
                    message = "Empty benchmark"
                    raise AssertionError(message)
        medians = {side: statistics.median(values) for side, values in timings.items()}
        rows.append({
            "group": name,
            "inputs": len(texts),
            "characters": sum(map(len, texts)),
            "median_ms": medians,
            "speedup": medians["python"] / medians["rust"],
            "samples_ms": timings,
        })
    report = {
        "threads": 1,
        "build": "release",
        "rounds": 9,
        "bridge_included": True,
        "scope": "warm offline corpus, not HTTP/backend/host latency",
        "baseline": "retired Python analyzer with Jieba 0.42.1",
        "analyzer_version": TEXT_ANALYZER_VERSION,
        "unicode_version": _lexical.UNICODE_VERSION,
        "jieba": jieba.__version__,
        "native_sha256": hashlib.sha256(Path(_lexical.__file__).read_bytes()).hexdigest(),
        "python": sys.version,
        "results": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
