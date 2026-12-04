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

"""Capture the original KB case or full suite, with an optional parent-scroll comparison."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/e2e/test_knowledge_base_dashboard.py"
CASE_FILE = ROOT / "tests/e2e/test_knowledge_base_dashboard_batch.py"
CASE = (
    "tests/e2e/test_knowledge_base_dashboard_batch.py::"
    "test_dashboard_batch_reprocess_requires_explicit_edit_replacement_and_current_revision"
)
SOURCE_MERGE = "fc7c0ee5cab83a47fbdb651d52f42a76e3626209"
FIXTURE_SHA256 = "c1292285bc7eb9ade9b737aa85dbf42ba04c85496fe8e5aad99d6afa1e6ab51a"
CASE_SHA256 = "6c34d1c5d69002b63808a6e93ae7250e11d41b7d5a92cd399764ff47c07ab58b"
CHECK_DELAYS = {"delay-150ms": 150, "delay-250ms": 250, "delay-350ms": 350}
MODES = ("baseline", "parent-auto-scroll", *CHECK_DELAYS)


def test_arguments(full_suite: bool) -> list[str]:
    if full_suite:
        return [
            "tests/knowledge_base",
            *(
                path.relative_to(ROOT).as_posix()
                for path in sorted((ROOT / "tests/e2e").glob("test_knowledge_base*.py"))
            ),
            "tests/e2e/test_plugin_pages.py",
        ]
    return [CASE]


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


def save_report(output: Path, report: dict[str, object]) -> None:
    (output / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def instrument_fixture(original: bytes) -> bytes:
    source = original.decode("utf-8")
    before = "            page = await context.new_page()\n"
    after = """            await context.add_init_script(
                script=Path(os.environ["PC_KB_CLICK_SCRIPT"]).read_text(encoding="utf-8").replace(
                    '"__PC_KB_CLICK_MODE__"', '"' + os.environ["PC_KB_CLICK_MODE"] + '"'
                )
            )
            page = await context.new_page()
            diagnostic_events = tmp_path / "events.jsonl"
            diagnostic_events.write_text("", encoding="utf-8")

            def record_diagnostic(message):
                prefix = "PC_KB_CLICK_EVENT "
                if message.text.startswith(prefix):
                    with diagnostic_events.open("a", encoding="utf-8") as stream:
                        stream.write(message.text[len(prefix):] + "\\n")

            page.on("console", record_diagnostic)
"""
    trace_before = "                await context.tracing.stop()\n"
    trace_after = '                await context.tracing.stop(path=tmp_path / "trace.zip")\n'
    if source.count(before) != 1 or source.count(trace_before) != 1:
        message = "The pinned dashboard fixture does not match the diagnostic insertion points."
        raise RuntimeError(message)
    patched = source.replace(before, after).replace(trace_before, trace_after)
    compile(patched, str(FIXTURE), "exec")
    return patched.encode("utf-8")


def instrument_case(original: bytes, mode: str) -> bytes:
    """Target the failed check's start relative to the third modal-open completion."""
    delay = CHECK_DELAYS.get(mode)
    if delay is None:
        return original
    source = original.decode("utf-8")
    opening = '            await frame.get_by_role("button", name="批量重新解析", exact=True).click()\n'
    assertion = (
        '            await expect(dialog.get_by_role("checkbox", name="允许覆盖所选文档的人工修改"))'
        ".not_to_be_checked()\n"
    )
    before = opening + assertion
    if source.count(before) != 1:
        message = "The original target-check insertion point is ambiguous."
        raise RuntimeError(message)
    intervention = (
        opening
        + '            diagnostic_open_completed = __import__("time").perf_counter()\n'
        + assertion
        + '            diagnostic_elapsed_ms = (__import__("time").perf_counter() - diagnostic_open_completed) * 1000\n'
        + f"            await page.wait_for_timeout(max(0, {delay} - diagnostic_elapsed_ms))\n"
    )
    patched = source.replace(before, intervention)
    compile(patched, str(CASE_FILE), "exec")
    return patched.encode("utf-8")


