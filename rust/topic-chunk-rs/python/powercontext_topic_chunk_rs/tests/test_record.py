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

import hashlib
import json
from pathlib import Path

import pytest

from .. import _harness


@pytest.fixture
def recording(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    (tmp_path / "golden.jsonl").write_bytes(b"old golden\n")
    (tmp_path / "manifest.json").write_bytes(b"old manifest\n")
    monkeypatch.setattr(_harness, "CORPUS", tmp_path)
    monkeypatch.setattr(_harness.importlib.util, "find_spec", lambda _: None)
    monkeypatch.setattr(_harness, "runtime", lambda: {"python": "test"})
    monkeypatch.setattr(_harness, "fingerprint", lambda: {"reference": "test"})
    monkeypatch.setattr(_harness, "cases", lambda: [{"id": "sample", "parts": [{"text": "abc"}]}])
    return tmp_path


@pytest.mark.parametrize("failure", ["runtime", "fingerprint", "outcome", "serialization", "size"])
def test_failed_record_preserves_existing_corpus(
    monkeypatch: pytest.MonkeyPatch, recording: Path, failure: str
) -> None:
    before = {path.name: path.read_bytes() for path in recording.iterdir()}

    def reject(*args):
        message = "reference rejected"
        raise RuntimeError(message)

    if failure == "serialization":
        monkeypatch.setattr(_harness, "outcome", lambda *args: object())
    elif failure == "size":
        monkeypatch.setattr(_harness, "outcome", lambda *args: "x" * (2 * 1024 * 1024))
    else:
        monkeypatch.setattr(_harness, failure, reject)
    with pytest.raises((RuntimeError, TypeError)):
        _harness.record()
    assert {path.name: path.read_bytes() for path in recording.iterdir()} == before


def test_successful_record_publishes_matching_utf8_artifacts(monkeypatch: pytest.MonkeyPatch, recording: Path) -> None:
    monkeypatch.setattr(_harness, "outcome", lambda *args: {"result": "中文"})
    result = _harness.record()
    golden = (recording / "golden.jsonl").read_bytes()
    manifest = json.loads((recording / "manifest.json").read_bytes())
    assert json.loads(golden) == {"id": "sample", "expected": {"result": "中文"}}
    assert "中文".encode() in golden
    assert manifest["golden_sha256"] == hashlib.sha256(golden).hexdigest()
    assert manifest["runtime"] == {"python": "test"}
    assert manifest["reference"] == {"reference": "test"}
    assert result["recorded"] == manifest["cases"] == 1
    assert result["corpus_bytes"] == sum(path.stat().st_size for path in recording.iterdir())
