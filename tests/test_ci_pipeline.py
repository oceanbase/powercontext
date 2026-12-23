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

import contextlib
import functools
import io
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
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("POWERCONTEXT_MACOS_RETRY_DELAY_SECONDS", "0")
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


@functools.cache
def workflow(name):
    result = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
    result["on"] = result.pop(True)
    return result


def _run_inline_python(script: str, env: dict[str, str]) -> SimpleNamespace:
    stdout = io.StringIO()
    stderr = io.StringIO()
    saved = {key: os.environ.get(key) for key in env}
    returncode = 0
    try:
        os.environ.update(env)
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                exec(compile(script, "<ci-workflow>", "exec"), {})  # noqa: S102 -- checked-in workflow script
            except SystemExit as exc:
                if exc.code is None:
                    returncode = 0
                elif isinstance(exc.code, int):
                    returncode = exc.code
                else:
                    stderr.write(f"{exc.code}\n")
                    returncode = 1
    finally:
        for key, previous in saved.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous
    return SimpleNamespace(returncode=returncode, stdout=stdout.getvalue(), stderr=stderr.getvalue())


def _ci_result_script() -> str:
    script = workflow("master.yml")["jobs"]["ci-result"]["steps"][0]["run"]
    return script.split("<<'PYTHON'\n", 1)[1].rsplit("PYTHON", 1)[0]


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
    for path in (
        "tests/e2e/test_zcode_service_chain.py",
        "tests/e2e/test_artifact_supervisor_real.py",
        "tests/e2e/test_local_model_persistence_e2e.py",
    ):
        assert f"--ignore={path}" in pytest_commands[0]
        assert path in pytest_commands[1]
    assert "-n 0" in pytest_commands[1]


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
    assert license_check["with"].get("mode") == "check"
    for step in (selection, license_check, upgrade_policy, quality, contract):
        assert not step.get("continue-on-error")
        assert "if" not in step  # A preceding failure prevents further admission work.
    assert {"suites", "macos", "test-matrix", "required-jobs"} <= set(preflight["outputs"])
    assert {"suites", "macos", "test-matrix", "required-jobs"} <= set(
        workflow("ci-changes.yml")["on"]["workflow_call"]["outputs"]
    )
    for name, job in jobs.items():
        if name not in {"quality", "ci-result"}:
            assert "quality" in job["needs"]
            assert "needs.quality.result == 'success'" in job["if"]


def test_website_browser_regressions_require_the_export_and_preserve_evidence():
    steps = workflow("master.yml")["jobs"]["check-website"]["steps"]
    build = next(step for step in steps if step.get("run") == "make docs-test")
    browser = next(step for step in steps if step.get("uses") == "./.github/actions/setup-playwright")
    regressions = next(step for step in steps if "test_homepage_browser.py" in step.get("run", ""))
    assert steps.index(build) < steps.index(browser) < steps.index(regressions)
    assert regressions["env"]["POWERCONTEXT_TEST_HOMEPAGE_BROWSER"] == "1"
    for step in (build, browser, regressions):
        assert "if" not in step
        assert not step.get("continue-on-error")
    report = next(
        step
        for step in steps
        if step.get("uses") == "./.github/actions/upload-ci-diagnostics"
        and "trace.zip" in step.get("with", {}).get("path", "")
    )
    assert "!cancelled()" in report["if"]
    assert {"trace.zip", "homepage.png", "homepage-browser.xml"} <= {
        Path(path).name for path in report["with"]["path"].splitlines()
    }


def test_installation_roles_use_only_two_python_runners():
    job = workflow("master.yml")["jobs"]["isolated-installations"]
    assert job["strategy"]["matrix"] == {"python-version": ["3.11", "3.14"]}
    build = [step for step in job["steps"] if "build --wheel" in step.get("run", "")]
    assert len(build) == 1
    verify = next(step for step in job["steps"] if "ci_installation_roles.py" in step.get("run", ""))
    assert not verify.get("continue-on-error")
    assert "if" not in verify
    reports = next(step for step in job["steps"] if "summary.json" in step.get("with", {}).get("path", ""))
    assert reports["if"] == "always()"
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
        assert "inputs.suites == ''" in child["jobs"]["changes"]["if"]
        for child_job in child["jobs"].values():
            if "needs.changes.result" in child_job.get("if", ""):
                assert "(inputs.suites == '' && needs.changes.result != 'success')" in child_job["if"]
                assert "fromJSON(inputs.suites || needs.changes.outputs.suites || '{}')" in child_job["if"]


