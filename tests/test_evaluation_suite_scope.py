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

"""Offline evaluation harness tests live with their owning evaluation suites."""

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_OFFLINE_SUITES = (
    "evaluation/knowledge_base",
    "evaluation/memory/locomo",
    "evaluation/memory/locomo_plus",
    "evaluation/memory/write_gate",
    "evaluation/performance/chaos",
    "evaluation/performance/input_encoding",
)


def test_main_suite_has_no_offline_evaluation_harness_tests() -> None:
    main_suite = _ROOT / "tests"
    mishandled = sorted(
        path.relative_to(_ROOT).as_posix()
        for path in main_suite.rglob("test_*.py")
        if path.is_relative_to(main_suite / "evaluation")
        or path.name.startswith("test_locomo_plus_")
        or path.relative_to(_ROOT).as_posix() == "tests/knowledge_base/test_evaluation.py"
    )

    assert mishandled == []


def test_offline_evaluation_harness_tests_stay_beside_their_suites() -> None:
    missing = [suite for suite in _OFFLINE_SUITES if not any((_ROOT / suite / "tests").glob("test_*.py"))]

    assert missing == []
