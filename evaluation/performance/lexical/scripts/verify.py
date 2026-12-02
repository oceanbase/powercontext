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


"""Compare the installed native analyzer with the recorded Python corpus."""

import argparse
import hashlib
import importlib.machinery
import inspect
import json
import sys
from pathlib import Path

EVALUATION = Path(__file__).resolve().parents[1]

# Fixed 2026-11-20 recording made from the retired Python analyzer. Inputs that
# are awkward to keep in the corpus are pinned here with the same oracle.
EDGE_CASES = [
    ("a\ud800b", "pcu61 pcu62"),
    ("中文\udfff文本", "pcue4b8ade69687 pcue69687e69cac"),
    ("\ud800\udc00", ""),
    ("a\ud800\u0301b", "pcu61 pcu62"),
    ("a\U0001e4ec\u0300", "pcuc3a0"),
    ("a\U0001e5ee\u0300", "pcu61"),
    ("\u1c89\u1c8a", "pcue1b28ae1b28a"),
    ("ǰ", "pcu6a"),
    ("丁丁丁㐀丁丁丁", "pcue4b881e4b881 pcue4b881 pcue39080 pcue4b881e4b881 pcue4b881"),
    ("丁丁丁\u4dbf丁丁丁", "pcue4b881e4b881 pcue4b881 pcue4b6bf pcue4b881e4b881 pcue4b881"),
    ("丁丁丁\u9fd6丁丁丁", "pcue4b881e4b881 pcue4b881 pcue9bf96 pcue4b881e4b881 pcue4b881"),
    ("丁丁丁\u9fff丁丁丁", "pcue4b881e4b881 pcue4b881 pcue9bfbf pcue4b881e4b881 pcue4b881"),
    ("丁丁丁\uf900丁丁丁", "pcue4b881 pcue4b881e4b881 pcue8b188 pcue4b881e4b881 pcue4b881"),
    ("丁丁丁\U00020000丁丁丁", "pcue4b881e4b881 pcue4b881 pcuf0a08080 pcue4b881e4b881 pcue4b881"),
    ("丁丁丁\U0002fa1f丁丁丁", "pcue4b881e4b881 pcue4b881 pcuf0afa89f pcue4b881e4b881 pcue4b881"),
]

SPAN_CASES = [
    (
        "ABC ab",
        [("abc", 0, 3), ("ab", 4, 6)],
        ("abc ab", ((0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 6))),
    ),
    (
        "日本語のテキスト",
        [("日本", 0, 2), ("語", 2, 3), ("のテキスト", 3, 8)],
        ("日本語のテキスト", tuple((index, index + 1) for index in range(8))),
    ),
    ("\u1100\u1161\u11a8", [("각", 0, 1)], ("각", ((0, 3),))),
    ("a\U0001e4ec\u0300", [("à", 0, 1)], ("à\U0001e4ec", ((0, 3), (0, 3)))),
    ("a\ud800b", [("a", 0, 1), ("b", 2, 3)], ("a?b", ((0, 1), (1, 2), (2, 3)))),
]


def recorded_cases():
    text = (EVALUATION / "cases.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(line) for line in text.split("\n") if line]
    return [row for row in rows if row["fn"] == "analyze_text"]


def differs(actual, expected):
    return actual != expected


def native_extension(analyze_text, module):
    if not inspect.isbuiltin(analyze_text) or analyze_text is not module.analyze_text:
        message = "Default analyzer must be the native function"
        raise AssertionError(message)
    path = Path(module.__file__).resolve()
    if not any(str(path).endswith(suffix) for suffix in importlib.machinery.EXTENSION_SUFFIXES):
        message = "Analyzer module must be a native extension"
        raise AssertionError(message)
    if differs(analyze_text("ABC ab ABC"), "abc pcu6162 abc"):
        message = "Negative control did not detect a changed result"
        raise AssertionError(message)
    return path


def text_mismatches(analyze_text, rows):
    return [
        {
            "index": index,
            "codepoints": list(map(ord, row["args"][0])),
            "actual": analyze_text(row["args"][0]),
            "expected": row["ok"],
        }
        for index, row in enumerate(rows)
        if differs(analyze_text(row["args"][0]), row["ok"])
    ]


def edge_mismatches(analyze_text):
    return [
        {
            "codepoints": list(map(ord, value)),
            "actual": analyze_text(value),
            "expected": expected,
        }
        for value, expected in EDGE_CASES
        if differs(analyze_text(value), expected)
    ]


def span_mismatches(analyze_terms, normalize_with_spans):
    mismatches = []
    for value, terms, (normalized, spans) in SPAN_CASES:
        actual_terms = [list(item) for item in analyze_terms(value)]
        expected_terms = [list(item) for item in terms]
        actual_normalized = normalize_with_spans(value)
        if differs(actual_terms, expected_terms) or differs(
            (actual_normalized[0], tuple(actual_normalized[1])),
            (normalized, spans),
        ):
            mismatches.append({
                "codepoints": list(map(ord, value)),
                "terms": actual_terms,
                "expected_terms": expected_terms,
                "normalization": actual_normalized[0],
                "expected_normalization": normalized,
            })
    return mismatches


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    from powercontext import _lexical
    from powercontext.builtin.artifacts.search import (
        TEXT_ANALYZER_VERSION,
        analyze_terms,
        analyze_text,
        normalize_with_spans,
    )

    path = native_extension(analyze_text, _lexical)
    rows = recorded_cases()
    corpus_errors = text_mismatches(analyze_text, rows)
    edge_errors = edge_mismatches(analyze_text)
    span_errors = span_mismatches(analyze_terms, normalize_with_spans)
    for value in [None, True, 1, 1.5, [], {}, b"x"]:
        try:
            analyze_text(value)  # ty: ignore[invalid-argument-type]
        except TypeError:
            pass
        else:
            message = "Native analyzer accepted a non-string"
            raise AssertionError(message)

    corpus = EVALUATION / "cases.jsonl"
    report = {
        "python": sys.version,
        "unicode": _lexical.UNICODE_VERSION,
        "analyzer_version": TEXT_ANALYZER_VERSION,
        "native": str(path),
        "native_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "corpus_sha256": hashlib.sha256(corpus.read_bytes()).hexdigest(),
        "default_is_native": True,
        "corpus_cases": len(rows),
        "edge_cases": len(EDGE_CASES),
        "span_cases": len(SPAN_CASES),
        "mismatches": corpus_errors,
        "edge_mismatches": edge_errors,
        "span_mismatches": span_errors,
        "non_string_type_errors": 7,
    }
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=True, indent=2))
    if corpus_errors or edge_errors or span_errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
