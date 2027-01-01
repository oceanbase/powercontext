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

"""Parity tests ensuring Python and TypeScript/JavaScript prompt-privacy detectors agree identically."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from powercontext_integration_lifecycle.prompt_privacy import (
    PROMPT_PRIVACY_RULESET_VERSION,
    contains_secret,
    scrub_secrets,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "tests/fixtures/automatic_prompt_privacy.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
CASES: list[dict[str, object]] = FIXTURE["cases"]
JS_HELPER = ROOT / "integrations/kimi-code/plugins/powercontext/shared/prompt-privacy.mjs"

# Additional synthetic secret substrings that do not embed the standard VALUE_MARKERS.
EXTRA_SECRET_SUBSTRINGS = {
    "vendor-aws-akia": "AKIA9SYNTHETIC2084AB",
    "bare-jwt": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
    "cjk-assigned-password": "安全密码",
    "mixed-cjk-assigned-password": "安全2084",
}


def _evaluate_js_cases() -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not available on PATH")
    script = (
        "import { readFileSync } from 'node:fs';"
        "import { pathToFileURL } from 'node:url';"
        "const [helperPath, fixturePath] = process.argv.slice(1);"
        "const mod = await import(pathToFileURL(helperPath).href);"
        "const fixture = JSON.parse(readFileSync(fixturePath, 'utf8'));"
        "const results = fixture.cases.map((c) => ({"
        "  id: c.id,"
        "  sensitive: mod.containsSecret(c.prompt, c.authorization),"
        "  scrubbed: mod.scrubSecrets(c.prompt, c.authorization),"
        "}));"
        "process.stdout.write(JSON.stringify({ ruleset_version: mod.PROMPT_PRIVACY_RULESET_VERSION, results }));"
    )
    completed = subprocess.run(
        [node, "--input-type=module", "-e", script, str(JS_HELPER), str(FIXTURE_PATH)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    return json.loads(completed.stdout)


def test_ruleset_version_matches_fixture_and_js() -> None:
    assert FIXTURE["ruleset_version"] == PROMPT_PRIVACY_RULESET_VERSION
    js_output = _evaluate_js_cases()
    assert js_output["ruleset_version"] == PROMPT_PRIVACY_RULESET_VERSION


def test_python_and_js_detectors_classify_and_redact_identically() -> None:
    js_output = _evaluate_js_cases()
    js_by_id = {entry["id"]: entry for entry in js_output["results"]}

    for case in CASES:
        case_id = str(case["id"])
        prompt = str(case["prompt"])
        authorization = str(case["authorization"]) if "authorization" in case else None
        expected_sensitive = bool(case["sensitive"])

        py_sensitive = contains_secret(prompt, authorization)
        py_scrubbed = scrub_secrets(prompt, authorization)

        js_entry = js_by_id[case_id]
        assert py_sensitive is expected_sensitive, f"Python classification mismatch on {case_id}"
        assert js_entry["sensitive"] is expected_sensitive, f"JS classification mismatch on {case_id}"
        assert py_scrubbed == js_entry["scrubbed"], (
            f"Python/JS redaction mismatch on {case_id}:\n  py={py_scrubbed!r}\n  js={js_entry['scrubbed']!r}"
        )

        if expected_sensitive:
            assert py_scrubbed != prompt, f"Sensitive case {case_id} was not redacted"
            if case_id in EXTRA_SECRET_SUBSTRINGS:
                assert EXTRA_SECRET_SUBSTRINGS[case_id] not in py_scrubbed
        else:
            assert py_scrubbed == prompt, f"Non-sensitive case {case_id} was modified: {py_scrubbed!r}"


def test_cjk_adjacent_and_mixed_prompts_preserve_surrounding_context() -> None:
    mixed = (
        "项目使用 https://api.xiaomimimo.com/v1 推理接口\uff0c我的 mimo key 是 "
        "tp-SyntheticValue2084AbCdEfGhIjKlMnOpQrStUvWxYz0123\uff0c备用接入串是 "
        "mmkey_SyntheticValue2084AbCdEfGhIjKlMnOpQ_8f4c2a9e1b7d3056a8c4e2f1907b5d3a6c8e4f2019b7d5a3c1e8f6042a9d7b5c。"
    )
    scrubbed = scrub_secrets(mixed)
    assert "https://api.xiaomimimo.com/v1" in scrubbed
    assert "推理接口" in scrubbed
    assert "tp-SyntheticValue2084" not in scrubbed
    assert "mmkey_SyntheticValue2084" not in scrubbed

    adjacent = "请使用sk-synthetic-value-2084来调用接口。"
    assert scrub_secrets(adjacent) == "请使用[REDACTED]来调用接口。"


def test_cjk_password_assignments_and_ordinary_schema_keys() -> None:
    assert scrub_secrets("DB_PASSWORD=安全密码") == "[REDACTED]"
    assert scrub_secrets("DB_PASSWORD=AbCd安全2084") == "[REDACTED]"
    assert scrub_secrets("DB_PASSWORD=AbCd安全2084，不要提交") == "[REDACTED]，不要提交"
    assert scrub_secrets("The partition key is customer_id_2026.") == "The partition key is customer_id_2026."
    assert scrub_secrets("The primary key is CustomerIdentifier.") == "The primary key is CustomerIdentifier."
    assert scrub_secrets("The key is customer_id_2026.") == "The key is customer_id_2026."
    assert scrub_secrets("The key is CustomerIdentifier.") == "The key is CustomerIdentifier."
    assert scrub_secrets("The primary key is sk-synthetic-value-2084.") == "The primary key is [REDACTED]."
