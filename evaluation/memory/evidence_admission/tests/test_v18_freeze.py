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

"""Committed freeze rejects deletions from the identity snapshot."""

from __future__ import annotations

import subprocess

import pytest

from powercontext_eval_evidence_admission.manifests import EvaluationError
from powercontext_eval_evidence_admission.v18 import core


def _commit_files(repository):
    subprocess.run(["git", "init", "--quiet"], cwd=repository, check=True)
    subprocess.run(["git", "add", "."], cwd=repository, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Synthetic freeze test",
            "-c",
            "user.email=freeze@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=empty-hooks",
            "commit",
            "--quiet",
            "-m",
            "Synthetic baseline",
        ],
        cwd=repository,
        check=True,
    )


def test_committed_freeze_rejects_tracked_deletion(tmp_path, monkeypatch):
    repository = tmp_path / "repository"
    package = repository / "evaluation/memory/evidence_admission"
    paths = [
        repository / "src/powercontext/__init__.py",
        package / "src/runner.py",
        package / "fixtures/cases.json",
        package / "manifests/contract.json",
        package / "tests/test_v18_synthetic.py",
        package / "V18_PROTOCOL.zh.md",
        repository / "pyproject.toml",
        repository / "uv.lock",
        repository / "evaluation/pyproject.toml",
        repository / "evaluation/uv.lock",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic\n")
    _commit_files(repository)
    monkeypatch.setattr(core, "REPOSITORY", repository)
    monkeypatch.setattr(core, "PACKAGE", package)
    assert core.committed_freeze()["verified"] is True
    (package / "src/runner.py").unlink()
    with pytest.raises(EvaluationError, match="v18_dependency_not_committed_at_HEAD"):
        core.committed_freeze()