@pytest.mark.parametrize(
    ("targets", "macos_scopes", "expected_hosted_runners", "linux_selected"),
    [
        (["linux-x86_64"], "", {}, True),
        (
            ["windows-x86_64", "macos-arm64", "macos-x86_64"],
            "",
            {
                "windows-x86_64": "windows-2025",
                "macos-arm64": "macos-15",
                "macos-x86_64": "macos-15-intel",
            },
            False,
        ),
        (
            ["windows-x86_64", "macos-arm64", "macos-x86_64"],
            '{"managed_resources":false}',
            {"windows-x86_64": "windows-2025"},
            False,
        ),
        (
            None,
            '{"managed_resources":false}',
            {"windows-x86_64": "windows-2025"},
            True,
        ),
        (
            None,
            "",
            {
                "windows-x86_64": "windows-2025",
                "macos-arm64": "macos-15",
                "macos-x86_64": "macos-15-intel",
            },
            True,
        ),
    ],
)
def test_managed_resource_target_selection_preserves_hosted_budget(
    targets, macos_scopes, expected_hosted_runners, linux_selected
):
    selected = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_managed_resource_matrix.py")],
        env={
            **os.environ,
            "TARGETS": json.dumps(targets) if targets is not None else "",
            "MACOS_SCOPES": macos_scopes,
        },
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


def test_managed_resource_workflow_budget_and_linux_optionality():
    main = workflow("master.yml")["jobs"]
    assert main["managed-resource-candidates"]["with"]["targets"] == '["windows-x86_64","macos-arm64","macos-x86_64"]'
    assert main["managed-resource-candidates-linux"]["with"]["targets"] == '["linux-x86_64"]'
    assert (
        main["managed-resource-candidates"]["with"]["concurrency_suffix"]
        != (main["managed-resource-candidates-linux"]["with"]["concurrency_suffix"])
    )
    assert "managed-resource-candidates-linux" not in main["ci-result"]["needs"]
    assert main["ci-result"]["needs"].count("managed-resource-candidates") == 1

    managed = workflow("managed-resource-candidates.yml")
    jobs = managed["jobs"]
    select_step = next(step for step in jobs["select-targets"]["steps"] if step.get("id") == "select")
    assert "ci_managed_resource_matrix.py" in select_step["run"]
    assert "inputs.targets" in select_step["env"]["TARGETS"]
    assert "inputs.macos" in select_step["env"]["MACOS_SCOPES"]
    assert "inputs.concurrency_suffix" in managed["concurrency"]["group"]
    assert jobs["candidate"]["strategy"]["fail-fast"] is False
    assert jobs["candidate"]["strategy"]["max-parallel"] == 2
    assert jobs["candidate-linux"]["strategy"]["fail-fast"] is False
    assert "max-parallel" not in jobs["candidate-linux"]["strategy"]
    assert all(row["optional"] is True for row in jobs["candidate-linux"]["strategy"]["matrix"]["include"])
    for name, output in (("candidate", "hosted-selected"), ("candidate-linux", "linux-selected")):
        job = jobs[name]
        assert job["continue-on-error"] == "${{ matrix.optional }}"
        assert "matrix.target" not in job["if"]
        assert f"needs.select-targets.outputs.{output} == 'true'" in job["if"]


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
    required = ["quality", "upgrade-release-gate", "managed-resource-candidates"]
    results = {job: {"result": "success"} for job in required}
    # The optional caller is intentionally absent because GitHub only exposes
    # jobs listed in ci-result.needs to the terminal aggregation script.
    run = _run_inline_python(_ci_result_script(), {"RESULTS": json.dumps(results), "REQUIRED": json.dumps(required)})
    assert run.returncode == 0, run.stdout + run.stderr


