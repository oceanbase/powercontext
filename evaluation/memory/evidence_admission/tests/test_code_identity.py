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

"""Fresh, byte-exact code identities, including changes during real preparation."""

from __future__ import annotations

import asyncio
import os
import subprocess
from dataclasses import replace

import powercontext
import pytest

from powercontext_eval_evidence_admission import cli, report
from powercontext_eval_evidence_admission.manifests import EvaluationError, load_suite


def git(repository, *arguments):
    return (
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Synthetic identity test",
                "-c",
                "user.email=identity@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                f"core.hooksPath={repository / 'empty-hooks'}",
                *arguments,
            ],
            cwd=repository,
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )


@pytest.fixture
def identity_repository(tmp_path, monkeypatch):
    suite = load_suite()
    repository = tmp_path / "repository [literal]"
    package = repository / "evaluation/src/powercontext_eval_evidence_admission"
    runtime = repository / "src/powercontext"
    root = repository / "evaluation/memory/evidence_admission"
    files = {
        "python": package / "report.py",
        "runtime": runtime / "__init__.py",
        "manifest": root / "manifests/contract.json",
        "fixture": root / "fixtures/synthetic.json",
        "dependency": repository / "uv.lock",
    }
    for path in files.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic = 1\n")
    for path in (
        repository / "pyproject.toml",
        repository / "evaluation/pyproject.toml",
        repository / "evaluation/uv.lock",
    ):
        path.write_bytes(b"# synthetic dependency\n")
    git(repository, "init", "--quiet")
    git(repository, "config", "core.autocrlf", "false")
    git(repository, "add", ".")
    git(repository, "commit", "--quiet", "-m", "Synthetic identity baseline")
    monkeypatch.setattr(report, "__file__", str(files["python"]))
    monkeypatch.setattr(powercontext, "__file__", str(files["runtime"]))
    return replace(suite, root=root), repository, files


def test_clean_identity_is_stable_and_ignores_unrelated_files(identity_repository):
    suite, repository, _ = identity_repository
    before = report.code_identity(suite)
    assert before["frozen_committed"]
    assert before["revision"] == git(repository, "rev-parse", "HEAD")
    (repository / "unrelated.md").write_text("Uncommitted documentation.\n")
    assert report.code_identity(suite) == before


@pytest.mark.parametrize("field", ["python", "runtime", "manifest", "fixture", "dependency"])
def test_same_size_edits_are_detected_without_head_or_timestamp_changes(identity_repository, field):
    suite, _, files = identity_repository
    before = report.code_identity(suite)
    path = files[field]
    stat = path.stat()
    original = path.read_bytes()
    path.write_bytes(original.replace(b"1", b"2"))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    after = report.code_identity(suite)
    assert not after["frozen_committed"]
    assert after["revision"] == before["revision"]
    assert after != before
    path.write_bytes(original)
    assert report.code_identity(suite) == before


@pytest.mark.parametrize("operation", ["add", "delete"])
def test_runtime_file_set_is_discovered_again(identity_repository, operation):
    suite, repository, files = identity_repository
    extra = files["runtime"].parent / "extra.py"
    if operation == "delete":
        extra.write_bytes(b"extra = True\n")
        git(repository, "add", ".")
        git(repository, "commit", "--quiet", "-m", "Synthetic extra runtime file")
    before = report.code_identity(suite)
    if operation == "add":
        extra.write_bytes(b"extra = True\n")
    else:
        extra.unlink()
    after = report.code_identity(suite)
    assert after["runtime_code_hash"] != before["runtime_code_hash"]
    # Both an extra untracked file and a tracked deletion leave the scoped
    # working tree different from the recorded commit.
    assert not after["frozen_committed"]


@pytest.mark.parametrize("field", ["python", "runtime", "manifest", "fixture", "dependency"])
def test_tracked_deletions_are_not_frozen(identity_repository, field):
    suite, _, files = identity_repository
    assert report.code_identity(suite)["frozen_committed"]
    files[field].unlink()
    assert not report.code_identity(suite)["frozen_committed"]


def test_committed_binary_content_and_unusual_names_remain_byte_exact(identity_repository):
    suite, repository, files = identity_repository
    # Tabs and newlines are valid filename characters on POSIX.
    filename = "代码 [literal]\tline\n.py" if os.name == "posix" else "代码 [literal].py"
    path = files["runtime"].parent / filename
    content = "# 👩🏽‍💻 é\r\n".encode() + b"\0\xff\n"
    path.write_bytes(content)
    git(repository, "add", ".")
    git(repository, "commit", "--quiet", "-m", "Synthetic byte content")
    assert report.code_identity(suite)["frozen_committed"]
    path.write_bytes(content.replace(b"\r\n", b"\n"))
    assert not report.code_identity(suite)["frozen_committed"]


def test_a_new_commit_is_not_hidden_by_reusing_the_same_suite(identity_repository):
    suite, repository, files = identity_repository
    before = report.code_identity(suite)
    files["runtime"].write_bytes(b"synthetic = 2\n")
    git(repository, "add", ".")
    git(repository, "commit", "--quiet", "-m", "Synthetic runtime change")
    after = report.code_identity(suite)
    assert after["frozen_committed"]
    assert after["revision"] != before["revision"]
    assert after["runtime_code_hash"] != before["runtime_code_hash"]


