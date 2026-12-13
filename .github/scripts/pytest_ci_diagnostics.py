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

"""Emit existing pytest failure reports from the controller without changing tests."""

import datetime
import gc
import json
import os
import shutil
from contextlib import contextmanager, suppress
from pathlib import Path
from time import monotonic, process_time, thread_time

import pytest


def pytest_configure(config):
    timing = _PhaseTimingProbe()
    config.pluginmanager.register(timing, "ci-phase-timing-probe")
    config.add_cleanup(timing.close)
    if not hasattr(config, "workerinput"):
        config.pluginmanager.register(_FailureProbe(config), "ci-immediate-failure-probe")


class _PhaseTimingProbe:
    """Keep only scalar timings; never retain test exceptions or their frames."""

    def __init__(self):
        self._active = False
        self._gc_start = None
        self._collections = []
        self._timing = None
        self._capture_error = None
        self._callback = self._observe_gc
        gc.callbacks.append(self._callback)

    def close(self):
        with suppress(ValueError):
            gc.callbacks.remove(self._callback)

    def _observe_gc(self, phase, info):
        if not self._active or info["generation"] != 2:
            return
        try:
            if phase == "start":
                self._gc_start = monotonic(), thread_time()
            elif self._gc_start is not None:
                start, cpu_start = self._gc_start
                self._collections.append((
                    start,
                    monotonic(),
                    thread_time() - cpu_start,
                    info["collected"],
                    info["uncollectable"],
                ))
                self._gc_start = None
        except Exception as error:
            self._capture_error = type(error).__name__
            self._gc_start = None

    @contextmanager
    def _measure(self, phase):
        self._timing = None
        self._collections = []
        self._capture_error = None
        started = None
        try:
            # Imported functions remain real clocks when a test patches time.*.
            started = monotonic(), process_time()
            self._active = True
        except Exception as error:
            self._capture_error = type(error).__name__
        try:
            yield
        finally:
            self._active = False
            self._gc_start = None
            try:
                self._timing = (
                    phase,
                    started,
                    (monotonic(), process_time()),
                    self._collections,
                    self._capture_error,
                )
            except Exception as error:
                self._timing = phase, None, None, [], type(error).__name__

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_setup(self):
        with self._measure("setup"):
            return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_call(self):
        with self._measure("call"):
            return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self):
        with self._measure("teardown"):
            return (yield)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self):
        report = yield
        if report.failed and self._timing is not None:
            # Formatting diagnostics must not replace the original test result.
            with suppress(Exception):
                phase, started, ended, collections, capture_error = self._timing
                timing = {"phase": phase}
                if started is not None and ended is not None:
                    start, cpu_start = started
                    end, cpu_end = ended
                    timing.update({
                        "monotonic_start": start,
                        "monotonic_end": end,
                        "wall_seconds": end - start,
                        "process_cpu_seconds": cpu_end - cpu_start,
                        "collections": [
                            {
                                "generation": 2,
                                "monotonic_start": gc_start,
                                "monotonic_end": gc_end,
                                "wall_seconds": gc_end - gc_start,
                                "thread_cpu_seconds": cpu_seconds,
                                "collected": collected,
                                "uncollectable": uncollectable,
                            }
                            for gc_start, gc_end, cpu_seconds, collected, uncollectable in collections
                        ],
                    })
                if capture_error is not None:
                    timing["capture_error"] = capture_error
                report.sections.append(("CI phase and GC timing", json.dumps(timing)))
        return report


class _FailureProbe:
    def __init__(self, config):
        self.config = config

    def pytest_runtest_logreport(self, report):
        if not report.failed:
            return
        text = report.longreprtext
        record = {
            "observed_at": datetime.datetime.now(datetime.UTC).isoformat(),
            "nodeid": report.nodeid,
            "when": report.when,
            "duration_seconds": report.duration,
            "worker_id": getattr(report, "worker_id", None),
            "longrepr": text,
            "sections": report.sections,
        }
        directory = Path(os.environ["RUNNER_TEMP"]) / "pytest-diagnostics"
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "failures.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            stream.flush()
        terminal = self.config.pluginmanager.getplugin("terminalreporter")
        terminal.write_sep("=", f"CI immediate failure: {report.nodeid} [{report.when}]")
        terminal.write_line(text)
        terminal.flush()


_CAPTURED_LOG_FIELDS = (
    "event",
    "operation",
    "unit",
    "error_code",
    "error_category",
    "reason",
    "status_code",
    "stage",
    "binding",
    "duration_ms",
    "read_started_monotonic",
    "read_finished_monotonic",
    "outcome",
    "error_type",
    "exception_type",
    "queue_wait_ms",
    "family",
)


def _retain_seekdb_native_logs(item, report):
    destination = os.environ.get("POWERCONTEXT_TEST_SEEKDB_DIAGNOSTICS")
    root = item.funcargs.get("short_tmp_path")
    if (
        report.when not in {"setup", "call"}
        or os.environ.get("POWERCONTEXT_TEST_MIGRATION_SEEKDB") != "1"
        or not destination
        or not isinstance(root, Path)
    ):
        return
    try:
        root = root.resolve()
        retained = Path(destination).resolve() / root.name
        if retained.is_relative_to(root):
            report.sections.append((
                "CI SeekDB native log preservation",
                "Capture directory is inside the test database",
            ))
            return
        count = 0
        # Preserve every existing rotation before short_tmp_path removes the
        # failed instance; a later workflow archive can otherwise be empty.
        for source in root.rglob("seekdb.log*"):
            if source.is_symlink() or not source.is_file() or not source.resolve().is_relative_to(root):
                continue
            target = retained / source.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            count += 1
        if count:
            report.sections.append(("CI retained SeekDB native logs", f"Preserved {count} native log files"))
    except (OSError, ValueError) as error:
        report.sections.append(("CI SeekDB native log preservation", f"Capture failed: {type(error).__name__}"))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if not report.failed:
        return report
    _retain_seekdb_native_logs(item, report)
    try:
        from _pytest.logging import caplog_records_key

        records = item.stash.get(caplog_records_key, {}).get(report.when, [])
        captured = []
        for record in records:
            fields = {"level": record.levelname, "name": record.name, "message": record.getMessage()}
            for key in _CAPTURED_LOG_FIELDS:
                value = getattr(record, key, None)
                if hasattr(record, key) and (value is None or isinstance(value, (str, int, float, bool))):
                    fields[key] = value
            captured.append(fields)
        if captured:
            report.sections.append(("CI structured captured logs", json.dumps(captured, ensure_ascii=False)))
    except Exception:
        # Pytest versions without this stash simply keep their original report.
        return report
    return report