def test_linux_desktop_optionality_debian_contract_and_clean_cache():
    desktop = workflow("desktop.yml")["jobs"]
    native = workflow("native-service.yml")["jobs"]

    assert desktop["linux"]["continue-on-error"] is True
    for required_job in (
        desktop["windows"],
        desktop["macos"],
        native["linux-systemd-user"],
        native["macos-launchagent"],
        native["windows-task-scheduler"],
    ):
        assert "continue-on-error" not in required_job

    linux_steps = desktop["linux"]["steps"]
    assert any("--bundles deb" in s.get("run", "") and "tauri.linux.conf.json" in s.get("run", "") for s in linux_steps)
    assert any("desktop_linux_package.py" in s.get("run", "") for s in linux_steps)
    upload = next(s for s in linux_steps if s.get("uses", "").startswith("actions/upload-artifact@"))
    assert "desktop/.artifacts/linux-package-evidence.json" in upload["with"]["path"]
    assert upload["with"]["include-hidden-files"] is True

    candidate = workflow("desktop-candidate.yml")["jobs"]["native"]
    linux_row = next(row for row in candidate["strategy"]["matrix"]["include"] if row["target"] == "linux-x86_64")
    assert linux_row["optional"] is True
    assert linux_row["runner"] == "powercontext-ci-standard"
    assert candidate["continue-on-error"] == "${{ matrix.optional }}"
    candidate_steps = candidate["steps"]
    assert any(
        "--bundles deb" in s.get("run", "") and "tauri.linux.conf.json" in s.get("run", "") for s in candidate_steps
    )
    assert any("desktop_linux_package.py" in s.get("run", "") for s in candidate_steps)
    linux_only = [s for s in candidate_steps if s.get("if") == "matrix.target == 'linux-x86_64'"]
    rust_cache = next(s for s in linux_only if s.get("uses") == "./.github/actions/setup-rust-cache")
    assert rust_cache["with"]["workspaces"] == ""
    assert any(s.get("uses") == "./.github/actions/setup-cargo-mirror" for s in linux_only)
    assert any("ci_python_mirror.py sync --locked" in s.get("run", "") for s in candidate_steps)
    assert any("pnpm install --frozen-lockfile" in s.get("run", "") for s in candidate_steps)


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
    required = ["quality", "upgrade-release-gate", "harness-validation", "script-installation"]
    results = {job: {"result": "success"} for job in required}
    results[selected_job]["result"] = selected_result
    results["desktop-validation"] = {"result": unselected_result}
    run = _run_inline_python(_ci_result_script(), {"RESULTS": json.dumps(results), "REQUIRED": json.dumps(required)})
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
    result = _run_inline_python(_ci_result_script(), {"RESULTS": json.dumps(results), "REQUIRED": json.dumps(required)})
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


def test_hosted_macos_jobs_defer_on_runtime_pr_while_keeping_linux_and_windows_gates():
    main = workflow("master.yml")["jobs"]
    for caller in ("desktop-validation", "managed-resource-candidates", "script-installation", "native-service"):
        assert main[caller]["with"]["macos"] == "${{ needs.quality.outputs.macos }}"

    desktop = workflow("desktop.yml")["jobs"]
    native = workflow("native-service.yml")["jobs"]
    installation = workflow("installation.yml")["jobs"]
    assert installation["installation"]["strategy"]["matrix"]["os"] == ["ubuntu-latest", "windows-latest"]
    assert installation["installation-macos"]["runs-on"] == "macos-latest"
    assert installation["installation"]["steps"] == installation["installation-macos"]["steps"]
    for required_job in (installation["installation"], installation["installation-macos"]):
        assert "continue-on-error" not in required_job

    def resolve(
        expression, *, suites_input, macos_input, changes_result="skipped", changes_suites="", changes_macos=""
    ):
        source = expression.strip().removeprefix("${{").removesuffix("}}")
        source = re.sub(r"!(?!=)", "not ", source).replace("&&", " and ").replace("||", " or ").strip()
        return bool(
            eval(  # noqa: S307 -- trusted repository expressions with fixed contexts and no builtins
                f"({source})",
                {"__builtins__": {}},
                {
                    "inputs": SimpleNamespace(suites=suites_input, macos=macos_input),
                    "needs": SimpleNamespace(
                        changes=SimpleNamespace(
                            result=changes_result,
                            outputs=SimpleNamespace(suites=changes_suites, macos=changes_macos),
                        ),
                    ),
                    "cancelled": lambda: False,
                    "fromJSON": lambda value: json.loads(value, object_hook=lambda obj: SimpleNamespace(**obj)),
                },
            )
        )

    all_suites = json.dumps(dict.fromkeys(RULES["suites"], True))
    deferred_macos = json.dumps(dict.fromkeys(RULES["macos"], False))
    enabled_macos = json.dumps(dict.fromkeys(RULES["macos"], True))

    for job in (
        desktop["windows"],
        desktop["linux"],
        native["linux-systemd-user"],
        native["windows-task-scheduler"],
        installation["installation"],
    ):
        assert resolve(job["if"], suites_input=all_suites, macos_input=deferred_macos) is True

    for job in (desktop["macos"], native["macos-launchagent"], installation["installation-macos"]):
        assert resolve(job["if"], suites_input=all_suites, macos_input=deferred_macos) is False
        assert resolve(job["if"], suites_input=all_suites, macos_input=enabled_macos) is True
        assert resolve(job["if"], suites_input="", macos_input="", changes_result="skipped") is True
        assert (
            resolve(
                job["if"],
                suites_input="",
                macos_input="",
                changes_result="success",
                changes_suites=all_suites,
                changes_macos=deferred_macos,
            )
            is False
        )