def test_instruction_identity_is_recomputed_with_unchanged_files(identity_repository, monkeypatch):
    suite, _, _ = identity_repository
    before = report.code_identity(suite)
    monkeypatch.setattr(report, "instructions_for", lambda _: "Synthetic changed instructions.")
    after = report.code_identity(suite)
    assert after["frozen_committed"]
    assert after["instruction_hash"] != before["instruction_hash"]


def test_dependency_versions_are_rechecked_with_unchanged_files(identity_repository, monkeypatch):
    suite, _, _ = identity_repository
    before = report.code_identity(suite)
    version = report.importlib.metadata.version
    monkeypatch.setattr(report.importlib.metadata, "version", lambda name: f"{version(name)}-changed")
    after = report.code_identity(suite)
    assert after["frozen_committed"]
    assert after["versions"] != before["versions"]


def test_runtime_outside_the_repository_is_not_frozen(identity_repository, tmp_path, monkeypatch):
    suite, _, _ = identity_repository
    runtime = tmp_path / "external/__init__.py"
    runtime.parent.mkdir()
    runtime.write_bytes(b"external = True\n")
    monkeypatch.setattr(powercontext, "__file__", str(runtime))
    assert not report.code_identity(suite)["frozen_committed"]


def test_checkout_without_git_metadata_has_no_committed_identity(identity_repository):
    suite, repository, _ = identity_repository
    (repository / ".git").rename(repository / "removed-git")
    identity = report.code_identity(suite)
    assert identity["revision"] == "unavailable"
    assert not identity["frozen_committed"]


def test_git_worktree_pointer_is_supported(identity_repository, tmp_path, monkeypatch):
    suite, repository, files = identity_repository
    before = report.code_identity(suite)
    worktree = tmp_path / "linked-worktree"
    git(repository, "worktree", "add", "--detach", "--quiet", str(worktree))
    assert (worktree / ".git").is_file()
    monkeypatch.setattr(report, "__file__", str(worktree / files["python"].relative_to(repository)))
    monkeypatch.setattr(powercontext, "__file__", str(worktree / files["runtime"].relative_to(repository)))
    selected = replace(suite, root=worktree / suite.root.relative_to(repository))
    assert report.code_identity(selected) == before


@pytest.mark.parametrize("failure", ["exit", "truncated", "wrong-object", "oversized"])
def test_incomplete_git_content_cannot_be_frozen(identity_repository, monkeypatch, failure):
    suite, _, _ = identity_repository
    run = subprocess.run

    def damaged(command, **kwargs):
        result = run(command, **kwargs)
        if command[:3] == ["git", "cat-file", "--batch"]:
            if failure == "exit":
                return subprocess.CompletedProcess(command, 1, b"", b"unavailable")
            if failure == "truncated":
                return subprocess.CompletedProcess(command, 0, result.stdout[:-2], b"")
            if failure == "oversized":
                object_id = result.stdout.split(b" ", 1)[0]
                return subprocess.CompletedProcess(command, 0, object_id + b" blob " + b"9" * 5000 + b"\nx\n", b"")
            return subprocess.CompletedProcess(command, 0, b"wrong blob 1\nx\n", b"")
        return result

    monkeypatch.setattr(subprocess, "run", damaged)
    assert not report.code_identity(suite)["frozen_committed"]


def test_head_change_during_identity_read_is_rejected(identity_repository, monkeypatch):
    suite, repository, _ = identity_repository
    run = subprocess.run
    changed = False

    def switch_head(command, **kwargs):
        nonlocal changed
        result = run(command, **kwargs)
        if command[:2] == ["git", "ls-tree"] and not changed:
            changed = True
            git(repository, "commit", "--quiet", "--allow-empty", "-m", "Synthetic concurrent commit")
        return result

    monkeypatch.setattr(subprocess, "run", switch_head)
    with pytest.raises(EvaluationError, match="code_or_freeze_changed_during_run"):
        report.code_identity(suite)


def test_real_preparation_rechecks_identity_before_publishing(identity_repository, tmp_path, monkeypatch):
    suite, _, files = identity_repository
    case = next(case for case in suite.cases if case.case_id == "small-complete")
    suite = replace(
        suite,
        cases=(case,),
        experiment=suite.experiment.model_copy(
            update={"arms": ("complete-projection-v1",), "budgets": (8192,), "repetitions": 1}
        ),
    )
    manifest = cli.manifest_for(suite, "prepare")
    run_sample = cli.run_sample

    async def edit_after_sample(*args, **kwargs):
        sample = await run_sample(*args, **kwargs)
        assert sample.status == "prepared"
        files["runtime"].write_bytes(b"synthetic = 2\n")
        return sample

    monkeypatch.setattr(cli, "run_sample", edit_after_sample)
    output = tmp_path / "must-not-publish"
    with pytest.raises(EvaluationError, match="code_or_freeze_changed_during_run"):
        asyncio.run(cli.execute(suite, manifest, output))
    assert not output.exists()