def junit_counts(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {"status": "missing"}
    try:
        cases = list(ElementTree.parse(path).getroot().iter("testcase"))  # noqa: S314 - This run's own pytest output.
    except ElementTree.ParseError as error:
        return {"status": "invalid", "error": str(error)}
    skipped_cases = [
        {
            "name": case.get("name", ""),
            "classname": case.get("classname", ""),
            "reason": skip.get("message") or skip.text or "",
            "details": skip.text or "",
        }
        for case in cases
        if (skip := case.find("skipped")) is not None
    ]
    skipped = len(skipped_cases)
    failures = sum(case.find("failure") is not None for case in cases)
    errors = sum(case.find("error") is not None for case in cases)
    return {
        "status": "parsed",
        "total": len(cases),
        "passed": len(cases) - skipped - failures - errors,
        "skipped": skipped,
        "skipped_cases": skipped_cases,
        "failures": failures,
        "errors": errors,
    }


def run_attempt(output: Path, mode: str, repetition: int, *, full_suite: bool = False) -> dict[str, object]:
    directory = output / f"{repetition:02d}-{mode}"
    directory.mkdir()
    junit = directory / "junit.xml"
    command = [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "-q",
        "-ra",
        "-s",
        "--basetemp",
        str(directory / "pytest"),
        "--junitxml",
        str(junit),
        *test_arguments(full_suite),
    ]
    environment = {
        **os.environ,
        "PYTHONUNBUFFERED": "1",
        "PC_KB_CLICK_SCRIPT": str(Path(__file__).with_name("kb_click_events.js")),
        "PC_KB_CLICK_MODE": mode,
    }
    started = timestamp()
    clock = time.monotonic()
    print(f"[{started}] START repetition={repetition} mode={mode}", flush=True)
    with (directory / "pytest.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(  # noqa: S603 - Fixed test command; output paths are separate argv entries.
            command,
            cwd=ROOT,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        try:
            assert process.stdout is not None  # noqa: S101 - stdout=PIPE guarantees this handle.
            for line in process.stdout:
                log.write(line)
                log.flush()
                print(line, end="", flush=True)
            code = process.wait()
        except BaseException:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
            raise
    counts = junit_counts(junit)
    passed = counts.get("passed")
    expected_coverage = (
        isinstance(passed, int) and passed > 0 if full_suite else counts.get("total") == 1 and passed == 1
    )
    test_passed = code == 0 and expected_coverage and counts.get("failures") == 0 and counts.get("errors") == 0
    evidence = {
        name: [str(path.relative_to(output)) for path in sorted(directory.rglob(name))]
        for name in ("events.jsonl", "trace.zip", "dashboard.png")
    }
    event_paths = [output / path for path in evidence["events.jsonl"]]
    diagnostics_complete = bool(event_paths) and all(
        path.stat().st_size > 0
        and path.with_name("trace.zip").is_file()
        and path.with_name("trace.zip").stat().st_size > 0
        for path in event_paths
    )
    result = {
        "mode": mode,
        "artificial_target_ms_after_third_open": CHECK_DELAYS.get(mode),
        "repetition": repetition,
        "started_at": started,
        "completed_at": timestamp(),
        "duration_seconds": time.monotonic() - clock,
        "exit_code": code,
        "test_status": "passed" if test_passed else "failed_or_incomplete",
        "diagnostics_complete": diagnostics_complete,
        "status": "passed" if test_passed and diagnostics_complete else "failed_or_incomplete",
        "command": command,
        "junit": counts,
        "log": str((directory / "pytest.log").relative_to(output)),
        "evidence": evidence,
    }
    print(f"[{timestamp()}] END repetition={repetition} mode={mode} exit={code} counts={counts}", flush=True)
    return result


def restore_source(path: Path, original: bytes, patched: bytes, output: Path) -> str | None:
    current = path.read_bytes()
    if current == patched:
        path.write_bytes(original)
    elif current != original:
        (output / f"original-{path.name}").write_bytes(original)
        return f"{path.name} changed during the run; original retained without overwriting new edits."
    return None


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=6)
    parser.add_argument("--modes", nargs="+", choices=MODES, default=["baseline", "parent-auto-scroll"])
    parser.add_argument("--full-suite", action="store_true", help="Run the original knowledge-base job's full test set")
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("--repetitions must be positive")
    if args.full_suite and any(mode in CHECK_DELAYS for mode in args.modes):
        parser.error("Artificial timing interventions are scoped to the single target case")
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    if any(args.output.iterdir()):
        parser.error("--output must be empty; existing diagnostic evidence is never overwritten")
    return args


def main() -> int:
    args = parse_arguments()
    modes = list(dict.fromkeys(args.modes))
    output = args.output
    original = FIXTURE.read_bytes()
    original_case = CASE_FILE.read_bytes()
    source_hashes = {
        str(FIXTURE.relative_to(ROOT)): hashlib.sha256(original).hexdigest(),
        str(CASE_FILE.relative_to(ROOT)): hashlib.sha256(original_case).hexdigest(),
    }
    if list(source_hashes.values()) != [FIXTURE_SHA256, CASE_SHA256]:
        message = "The fixture or case differs from the pinned failed merge; refusing to change it."
        raise RuntimeError(message)
    patched = instrument_fixture(original)
    report = {
        "started_at": timestamp(),
        "status": "running",
        "source_merge": SOURCE_MERGE,
        "diagnostic_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"],  # noqa: S607 - Use the same Git as the CI checkout.
            cwd=ROOT,
            text=True,
        ).strip(),
        "source_sha256": source_hashes,
        "instrumented_fixture_sha256": hashlib.sha256(patched).hexdigest(),
        "case": CASE,
        "full_suite": args.full_suite,
        "test_arguments": test_arguments(args.full_suite),
        "repetitions_per_mode": args.repetitions,
        "modes": modes,
        "fixture_restored": False,
        "case_restored": False,
        "timing_interventions_are_not_natural_reproductions": True,
        "attempts": [],
    }
    save_report(output, report)

    def interrupted(signum, _frame):
        message = f"Received signal {signum}"
        raise KeyboardInterrupt(message)

    old_term = signal.signal(signal.SIGTERM, interrupted)
    exit_code = 1
    patched_case = original_case
    try:
        FIXTURE.write_bytes(patched)
        for repetition in range(1, args.repetitions + 1):
            for mode in modes:
                patched_case = instrument_case(original_case, mode)
                CASE_FILE.write_bytes(patched_case)
                report["attempts"].append(run_attempt(output, mode, repetition, full_suite=args.full_suite))
                save_report(output, report)
        report["status"] = "passed" if all(item["status"] == "passed" for item in report["attempts"]) else "failed"
        exit_code = 0 if report["status"] == "passed" else 1
    except KeyboardInterrupt as error:
        report["status"] = "interrupted"
        report["error"] = str(error)
        exit_code = 130
    except Exception as error:
        report["status"] = "error"
        report["error"] = f"{type(error).__name__}: {error}"
    finally:
        signal.signal(signal.SIGTERM, old_term)
        restoration_error = restore_source(FIXTURE, original, patched, output)
        report["fixture_restored"] = restoration_error is None
        case_restoration_error = restore_source(CASE_FILE, original_case, patched_case, output)
        report["case_restored"] = case_restoration_error is None
        if restoration_error or case_restoration_error:
            report["restoration_error"] = restoration_error or case_restoration_error
            report["status"] = "error"
            exit_code = 1
        report["completed_at"] = timestamp()
        report["exit_code"] = exit_code
        report["mode_results"] = {
            mode: {
                "attempts": sum(item["mode"] == mode for item in report["attempts"]),
                "passed": sum(item["mode"] == mode and item["status"] == "passed" for item in report["attempts"]),
                "failed_or_incomplete": sum(
                    item["mode"] == mode and item["status"] != "passed" for item in report["attempts"]
                ),
            }
            for mode in modes
        }
        save_report(output, report)
    print(
        json.dumps({"status": report["status"], "mode_results": report["mode_results"], "output": str(output)}),
        flush=True,
    )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
