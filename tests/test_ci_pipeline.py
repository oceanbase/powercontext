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

"""CI admission, coverage and terminal-result budgets."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import ci_changes
import pytest
import yaml

ROOT = Path(__file__).parents[1]
RULES = tomllib.loads((ROOT / ".github/ci-paths.toml").read_text())


def test_diagnostic_artifact_recovery_behaviors():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute the diagnostic artifact recovery tests")
    result = subprocess.run(
        [node, "--test", ".github/actions/upload-ci-diagnostics/artifact-state.test.cjs"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="macOS bundling uses POSIX executables")
@pytest.mark.parametrize(
    ("failures", "expected_status", "expected_attempts"),
    [
        (['hdiutil: couldn\'t eject "disk2" - Resource busy'], 0, 2),
        (["hdiutil: create failed - Resource busy"], 0, 2),
        (["error: application compilation failed"], 17, 1),
        (["another tool: Resource busy"], 17, 1),
        (['hdiutil: couldn\'t eject "disk2" - Resource busy'] * 3, 17, 3),
    ],
)
def test_macos_build_retries_only_busy_disk_images(tmp_path, monkeypatch, failures, expected_status, expected_attempts):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is required to execute the macOS build step")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copyfile(ROOT / "desktop/scripts/build_macos.py", scripts / "build_macos.py")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    hdiutil = bin_dir / "hdiutil"
    hdiutil.write_text("#!/bin/sh\nprintf '%s' '<plist><dict><key>images</key><array/></dict></plist>'\n")
    hdiutil.chmod(0o755)
    driver = bin_dir / "pnpm"
    driver.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('test-pnpm')\n"
        "    sys.exit(0)\n"
        "count = Path('build-attempts')\n"
        "attempt = int(count.read_text()) + 1 if count.exists() else 1\n"
        "count.write_text(str(attempt))\n"
        "failures = json.loads(os.environ['TEST_BUILD_FAILURES'])\n"
        "if attempt <= len(failures):\n"
        "    failure = failures[attempt - 1]\n"
        "    if 'couldn' in failure:\n"
        "        image = Path('src-tauri/target/release/bundle/macos/rw.123.Preview.dmg').resolve()\n"
        "        image.parent.mkdir(parents=True, exist_ok=True)\n"
        "        image.write_bytes(b'fixture')\n"
        "        print('created: ' + str(image))\n"
        "    print(failure, file=sys.stderr)\n"
        "    print('failed to bundle project: error running bundle_dmg.sh', file=sys.stderr)\n"
        "    sys.exit(17)\n"
    )
    driver.chmod(0o755)
    sleep = bin_dir / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n")
    sleep.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("TEST_BUILD_FAILURES", json.dumps(failures))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "github-output"))
    command = next(
        step["run"]
        for step in workflow("desktop.yml")["jobs"]["macos"]["steps"]
        if step.get("name") == "Build unsigned macOS app and DMG"
    )
    result = subprocess.run(
        [bash, "-c", command], cwd=tmp_path, capture_output=True, text=True, timeout=90, check=False
    )
    assert result.returncode == expected_status, result.stdout + result.stderr
    # The external recovery budget is three builds; other build failures are terminal.
    assert int((tmp_path / "build-attempts").read_text()) == expected_attempts
    assert failures[0] in (tmp_path / ".artifacts" / "macos-build.log").read_text()


def workflow(name):
    result = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
    result["on"] = result.pop(True)
    return result


@pytest.mark.skipif(sys.platform == "win32", reason="Isolated acceptance uses GNU timeout and POSIX process signals")
@pytest.mark.parametrize(("seconds", "passes"), [(10, False), (25, True)])
def test_migration_runner_requires_cleanup_within_selected_process_deadline(tmp_path, monkeypatch, seconds, passes):
    timeout = shutil.which("timeout") or shutil.which("gtimeout")
    if timeout is None:
        pytest.skip("GNU timeout is required for isolated Linux acceptance")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--require-dsh-config-runtime --require-claude-code-python-floor")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "timeout").symlink_to(timeout)
    # Leave time for a cold interpreter while cleanup exceeds the lower deadline.
    (tmp_path / "test_budget.py").write_text(
        "import time\nimport pytest\n"
        "@pytest.fixture\ndef cleanup():\n    yield\n    time.sleep(12)\n"
        "def test_completed_seekdb(cleanup):\n    pass\n"
    )
    output = tmp_path / "reports"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/run_atomic_memory_clean_migration.py"),
            "seekdb",
            "--output",
            str(output),
            "--test-timeout",
            str(seconds),
            "--tests",
            "test_budget.py",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
        },
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert result.returncode == (0 if passes else 1), result.stdout + result.stderr
    summary = json.loads((output / "summary.json").read_text())
    assert summary["complete"] is passes
    assert summary["passed_nodes"] == (["test_budget.py::test_completed_seekdb"] if passes else [])
    if not passes:
        assert "PASSED" in (output / "001/pytest.log").read_text()
        assert "FAIL exit=124" in (output / "001/result.txt").read_text()


def combinations(matrix):
    if "include" in matrix:
        return {(row["python-version"], row["suite"]) for row in matrix["include"]}
    return {(version, suite) for version in matrix["python-version"] for suite in matrix["suite"]}


def test_ordinary_pr_keeps_three_python_suite_pairs():
    assert combinations(ci_changes.test_matrix("pull_request", ["src/powercontext/server/settings.py"], RULES)) == {
        ("3.11", "unit"),
        ("3.14", "unit"),
        ("3.12", "e2e"),
    }


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_full_validation_keeps_all_supported_python_suite_pairs(event):
    assert combinations(ci_changes.test_matrix(event, [], RULES)) == {
        (version, suite) for version in ("3.11", "3.12", "3.13", "3.14") for suite in ("unit", "e2e")
    }


@pytest.mark.parametrize("path", ["uv.lock", "pyproject.toml", "tox.ini", "tests/conftest.py", "new-component/x.py"])
def test_dependency_and_unclassified_pr_changes_keep_full_compatibility(path):
    assert len(combinations(ci_changes.test_matrix("pull_request", [path], RULES))) == 8


@pytest.mark.parametrize("history", ["online", "offline", "absent"])
def test_partial_checkout_dependency_selection_preserves_complete_scope(tmp_path, history):
    origin = tmp_path / "origin"
    origin.mkdir()

    def git(repository, *arguments):
        return subprocess.check_output(
            ["git", "-C", str(repository), *arguments],  # noqa: S607
            text=True,
            stderr=subprocess.PIPE,
        ).strip()

    git(origin, "init", "--initial-branch=master")
    git(origin, "config", "user.name", "CI scope test")
    git(origin, "config", "user.email", "ci-scope@example.invalid")
    git(origin, "config", "uploadpack.allowFilter", "true")
    for relative in ("scripts/ci_changes.py", ".github/ci-paths.toml"):
        destination = origin / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, destination)
    project = '[project]\nname = "scope-fixture"\nversion = "0.0.0"\n'
    lock = 'version = 1\n[[package]]\nname = "scope-fixture"\nversion = "0.0.0"\n'
    if history != "absent":
        (origin / "pyproject.toml").write_text(
            project
            + '[project.optional-dependencies]\nknowledge-base = ["fixture-reader==1.0"]\n'
            + '[dependency-groups]\nknowledge-base-tests = ["fixture-test==1.0"]\n'
        )
        (origin / "uv.lock").write_text(
            lock
            + '[package.optional-dependencies]\nknowledge-base = [{ name = "fixture-reader" }]\n'
            + '[package.dev-dependencies]\nknowledge-base-tests = [{ name = "fixture-test" }]\n'
            + '[[package]]\nname = "fixture-reader"\nversion = "1.0"\n'
            + '[[package]]\nname = "fixture-test"\nversion = "1.0"\n'
        )
    git(origin, "add", ".")
    git(origin, "commit", "-m", "Dependency baseline")
    base = git(origin, "rev-parse", "HEAD")
    (origin / "pyproject.toml").write_text(project)
    (origin / "uv.lock").write_text(lock)
    git(origin, "add", ".")
    git(origin, "commit", "-m", "Remove optional dependency group")
    head = git(origin, "rev-parse", "HEAD")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "--filter=blob:none", "--no-checkout", origin.as_uri(), str(checkout))
    git(checkout, "checkout", "--detach", head)
    assert git(checkout, "config", "remote.origin.promisor") == "true"
    if history != "absent":
        missing = set(git(checkout, "rev-list", "--objects", "--missing=print", "HEAD").splitlines())
        # The current checkout is complete, while both historical dependency blobs
        # must be fetched from the real promisor remote when the selector reads them.
        for path in ("pyproject.toml", "uv.lock"):
            assert f"?{git(checkout, 'rev-parse', f'{base}:{path}')}" in missing
    if history == "offline":
        origin.rename(tmp_path / "unavailable-origin")
    output = tmp_path / "github-output"
    result = subprocess.run(
        [
            sys.executable,
            str(checkout / "scripts/ci_changes.py"),
            "--event-name",
            "pull_request",
            "--base",
            base,
            "--head",
            head,
        ],
        env={**os.environ, "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")},
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    selected = json.loads(outputs["suites"])
    required = json.loads(outputs["required-jobs"])
    if history == "offline":
        assert "trustworthy change baseline is unavailable" in result.stdout
        assert {suite for suite, enabled in selected.items() if not enabled} == set(RULES["nightly_suites"])
    else:
        assert "::warning::" not in result.stdout
        assert not selected["helm"]  # Valid dependency history keeps unrelated work unselected.
    assert selected["knowledge_base"] is (history != "absent")
    assert ("knowledge-base" in required) is (history != "absent")


def test_explicit_full_pr_profile_overrides_the_small_matrix():
    assert (
        len(
            combinations(
                ci_changes.test_matrix("pull_request", ["src/powercontext/server/settings.py"], RULES, full=True)
            )
        )
        == 8
    )


@pytest.mark.parametrize(
    ("event", "paths", "full", "versions", "unit_versions"),
    [
        ("pull_request", ["src/powercontext/server/settings.py"], False, ["3.12"], ["3.11", "3.14"]),
        ("push", [], False, ["3.11", "3.12", "3.13", "3.14"], ["3.11", "3.12", "3.13", "3.14"]),
        ("pull_request", ["uv.lock"], False, ["3.11", "3.12", "3.13", "3.14"], ["3.11", "3.12", "3.13", "3.14"]),
        ("pull_request", [], True, ["3.11", "3.12", "3.13", "3.14"], ["3.11", "3.12", "3.13", "3.14"]),
    ],
)
def test_linux_matrix_runs_each_unit_once_and_each_e2e_shard_once(event, paths, full, versions, unit_versions):
    rows = ci_changes.test_matrix(event, paths, RULES, full=full)["include"]
    assert [row for row in rows if row["suite"] == "unit"] == [
        {"python-version": version, "suite": "unit"} for version in unit_versions
    ]
    assert [row for row in rows if row["suite"] == "e2e"] == [
        {"python-version": version, "suite": "e2e", "shard-index": index, "shard-count": 2}
        for version in versions
        for index in range(2)
    ]
    assert len(rows) == len(unit_versions) + 2 * len(versions)


def test_main_matrix_fallback_preserves_the_full_partitioned_coverage():
    expression = workflow("master.yml")["jobs"]["tests"]["strategy"]["matrix"]
    fallback = json.loads(expression.split(" || '", 1)[1].split("'", 1)[0])
    assert fallback == ci_changes.test_matrix("push", [], RULES)


def test_ci_runs_serial_e2e_once_and_keeps_the_local_full_e2e_entrypoint():
    steps = workflow("master.yml")["jobs"]["tests"]["steps"]
    serial = next(step for step in steps if step.get("name") == "Run deadline-sensitive end-to-end tests serially")
    parallel = next(step for step in steps if step.get("name") == "Run remaining end-to-end tests")
    assert serial["if"] == "matrix.suite == 'e2e' && matrix.shard-index == 0"
    assert "make e2e-test-serial " in serial["run"]
    assert "--ci-shard" not in serial["run"]
    assert parallel["if"] == "matrix.suite == 'e2e'"
    assert parallel["env"]["PYTEST_ADDOPTS"] == (
        "--ci-shard-index=${{ matrix.shard-index }} --ci-shard-count=${{ matrix.shard-count }}"
    )
    assert "make e2e-test-parallel " in parallel["run"]
    make = shutil.which("make")
    if make is None:
        pytest.skip("make is required to inspect the local E2E entrypoint")
    commands = subprocess.run(
        [make, "--no-print-directory", "-n", "e2e-test"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    pytest_commands = [line for line in commands if "python -m pytest" in line]
    assert len(pytest_commands) == 2
    assert "--ignore=tests/e2e/test_zcode_service_chain.py" in pytest_commands[0]
    assert "-n 0 tests/e2e/test_zcode_service_chain.py" in pytest_commands[1]
    contention_test = (
        "tests/e2e/test_recall_sufficiency_gate.py::"
        "test_default_recorder_write_contention_is_bounded_and_does_not_break_later_operations"
    )
    assert f"--deselect={contention_test}" in pytest_commands[0]
    assert contention_test in pytest_commands[1].split()
    model_persistence_test = (
        "tests/e2e/test_local_model_persistence_e2e.py::"
        "test_real_server_model_persistence_generation_embedding_and_migration_gate"
    )
    assert f"--deselect={model_persistence_test}" in pytest_commands[0]
    assert model_persistence_test in pytest_commands[1].split()


def test_selected_scopes_have_a_complete_terminal_result_contract():
    main = workflow("master.yml")["jobs"]
    assert RULES["checks"].keys() == RULES["suites"].keys()
    covered = {job for table in ("checks", "nightly_checks") for jobs in RULES[table].values() for job in jobs}
    assert covered | {"quality", "upgrade-release-gate", "ci-result"} <= set(main)
    assert "managed-resource-candidates-linux" in set(main) - set(main["ci-result"]["needs"])
    assert set(main["ci-result"]["needs"]) == set(main) - {"ci-result", "managed-resource-candidates-linux"}


def test_preflight_uses_one_runner_and_keeps_all_admission_checks_mandatory():
    jobs = workflow("master.yml")["jobs"]
    assert {name for name, job in jobs.items() if not job.get("needs")} == {"quality"}
    preflight = jobs["quality"]
    assert "!github.event.pull_request.draft" in preflight["if"]
    assert not preflight.get("continue-on-error")
    steps = preflight["steps"]
    checkouts = [step for step in steps if step.get("uses", "").startswith("actions/checkout@")]
    assert len(checkouts) == 1
    assert checkouts[0]["with"]["fetch-depth"] == 0
    selection = next(step for step in steps if step.get("id") == "select")
    license_check = next(step for step in steps if step.get("uses") == "./.github/actions/check-license")
    upgrade_policy = next(step for step in steps if step.get("run") == "make upgrade-policy-check")
    quality = next(step for step in steps if step.get("run") == "make check-quality")
    contract = next(step for step in steps if step.get("run") == "make contract-test")
    assert selection["env"]["CI_BASELINE_WORKFLOW"] == "master.yml"
    assert license_check["with"] == {"config": ".licenserc.yaml", "mode": "check"}
    assert license_check["env"]["INSTALL_DIR"] == "${{ runner.temp }}"
    assert license_check["env"]["PATH"].startswith("${{ runner.temp }}:")
    for step in (selection, license_check, upgrade_policy, quality, contract):
        assert not step.get("continue-on-error")
        assert "if" not in step  # A preceding failure prevents further admission work.
    for output in ("suites", "test-matrix", "required-jobs"):
        assert preflight["outputs"][output] == "${{ steps.select.outputs." + output + " }}"
    for name, job in jobs.items():
        if name not in {"quality", "ci-result"}:
            assert "quality" in job["needs"]
            assert "needs.quality.result == 'success'" in job["if"]


def test_website_build_uses_the_standard_internal_runner():
    runs_on = workflow("master.yml")["jobs"]["check-website"]["runs-on"]
    assert "powercontext-ci-standard" in runs_on


def test_website_browser_regressions_require_the_export_and_preserve_evidence():
    job = workflow("master.yml")["jobs"]["check-website"]
    steps = job["steps"]
    python = next(step for step in steps if step.get("uses") == "./.github/actions/setup-python-env")
    assert python["with"]["sync-args"] == "--group website-tests"
    build = next(step for step in steps if step.get("run") == "make docs-test")
    browser = next(step for step in steps if step.get("uses") == "./.github/actions/setup-playwright")
    regressions = next(step for step in steps if "test_homepage_browser.py" in step.get("run", ""))
    assert steps.index(build) < steps.index(browser) < steps.index(regressions)
    assert regressions["env"]["POWERCONTEXT_TEST_HOMEPAGE_BROWSER"] == "1"
    assert "uv run --no-sync pytest" in regressions["run"]
    assert "--junitxml" in regressions["run"]
    for step in (build, browser, regressions):
        assert "if" not in step
        assert not step.get("continue-on-error")
    report = next(step for step in steps if step.get("id") == "homepage-browser-evidence")
    assert report["if"] == "!cancelled() && steps.homepage-browser.outcome != 'skipped'"
    assert report["uses"] == "./.github/actions/upload-ci-diagnostics"
    assert {"trace.zip", "homepage.png", "homepage-browser.xml"} <= {
        Path(path).name for path in report["with"]["path"].splitlines()
    }


def test_all_end_to_end_suites_have_extended_timeout():
    timeout = workflow("master.yml")["jobs"]["tests"]["timeout-minutes"]
    assert timeout == "${{ matrix.suite == 'e2e' && 90 || 75 }}"


def test_installation_roles_use_only_two_python_runners():
    job = workflow("master.yml")["jobs"]["isolated-installations"]
    assert job["strategy"]["matrix"] == {"python-version": ["3.11", "3.14"]}
    build = [step for step in job["steps"] if "build --wheel" in step.get("run", "")]
    assert len(build) == 1
    verify = next(step for step in job["steps"] if "ci_installation_roles.py" in step.get("run", ""))
    assert not verify.get("continue-on-error")
    assert "if" not in verify
    reports = next(
        step
        for step in job["steps"]
        if step.get("with", {}).get("name") == "installation-roles-py${{ matrix.python-version }}-${{ github.sha }}"
    )
    assert reports["if"] == "always()"
    assert "summary.json" in reports["with"]["path"]
    assert "logs/*.log" in reports["with"]["path"]


def test_automatic_host_workflows_share_one_scope_and_admission_gate():
    assert workflow("master.yml")["on"]["push"]["branches"] == ["master"]
    assert workflow("master.yml")["on"]["pull_request"]["branches"] == ["master"]
    main = workflow("master.yml")["jobs"]
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        if path.name != "master.yml":
            events = workflow(path.name)["on"]
            assert "pull_request" not in events, path.name
            assert "master" not in events.get("push", {}).get("branches", []), path.name
    for job in main.values():
        if not job.get("uses", "").endswith(".yml") or "ci-changes" in job["uses"] or "upgrade-release" in job["uses"]:
            continue
        child_name = Path(job["uses"]).name
        child = workflow(child_name)
        assert "pull_request" not in child["on"]
        assert "schedule" not in child["on"]
        assert "master" not in child["on"].get("push", {}).get("branches", [])
        assert job["with"]["suites"] == "${{ needs.quality.outputs.suites }}"
        assert {"quality", "tests"} <= set(job["needs"])
        assert "needs.quality.result == 'success'" in job["if"]
        assert "needs.tests.result" in job["if"]
        scope_gate = "inputs.suites == ''"
        if child_name == "desktop.yml":
            # An explicit Desktop dispatch runs platform validation for the selected ref.
            scope_gate += " && github.event_name != 'workflow_dispatch'"
        assert child["jobs"]["changes"]["if"] == "${{ " + scope_gate + " }}"
        for child_job in child["jobs"].values():
            if "needs.changes.result" in child_job.get("if", ""):
                assert "(inputs.suites == '' && needs.changes.result != 'success')" in child_job["if"]
                assert "fromJSON(inputs.suites || needs.changes.outputs.suites || '{}')" in child_job["if"]


def test_upgrade_evidence_collects_all_cases():
    upgrade = workflow("upgrade-release.yml")["jobs"]["cases"]["strategy"]
    assert upgrade["fail-fast"] is False  # Complete upgrade evidence remains mandatory.


@pytest.mark.parametrize(
    ("targets", "expected_hosted_runners", "linux_selected"),
    [
        (["linux-x86_64"], {}, True),
        (
            ["windows-x86_64", "macos-arm64", "macos-x86_64"],
            {
                "windows-x86_64": "windows-2025",
                "macos-arm64": "macos-15",
                "macos-x86_64": "macos-15-intel",
            },
            False,
        ),
        (
            None,
            {
                "windows-x86_64": "windows-2025",
                "macos-arm64": "macos-15",
                "macos-x86_64": "macos-15-intel",
            },
            True,
        ),
    ],
)
def test_managed_resource_target_selection_preserves_hosted_budget(targets, expected_hosted_runners, linux_selected):
    jobs = workflow("managed-resource-candidates.yml")["jobs"]
    selector = jobs["select-targets"]
    select_step = next(step for step in selector["steps"] if step.get("id") == "select")
    assert select_step["run"] == 'python3 scripts/ci_managed_resource_matrix.py >> "$GITHUB_OUTPUT"'
    selected = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_managed_resource_matrix.py")],
        env={**os.environ, "TARGETS": json.dumps(targets) if targets is not None else ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert selected.returncode == 0, selected.stdout + selected.stderr
    outputs = dict(line.split("=", 1) for line in selected.stdout.splitlines())
    hosted = json.loads(outputs["hosted-matrix"])["include"]
    assert {row["target"]: row["runner"] for row in hosted} == expected_hosted_runners
    assert all(row["optional"] is False for row in hosted)
    assert outputs["hosted-selected"] == str(bool(expected_hosted_runners)).lower()
    assert outputs["linux-selected"] == str(linux_selected).lower()
    for output in ("hosted-matrix", "hosted-selected", "linux-selected"):
        assert selector["outputs"][output] == "${{ steps.select.outputs." + output + " }}"

    candidate = jobs["candidate"]
    assert candidate["strategy"] == {
        "fail-fast": False,
        "max-parallel": 2,
        "matrix": "${{ fromJSON(needs.select-targets.outputs.hosted-matrix) }}",
    }
    linux = jobs["candidate-linux"]
    assert linux["strategy"]["matrix"]["include"] == [
        {"target": "linux-x86_64", "runner": "powercontext-ci-standard", "optional": True}
    ]
    assert "max-parallel" not in linux["strategy"]
    assert linux["strategy"]["fail-fast"] is False
    for job in (candidate, linux):
        assert job["runs-on"] == "${{ matrix.runner }}"
        assert job["continue-on-error"] == "${{ matrix.optional }}"
        assert job["timeout-minutes"] == 90


def test_managed_resource_linux_is_outside_required_main_result_gate():
    main = workflow("master.yml")["jobs"]
    required = main["managed-resource-candidates"]
    optional = main["managed-resource-candidates-linux"]
    assert required["with"]["targets"] == '["windows-x86_64","macos-arm64","macos-x86_64"]'
    assert optional["with"]["targets"] == '["linux-x86_64"]'
    assert required["with"]["concurrency_suffix"] == "required"
    assert optional["with"]["concurrency_suffix"] == "linux"
    assert "managed-resource-candidates-linux" not in main["ci-result"]["needs"]
    assert main["ci-result"]["needs"].count("managed-resource-candidates") == 1


def test_managed_resource_workflow_filters_called_targets():
    jobs = workflow("managed-resource-candidates.yml")["jobs"]
    for name, output in (("candidate", "hosted-selected"), ("candidate-linux", "linux-selected")):
        candidate = jobs[name]
        assert "matrix.target" not in candidate["if"]
        assert f"needs.select-targets.outputs.{output} == 'true'" in candidate["if"]
    select_step = next(step for step in jobs["select-targets"]["steps"] if step.get("id") == "select")
    assert "inputs.targets" in select_step["env"]["TARGETS"]
    assert "inputs.concurrency_suffix" in workflow("managed-resource-candidates.yml")["concurrency"]["group"]


@pytest.fixture
def native_manager_cli(tmp_path):
    if sys.platform == "win32":
        pytest.skip("The native Linux manager helper requires POSIX executables")
    work = tmp_path / "work"
    temporary = work / "_temp"
    temporary.mkdir(parents=True)
    commands = tmp_path / "commands.jsonl"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "with Path(os.environ['TEST_COMMANDS']).open('a') as output:\n"
        "    output.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1] == 'create':\n"
        "    print('owned-native-manager')\n"
        "if sys.argv[1] == os.environ.get('TEST_DOCKER_FAILURE'):\n"
        "    raise SystemExit(23)\n"
    )
    docker.chmod(0o755)
    systemctl = bin_dir / "systemctl"
    systemctl.write_text("#!/bin/sh\nexit 0\n")
    systemctl.chmod(0o755)
    environment_file = tmp_path / "github-env"
    env = {
        **os.environ,
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "GITHUB_ENV": str(environment_file),
        "PC_CI_NATIVE_MANAGER_IMAGE": "example.invalid/runner@sha256:" + "a" * 64,
        "TEST_COMMANDS": str(commands),
    }
    state = temporary / "manager.json"

    def run(action, **extra_env):
        args = [sys.executable, str(ROOT / "scripts/ci_native_user_manager.py"), action, "--state", str(state)]
        if action == "start":
            args += ["--work-dir", str(work)]
        return subprocess.run(args, env={**env, **extra_env}, capture_output=True, text=True, check=False)

    return SimpleNamespace(run=run, state=state, temporary=temporary, commands=commands, env_file=environment_file)


def test_native_manager_lifecycle_exports_real_client_directory_and_cleans_only_its_resources(native_manager_cli):
    fixture = native_manager_cli
    unrelated = fixture.temporary / "other-job"
    unrelated.mkdir()
    result = fixture.run("start")
    assert result.returncode == 0, result.stdout + result.stderr
    client = Path(fixture.env_file.read_text().removeprefix("XDG_RUNTIME_DIR=").strip())
    assert client.is_dir() and not client.is_symlink()
    assert client.stat().st_uid == os.getuid()
    assert client.stat().st_mode & 0o777 == 0o700
    assert (client / "bus").is_symlink()
    assert not (client / "systemd/private").exists()
    assert fixture.state.is_file()
    inaccessible = (client / "bus").readlink().parent / "systemd/inaccessible/dir"
    inaccessible.mkdir(parents=True)
    (inaccessible.parent / "other-job").symlink_to(unrelated, target_is_directory=True)
    (inaccessible / "owned-file").touch()
    inaccessible.chmod(0)
    for _ in range(2):
        result = fixture.run("stop")
        assert result.returncode == 0, result.stdout + result.stderr
    assert not fixture.state.exists()
    assert not client.exists()
    assert unrelated.is_dir()
    removals = [json.loads(line) for line in fixture.commands.read_text().splitlines() if json.loads(line)[0] == "rm"]
    assert removals == [["rm", "--force", "owned-native-manager"]]


def test_native_manager_start_failure_removes_container_and_runtime(native_manager_cli):
    fixture = native_manager_cli
    result = fixture.run("start", TEST_DOCKER_FAILURE="exec")
    assert result.returncode != 0
    assert not fixture.env_file.exists()
    assert not fixture.state.exists()
    assert not list(fixture.temporary.iterdir())
    commands = [json.loads(line) for line in fixture.commands.read_text().splitlines()]
    assert ["rm", "--force", "owned-native-manager"] in commands


@pytest.mark.parametrize("image", ["", "runner:latest"])
def test_native_manager_requires_configured_pinned_image_before_creating_resources(native_manager_cli, image):
    fixture = native_manager_cli
    result = fixture.run("start", PC_CI_NATIVE_MANAGER_IMAGE=image)
    assert result.returncode != 0
    assert "PC_CI_NATIVE_MANAGER_IMAGE" in result.stderr
    assert not fixture.commands.exists()
    assert not list(fixture.temporary.iterdir())


def test_ci_result_ignores_only_the_separate_optional_linux_call():
    script = workflow("master.yml")["jobs"]["ci-result"]["steps"][0]["run"]
    script = script.split("<<'PYTHON'\n", 1)[1].rsplit("PYTHON", 1)[0]
    required = ["quality", "upgrade-release-gate", "managed-resource-candidates"]
    results = {job: {"result": "success"} for job in required}
    # The optional caller is intentionally absent because GitHub only exposes
    # jobs listed in ci-result.needs to the terminal aggregation script.
    run = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "RESULTS": json.dumps(results), "REQUIRED": json.dumps(required)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr


def test_linux_desktop_only_is_an_optional_platform_gate():
    desktop = workflow("desktop.yml")["jobs"]
    native = workflow("native-service.yml")["jobs"]

    assert desktop["linux"]["continue-on-error"] is True
    assert "continue-on-error" not in desktop["windows"]
    assert "continue-on-error" not in desktop["macos"]
    assert "continue-on-error" not in native["linux-systemd-user"]
    assert "continue-on-error" not in native["macos-launchagent"]
    assert "continue-on-error" not in native["windows-task-scheduler"]


def test_linux_desktop_build_uses_the_debian_product_contract_and_writes_evidence():
    linux = workflow("desktop.yml")["jobs"]["linux"]
    steps = linux["steps"]
    build = next(step for step in steps if step.get("name") == "Build unsigned Debian package")
    verify = next(step for step in steps if step.get("name") == "Verify Debian package contract")
    assert "--bundles deb" in build["run"]
    assert "src-tauri/tauri.linux.conf.json" in build["run"]
    assert "desktop_linux_package.py" in verify["run"]
    assert 'Path("src-tauri/tauri.conf.json")' in verify["run"]
    assert '--version "$desktop_version"' in verify["run"]
    upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert "desktop/.artifacts/linux-package-evidence.json" in upload["with"]["path"]
    assert upload["with"]["include-hidden-files"] is True


def test_desktop_candidate_keeps_linux_optional_and_builds_a_deb_leg():
    candidate = workflow("desktop-candidate.yml")["jobs"]["native"]
    rows = candidate["strategy"]["matrix"]["include"]
    linux = next(row for row in rows if row["target"] == "linux-x86_64")
    assert linux == {
        "target": "linux-x86_64",
        "runner": "powercontext-ci-standard",
        "triple": "x86_64-unknown-linux-gnu",
        "optional": True,
    }
    assert candidate["continue-on-error"] == "${{ matrix.optional }}"
    build = next(step for step in candidate["steps"] if step.get("name") == "Build the unsigned product configuration")
    verify = next(
        step for step in candidate["steps"] if step.get("name") == "Verify optional Linux Debian package contract"
    )
    assert "tauri.linux.conf.json" in build["run"]
    assert "--bundles deb" in build["run"]
    assert "desktop_linux_package.py" in verify["run"]


def test_desktop_candidate_linux_reuses_internal_dependency_setup_without_restoring_build_output():
    steps = workflow("desktop-candidate.yml")["jobs"]["native"]["steps"]
    linux = {
        step.get("name", step.get("uses")): step
        for step in steps
        if step.get("if") == "matrix.target == 'linux-x86_64'"
    }

    assert linux["Install Linux Desktop dependencies"]["uses"] == "./.github/actions/install-ubuntu-packages"
    assert linux["./.github/actions/setup-uv"]["with"]["version"] == "0.13.5"
    assert linux["./.github/actions/setup-mise"]["with"]["working_directory"] == "desktop"
    assert linux["Install pinned Linux Rust toolchain"]["uses"] == "./.github/actions/setup-rust-toolchain"
    assert linux["Cache Linux Cargo downloads"]["uses"] == "./.github/actions/setup-rust-cache"
    assert linux["Cache Linux Cargo downloads"]["with"]["workspaces"] == ""
    assert linux["Cache Linux Cargo downloads"]["with"]["key"] == (
        "desktop-candidate-linux-downloads-${{ hashFiles('desktop/src-tauri/Cargo.lock') }}"
    )
    assert linux["Fetch locked Linux Rust dependencies through the mirror"]["uses"] == (
        "./.github/actions/setup-cargo-mirror"
    )
    assert linux["Cache Linux pnpm dependencies"]["uses"] == "./.github/actions/cache-pnpm"
    assert (
        "ci_python_mirror.py sync --locked"
        in next(step for step in steps if step.get("name") == "Verify exact source and version before building")["run"]
    )
    assert (
        'node "$PC_CI_NODE_INSTALLER" pnpm install --frozen-lockfile'
        in next(step for step in steps if step.get("name") == "Build the unsigned product configuration")["run"]
    )


def test_cancelled_or_draft_runs_cannot_start_terminal_runner_jobs():
    jobs = workflow("master.yml")["jobs"]
    for name in ("upgrade-release-gate", "ci-result"):
        assert "!cancelled()" in jobs[name]["if"]
        assert "!github.event.pull_request.draft" in jobs[name]["if"]
    assert "converted_to_draft" in workflow("master.yml")["on"]["pull_request"]["types"]


@pytest.mark.parametrize("selected_job", ["quality", "harness-validation", "script-installation"])
@pytest.mark.parametrize(
    ("selected_result", "unselected_result", "passes"),
    [
        ("success", "skipped", True),
        ("skipped", "skipped", False),
        ("cancelled", "skipped", False),
        ("failure", "skipped", False),
        ("success", "failure", False),
    ],
)
def test_actual_ci_result_script_rejects_missing_selected_acceptance(
    selected_job, selected_result, unselected_result, passes
):
    script = workflow("master.yml")["jobs"]["ci-result"]["steps"][0]["run"]
    script = script.split("<<'PYTHON'\n", 1)[1].rsplit("PYTHON", 1)[0]
    required = ["quality", "upgrade-release-gate", "harness-validation", "script-installation"]
    results = {job: {"result": "success"} for job in required}
    results[selected_job]["result"] = selected_result
    results["desktop-validation"] = {"result": unselected_result}
    run = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "RESULTS": json.dumps(results), "REQUIRED": json.dumps(required)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (run.returncode == 0) == passes, run.stdout + run.stderr


@pytest.mark.parametrize(
    ("event", "skipped_job", "passes"),
    [
        ("pull_request", "seekdb-managed-startup", True),
        ("push", "code-seekdb", True),
        ("schedule", "seekdb-managed-startup", False),
        ("schedule", "code-seekdb", False),
        ("workflow_dispatch", "oceanbase-engine-recovery", False),
        ("pull_request", "upgrade-acceptance", False),
        ("pull_request", "harness-validation", False),
        ("schedule", "harness-validation", False),
    ],
)
def test_result_gate_distinguishes_deferred_native_work_from_missing_acceptance(event, skipped_job, passes):
    jobs = workflow("master.yml")["jobs"]
    _selected, required = ci_changes.execution_plan(event, dict.fromkeys(RULES["suites"], True), RULES)
    results = {name: {"result": "success" if name in required else "skipped"} for name in jobs if name != "ci-result"}
    results[skipped_job] = {"result": "skipped"}
    script = jobs["ci-result"]["steps"][0]["run"].split("<<'PYTHON'\n", 1)[1].rsplit("PYTHON", 1)[0]
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "RESULTS": json.dumps(results), "REQUIRED": json.dumps(required)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is passes, result.stdout + result.stderr


@pytest.mark.parametrize("event", ["pull_request", "push", "merge_group", "schedule", "workflow_dispatch"])
def test_workflow_event_routes_native_jobs_and_backend_matrices(event):
    native = event in {"schedule", "workflow_dispatch"}
    selected, _required = ci_changes.execution_plan(event, dict.fromkeys(RULES["suites"], True), RULES)

    def resolve(expression):
        # These checked-in expressions use boolean operators, property access and
        # the two Actions JSON/list functions. This checks routing with simulated
        # metadata; it does not claim to execute the GitHub scheduler.
        source = expression.strip().removeprefix("${{").removesuffix("}}")
        source = re.sub(r"!(?!=)", "not ", source).replace("&&", " and ").replace("||", " or ").strip()
        return eval(  # noqa: S307 -- trusted repository expressions with fixed contexts and no builtins
            f"({source})",
            {"__builtins__": {}},
            {
                "github": SimpleNamespace(event_name=event),
                "inputs": SimpleNamespace(suites="", suite="all", upgrade_selection="full"),
                "needs": SimpleNamespace(
                    quality=SimpleNamespace(result="success", outputs=SimpleNamespace(suites=json.dumps(selected))),
                    tests=SimpleNamespace(result="success"),
                    changes=SimpleNamespace(result="failure"),
                ),
                "cancelled": lambda: False,
                "contains": lambda values, value: value in values,
                "fromJSON": lambda value: json.loads(value, object_hook=lambda obj: SimpleNamespace(**obj)),
            },
        )

    main = workflow("master.yml")["jobs"]
    for name in (
        "seekdb-managed-startup",
        "oceanbase-engine-recovery",
        "code-seekdb",
        "atomic-memory-clean-seekdb",
        "seekdb-lock",
    ):
        assert resolve(main[name]["if"]) is native, name
    assert resolve(main["upgrade-acceptance"]["with"]["selection"]) == ("full" if native else "sqlite")
    for filename, job in (("candidate-schema-replay.yml", "replay"), ("capture-release-schema.yml", "capture")):
        assert resolve(workflow(filename)["jobs"][job]["strategy"]["matrix"]["backend"]) == (
            ["sqlite", "seekdb", "oceanbase"] if native else ["sqlite"]
        )
    harness = workflow("e2e-harness.yml")["jobs"]
    for name in (
        "recall-effort",
        "atomic-memory-clean-oceanbase-shards",
        "atomic-memory-native-fts-oceanbase",
        "atomic-memory-clean-oceanbase",
    ):
        # Even a failed standalone scope detector must not schedule native work on a PR.
        assert resolve(harness[name]["if"]) is native, name
    plan = next(step for step in harness["validate"]["steps"] if step.get("id") == "plan")
    assert resolve(plan["env"]["NATIVE_DATABASES"]) is native


def test_gateway_distribution_runs_only_manually_or_from_release():
    distribution = workflow("gateway-distribution.yml")
    assert set(distribution["on"]) == {"workflow_dispatch", "workflow_call"}
    assert not any(
        job.get("uses", "").endswith("/gateway-distribution.yml") for job in workflow("master.yml")["jobs"].values()
    )
    release = workflow("release.yml")["jobs"]
    assert release["gateway-release-build"]["uses"].endswith("/gateway-distribution.yml")
    assert release["gateway-release-verify"]["with"]["published"] is True
