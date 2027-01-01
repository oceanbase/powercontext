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


def test_selected_scopes_have_a_complete_terminal_result_contract():
    main = workflow("master.yml")["jobs"]
    assert RULES["checks"].keys() == RULES["suites"].keys()
    covered = {job for table in ("checks", "nightly_checks") for jobs in RULES[table].values() for job in jobs}
    assert covered | {"quality", "upgrade-release-gate", "ci-result"} <= set(main)
    assert "managed-resource-candidates-linux" in set(main) - set(main["ci-result"]["needs"])
    assert set(main["ci-result"]["needs"]) == set(main) - {"ci-result", "managed-resource-candidates-linux"}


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
    ("repository", "targets", "macos_scopes", "expected_hosted_runners", "linux_selected"),
    [
        ("oceanbase/powercontext", ["linux-x86_64"], "", {}, True),
        (
            "oceanbase/powercontext",
            ["windows-x86_64", "macos-arm64", "macos-x86_64"],
            "",
            {
                "windows-x86_64": "windows-2025",
                "macos-arm64": "powercontext-ci-macos-arm64",
                "macos-x86_64": "macos-15-intel",
            },
            False,
        ),
        (
            "contributor/powercontext",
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
            "oceanbase/powercontext",
            ["windows-x86_64", "macos-arm64", "macos-x86_64"],
            '{"managed_resources":false}',
            {"windows-x86_64": "windows-2025"},
            False,
        ),
        (
            "oceanbase/powercontext",
            None,
            '{"managed_resources":false}',
            {"windows-x86_64": "windows-2025"},
            True,
        ),
        (
            "oceanbase/powercontext",
            None,
            "",
            {
                "windows-x86_64": "windows-2025",
                "macos-arm64": "powercontext-ci-macos-arm64",
                "macos-x86_64": "macos-15-intel",
            },
            True,
        ),
    ],
)
def test_managed_resource_target_selection_preserves_hosted_budget(
    repository, targets, macos_scopes, expected_hosted_runners, linux_selected
):
    selected = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_managed_resource_matrix.py")],
        env={
            **os.environ,
            "GITHUB_REPOSITORY": repository,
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


def test_hosted_macos_jobs_defer_on_non_macos_pr_while_keeping_linux_and_windows_gates():
    main = workflow("master.yml")["jobs"]
    for caller in ("desktop-validation", "managed-resource-candidates", "script-installation", "native-service"):
        assert main[caller]["with"]["macos"] == "${{ needs.quality.outputs.macos }}"

    desktop = workflow("desktop.yml")["jobs"]
    native = workflow("native-service.yml")["jobs"]
    installation = workflow("installation.yml")["jobs"]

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
