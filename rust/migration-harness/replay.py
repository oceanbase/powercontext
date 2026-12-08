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

"""Replay recorded observations against a candidate (native or alternative) implementation.

The comparison walks the recorded expectation, so every recorded value is compared: a missing case or
a missing selector is a failure, not a silent skip. Paths are reported so a mismatch points at the
exact observed field (``cases[7].observations.analyze_text.value.$v``).

Exit codes: ``0`` all compared and identical, ``1`` at least one mismatch, ``2`` nothing comparable
(empty corpus / empty selection), which must never be reported as a pass.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:  # allow `python rust/migration-harness/replay.py`
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import recorder
from codec import SCHEMA_ID, MalformedRecord, canonical_value, decode_value, read_records


class NothingComparable(ValueError):
    """The recording or selection cannot produce any observation comparisons."""


def _module_location(module_file: Path) -> str:
    try:
        return module_file.relative_to(recorder.REPO_ROOT).as_posix()
    except ValueError:
        return module_file.name


def _callable_identity(function: Any) -> dict[str, Any]:
    """Identify the defining module and code object behind one executed callable."""

    module_name = getattr(function, "__module__", None)
    if not isinstance(module_name, str) or not module_name:
        message = f"selector {getattr(function, '__qualname__', function)!r} has no module identity"
        raise RuntimeError(message)

    # Python functions carry their defining globals. Using sys.modules[__module__] instead could
    # attribute a stale reference function to a replacement module installed under the same name.
    function_globals = getattr(function, "__globals__", None)
    if isinstance(function_globals, dict):
        defining_module = function_globals.get("__name__")
        if defining_module != module_name:
            message = f"selector {getattr(function, '__qualname__', function)!r} has inconsistent module identity"
            raise RuntimeError(message)
        module_file = function_globals.get("__file__")
        loader = function_globals.get("__loader__")
    else:
        module = sys.modules.get(module_name)
        if module is None:
            module = importlib.import_module(module_name)
        module_file = getattr(module, "__file__", None)
        loader = getattr(module, "__loader__", None)

    code_file = getattr(getattr(function, "__code__", None), "co_filename", None)
    raw_file = code_file or module_file
    if not raw_file:
        message = f"selector {getattr(function, '__qualname__', function)!r} has no source or extension identity"
        raise RuntimeError(message)
    source_file = Path(raw_file).resolve()
    return {
        "module": module_name,
        "qualname": getattr(function, "__qualname__", type(function).__qualname__),
        "location": _module_location(source_file),
        "suffix": source_file.suffix,
        "native": source_file.suffix in recorder.NATIVE_SUFFIXES,
        "loader": type(loader).__name__ if loader is not None else None,
    }


def candidate_callables(selectors: list[str]) -> dict[str, Any]:
    """Resolve the selected callables from the live candidate, never a stale reference cache."""

    search = importlib.import_module(recorder.REFERENCE_MODULE)
    callables: dict[str, Any] = {}
    for selector in selectors:
        function = getattr(search, selector, None)
        if function is None:
            message = f"candidate does not provide a callable selector {selector!r}; refusing to fall back"
            raise RuntimeError(message)
        if not callable(function):
            message = f"candidate selector {selector!r} is not callable"
            raise TypeError(message)
        callables[selector] = function
    return callables


def candidate_identity(callables: dict[str, Any]) -> dict[str, Any]:
    """Report the exact callables selected for execution and reject mixed implementation paths."""

    identities = {selector: _callable_identity(function) for selector, function in callables.items()}
    locations = {row["location"] for row in identities.values()}
    modules = {row["module"] for row in identities.values()}
    loaders = {row["loader"] for row in identities.values()}
    if len(locations) != 1 or len(modules) != 1 or len(loaders) != 1:
        message = f"selected callables have mixed implementation identities: {identities}"
        raise RuntimeError(message)
    primary = next(iter(identities.values()))
    return {
        "module": primary["module"],
        "location": primary["location"],
        "suffix": primary["suffix"],
        "native": primary["native"],
        "loader": primary["loader"],
        "callables": identities,
    }


class Comparison:
    """Accumulate per-case comparison outcomes with explicit path reporting."""

    def __init__(self) -> None:
        self.compared = 0
        self.matched = 0
        self.mismatched: list[dict[str, Any]] = []
        self.uncompared: list[dict[str, Any]] = []

    def compare(self, path: str, expected: Any, actual: Any) -> None:
        self.compared += 1
        expected_json = json.dumps(expected, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        actual_json = json.dumps(actual, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        if expected_json == actual_json:
            self.matched += 1
            return
        self.mismatched.append({"path": path, "expected": expected, "actual": actual})

    def skip(self, path: str, reason: str) -> None:
        self.uncompared.append({"path": path, "reason": reason})

    def summary(self) -> dict[str, Any]:
        return {
            "compared": self.compared,
            "matched": self.matched,
            "mismatched": len(self.mismatched),
            "uncompared": len(self.uncompared),
            "mismatch_paths": [row["path"] for row in self.mismatched],
        }


def load_manifest(path: Path) -> dict[str, Any]:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        message = "manifest root must be an object"
        raise TypeError(message)
    if manifest.get("schema") != SCHEMA_ID:
        message = f"manifest schema must be {SCHEMA_ID!r}"
        raise ValueError(message)
    return manifest


def _required_section(manifest: dict[str, Any], name: str) -> dict[str, Any]:
    section = manifest.get(name)
    if not isinstance(section, dict):
        message = f"manifest {name} must be a complete object"
        raise TypeError(message)
    return section


def _required_value(section: dict[str, Any], key: str, label: str, expected_type: type[Any] = str) -> Any:
    if key not in section:
        message = f"manifest is missing {label}.{key}"
        raise ValueError(message)
    value = section[key]
    if expected_type is int and isinstance(value, bool):
        message = f"manifest {label}.{key} must be an integer, not a boolean"
        raise ValueError(message)
    if not isinstance(value, expected_type):
        message = f"manifest {label}.{key} has the wrong type"
        raise TypeError(message)
    return value


_MANIFEST_FIELDS = frozenset({
    "schema",
    "record",
    "native_loaded",
    "records",
    "selectors",
    "corpus",
    "python",
    "source",
    "reference_module",
    "dependencies",
})


def _reject_unknown_fields(document: dict[str, Any], allowed: set[str] | frozenset[str], label: str) -> None:
    unknown = sorted(set(document) - set(allowed))
    if unknown:
        message = f"manifest {label} contains unknown or in-memory fields: {unknown}"
        raise ValueError(message)


def _validate_dependencies(manifest: dict[str, Any]) -> None:
    dependencies = _required_section(manifest, "dependencies")
    _reject_unknown_fields(dependencies, {"jieba", "pydantic", "jsonschema", "rfc8785"}, "dependencies")
    for name in ("jieba", "pydantic", "jsonschema", "rfc8785"):
        dependency = dependencies.get(name)
        if not isinstance(dependency, dict):
            message = f"manifest dependencies.{name} must be a complete object"
            raise TypeError(message)
        present = dependency.get("present")
        if not isinstance(present, bool):
            message = f"manifest dependencies.{name}.present must be a boolean"
            raise TypeError(message)
        allowed = {"present", "version", "name", "sha256"}
        if name == "jieba":
            allowed.add("dictionary")
        if present:
            _reject_unknown_fields(dependency, allowed, f"dependencies.{name}")
            for field in ("version", "name", "sha256"):
                _required_value(dependency, field, f"dependencies.{name}")
        else:
            _reject_unknown_fields(dependency, {"present"}, f"dependencies.{name}")
        if name != "jieba" or not present or "dictionary" not in dependency:
            continue
        dictionary = dependency.get("dictionary")
        if not isinstance(dictionary, dict):
            message = "manifest dependencies.jieba.dictionary must be a complete object"
            raise TypeError(message)
        _reject_unknown_fields(dictionary, {"path", "sha256", "bytes"}, "dependencies.jieba.dictionary")
        _required_value(dictionary, "path", "dependencies.jieba.dictionary")
        _required_value(dictionary, "sha256", "dependencies.jieba.dictionary")
        _required_value(dictionary, "bytes", "dependencies.jieba.dictionary", int)


def _validate_manifest(manifest: dict[str, Any]) -> None:
    """Require every provenance section needed to identify the recording as a whole."""

    # `_records` exists only while recorder.record() builds the in-memory document. It is not part
    # of the on-disk manifest or its digest; accepting it here would leave an unauthenticated field.
    _reject_unknown_fields(manifest, _MANIFEST_FIELDS, "root")
    if manifest.get("record") != "manifest":
        message = "manifest record must be 'manifest'"
        raise ValueError(message)
    if manifest.get("native_loaded") is not False:
        message = "reference manifest must explicitly record native_loaded=false"
        raise ValueError(message)
    _required_value(manifest, "records", "manifest", int)
    selectors = manifest.get("selectors")
    if (
        not isinstance(selectors, list)
        or not selectors
        or not all(isinstance(selector, str) and selector for selector in selectors)
        or len(set(selectors)) != len(selectors)
    ):
        message = "manifest selectors must be a non-empty array of unique strings"
        raise ValueError(message)
    recorder.validate_selection(selectors)

    corpus = _required_section(manifest, "corpus")
    _reject_unknown_fields(corpus, {"path", "sha256", "bytes", "cases"}, "corpus")
    _required_value(corpus, "path", "corpus")
    _required_value(corpus, "sha256", "corpus")
    _required_value(corpus, "bytes", "corpus", int)
    _required_value(corpus, "cases", "corpus", int)

    python = _required_section(manifest, "python")
    _reject_unknown_fields(python, {"version", "implementation", "unicode", "platform"}, "python")
    for field in ("version", "implementation", "unicode", "platform"):
        _required_value(python, field, "python")

    source = _required_section(manifest, "source")
    _reject_unknown_fields(source, {"package", "checkout", "source_sha256", "python_files"}, "source")
    _required_value(source, "package", "source")
    _required_value(source, "checkout", "source")
    _required_value(source, "source_sha256", "source")
    _required_value(source, "python_files", "source", int)

    reference_module = _required_section(manifest, "reference_module")
    _reject_unknown_fields(reference_module, {"module", "relative_path", "file"}, "reference_module")
    for field in ("module", "relative_path", "file"):
        _required_value(reference_module, field, "reference_module")

    _validate_dependencies(manifest)


def validate_observation(observation: Any) -> dict[str, Any]:
    """Validate one returned/raised observation and canonicalise all tagged payloads."""

    if not isinstance(observation, dict):
        message = "observation must be an object"
        raise MalformedRecord(message)
    outcome = observation.get("outcome")
    if outcome == "returned":
        if set(observation) != {"outcome", "value"}:
            message = "returned observation must contain exactly outcome and value"
            raise MalformedRecord(message)
        return {"outcome": "returned", "value": canonical_value(observation["value"])}
    if outcome == "raised":
        if set(observation) != {"outcome", "exception"}:
            message = "raised observation must contain exactly outcome and exception"
            raise MalformedRecord(message)
        exception = observation["exception"]
        if not isinstance(exception, dict) or exception.get("$t") != "exception":
            message = "raised observation exception must use the exception tag"
            raise MalformedRecord(message)
        return {"outcome": "raised", "exception": canonical_value(exception)}
    message = f"unknown observation outcome: {outcome!r}"
    raise MalformedRecord(message)


def _verify_record_id(record: dict[str, Any], identifiers: set[str]) -> str:
    case_id = record.get("id")
    if not isinstance(case_id, str) or not case_id:
        message = "every record needs a non-empty string case id"
        raise ValueError(message)
    if case_id in identifiers:
        message = "recording contains duplicate case ids"
        raise ValueError(message)
    identifiers.add(case_id)
    return case_id


def _verify_record_reference(record: dict[str, Any], case_id: str, expected_reference: dict[str, str]) -> None:
    fingerprint = record.get("reference")
    if not isinstance(fingerprint, dict):
        message = f"record {case_id!r} has no reference fingerprint"
        raise TypeError(message)
    if set(fingerprint) != set(expected_reference):
        message = f"record {case_id!r} reference fields are incomplete or unknown"
        raise ValueError(message)
    for field, expected in expected_reference.items():
        if fingerprint[field] != expected:
            message = (
                f"record {case_id!r} reference {field} is {fingerprint[field]!r} but the manifest says {expected!r}"
            )
            raise ValueError(message)


def _canonicalize_record_input(record: dict[str, Any], case_id: str) -> None:
    input_document = record.get("input")
    if not isinstance(input_document, dict) or input_document.get("$t") != "str":
        message = f"record {case_id!r} input must be a tagged string"
        raise MalformedRecord(message)
    record["input"] = canonical_value(input_document)


def _canonicalize_record_observations(record: dict[str, Any], case_id: str, selectors: list[str]) -> None:
    observations = record.get("observations")
    if not isinstance(observations, dict):
        message = f"record {case_id!r} observations must be an object"
        raise MalformedRecord(message)
    unknown = sorted(set(observations) - set(selectors))
    if unknown:
        message = f"record {case_id!r} has observations outside the recorded selection: {unknown}"
        raise MalformedRecord(message)
    for selector, observation in observations.items():
        observations[selector] = validate_observation(observation)


def verify_recording(records: list[dict[str, Any]], manifest: dict[str, Any]) -> None:
    """Bind every record to the complete manifest and validate all expectations before execution.

    Count and interpreter/source fields alone cannot distinguish corpora or dependency sets with
    the same shape. Each record therefore carries corpus, dependency and whole-manifest digests.
    All inputs and observations are decoded through the closed codec before any candidate call.
    """

    _validate_manifest(manifest)
    expected_reference = recorder.reference_fingerprint(manifest)
    expected_count = manifest["records"]
    expected_cases = manifest["corpus"]["cases"]
    if expected_count != len(records):
        message = f"recording has {len(records)} records but the manifest declares {expected_count}"
        raise ValueError(message)
    if expected_cases != len(records):
        message = f"recording has {len(records)} records but the manifest corpus declares {expected_cases}"
        raise ValueError(message)

    identifiers: set[str] = set()
    for record in records:
        case_id = _verify_record_id(record, identifiers)
        if record.get("record") != "case":
            message = f"record {case_id!r} must have record='case'"
            raise ValueError(message)
        if record.get("selectors") != manifest["selectors"]:
            message = f"record {case_id!r} selectors do not match the manifest"
            raise ValueError(message)
        _verify_record_reference(record, case_id, expected_reference)
        _canonicalize_record_input(record, case_id)
        _canonicalize_record_observations(record, case_id, manifest["selectors"])


def replay(
    records_path: Path,
    manifest_path: Path,
    selectors: list[str],
    limit: int | None = None,
) -> dict[str, Any]:
    manifest = load_manifest(manifest_path)
    records = read_records(records_path)
    if not records:
        message = "no recorded cases are available for comparison"
        raise NothingComparable(message)
    if not selectors:
        message = "the selector set must be non-empty"
        raise NothingComparable(message)
    recorder.validate_selection(selectors)
    if limit is not None and limit < len(selectors):
        message = f"limit {limit} is below the selection size {len(selectors)}; refusing to truncate"
        raise ValueError(message)
    verify_recording(records, manifest)

    # Resolve after validation but before any execution. In particular, do not use the reference
    # functions cached by recorder.SELECTORS: import substitution may have replaced the module.
    callables = candidate_callables(selectors)
    candidate = candidate_identity(callables)
    comparison = Comparison()
    executed = 0
    for index, record in enumerate(records):
        text = decode_value(record["input"])
        for selector in selectors:
            path = f"cases[{index}].observations.{selector}"
            if selector not in record["observations"]:
                comparison.skip(path, "selector was not recorded for this case")
                continue
            executed += 1
            actual = validate_observation(recorder.observe(callables[selector], text))
            comparison.compare(path, record["observations"][selector], actual)

    summary = comparison.summary()
    # A selected observation that was never compared is missing coverage, not a pass: an explicitly
    # requested migration operation must be exercised on every recorded case.
    complete = summary["mismatched"] == 0 and summary["uncompared"] == 0 and summary["compared"] > 0
    status = "PASS" if complete else "FAIL"
    if summary["compared"] == 0:
        status = "FAIL"
        summary["reason"] = "no observation was compared"
    elif summary["uncompared"]:
        status = "FAIL"
        summary["reason"] = "a selected observation was not recorded for every case"
    return {
        "schema": SCHEMA_ID,
        "record": "replay",
        "status": status,
        "reference": {
            "python": manifest["python"]["version"],
            "unicode": manifest["python"]["unicode"],
            "source_sha256": manifest["source"]["source_sha256"],
            "corpus_sha256": manifest["corpus"]["sha256"],
        },
        "candidate": candidate,
        "selectors": selectors,
        "cases": len(records),
        "executed_calls": executed,
        "summary": summary,
        "mismatches": comparison.mismatched[:50],
        "uncompared": comparison.uncompared[:50],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay reference observations against a candidate.")
    parser.add_argument("--records", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--selector", action="append", default=[])
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--limit", type=int, default=None)
    arguments = parser.parse_args()

    selectors = arguments.selector or sorted(recorder.SELECTOR_NAMES)
    try:
        result = replay(arguments.records, arguments.manifest, selectors, arguments.limit)
    except NothingComparable as error:
        print(f"NO_COMPARABLE: {error}")
        raise SystemExit(2) from None
    if arguments.output is not None:
        arguments.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary = result["summary"]
    print(
        f"{result['status']}: compared={summary['compared']} matched={summary['matched']} "
        f"mismatched={summary['mismatched']} uncompared={summary['uncompared']} "
        f"calls={result['executed_calls']}"
    )
    for row in result["mismatches"]:
        print(f"  mismatch at {row['path']}")
    if result["status"] != "PASS":
        raise SystemExit(2 if result["summary"]["compared"] == 0 else 1)


if __name__ == "__main__":
    main()
