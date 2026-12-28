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

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

WORKFLOW = (Path(__file__).parents[1] / ".github" / "workflows" / "e2e-harness.yml").read_text(encoding="utf-8")
WORKFLOW_DATA = yaml.safe_load(WORKFLOW)


def test_supplied_scope_keeps_acceptance_runnable_after_the_detector_is_skipped() -> None:
    jobs = WORKFLOW_DATA["jobs"]
    assert jobs["changes"]["if"] == "${{ inputs.suites == '' }}"
    assert "!cancelled()" in jobs["validate"]["if"]
    assert jobs["acceptance"]["needs"] == "validate"
    # A successful validate job does not clear the skipped ancestor for Actions'
    # implicit success(). Acceptance needs its own status function and success gate.
    assert jobs["acceptance"]["if"] == "${{ !cancelled() && needs.validate.result == 'success' }}"
    assert jobs["acceptance"]["strategy"]["matrix"] == "${{ fromJSON(needs.validate.outputs.matrix) }}"


def run_inline_python(step, env):
    script = step["run"].removeprefix("python3 - <<'PY'\n").removesuffix("PY\n")
    stdout = io.StringIO()
    stderr = io.StringIO()
    saved = {key: os.environ.get(key) for key in env}
    returncode = 0
    try:
        os.environ.update(env)
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                exec(compile(script, "<e2e-workflow>", "exec"), {})  # noqa: S102 -- checked-in workflow script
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


@pytest.mark.parametrize(
    ("suites", "expected"),
    [
        (
            {"harness": True},
            [
                {"database": "sqlite", "replay": True, "native": False},
                {"database": "oceanbase", "replay": True, "native": False},
            ],
        ),
        ({"oceanbase_acceptance": True}, [{"database": "oceanbase", "replay": False, "native": True}]),
        (
            {"harness": True, "oceanbase_acceptance": True},
            [
                {"database": "sqlite", "replay": True, "native": False},
                {"database": "oceanbase", "replay": True, "native": True},
            ],
        ),
    ],
)
@pytest.mark.parametrize("event", ["pull_request", "push", "schedule", "workflow_dispatch"])
def test_acceptance_plan_only_allocates_selected_workers(tmp_path, suites, expected, event):
    step = next(step for step in WORKFLOW_DATA["jobs"]["validate"]["steps"] if step.get("id") == "plan")
    output = tmp_path / "output"
    native = event in {"schedule", "workflow_dispatch"}
    expected = [row for row in expected if native or row["database"] == "sqlite"]
    result = run_inline_python(
        step, {"CI_SUITES": json.dumps(suites), "GITHUB_OUTPUT": str(output), "NATIVE_DATABASES": str(native).lower()}
    )
    if not expected:
        assert result.returncode != 0
        assert not output.exists()
        return
    assert result.returncode == 0, result.stderr
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert json.loads(values["matrix"]) == {"include": expected}
    assert json.loads(values["replay"]) is suites.get("harness", False)


@pytest.mark.parametrize("mode", ["replay", "native", "both"])
@pytest.mark.parametrize("outcome", ["success", "skipped", "failure", "missing"])
def test_acceptance_gate_rejects_unexpected_skips_failures_and_missing_evidence(mode, outcome):
    jobs = WORKFLOW_DATA["jobs"]
    step = next(step for step in jobs["acceptance"]["steps"] if "STEP_RESULTS" in step.get("env", {}))
    plan = {"database": "oceanbase", "replay": mode != "native", "native": mode != "replay"}
    selected = ["oceanbase_setup"]
    if plan["replay"]:
        selected.extend(["acceptance_scenarios", "evidence_scan", "replay_evidence"])
    if plan["native"]:
        selected.extend(["native_acceptance", "native_results"])
    # Unselected work is intentionally skipped. Every selected step is mandatory.
    for target in selected:
        results = {
            name: {"outcome": "success" if name in selected else "skipped"}
            for name in (
                "oceanbase_setup",
                "acceptance_scenarios",
                "evidence_scan",
                "replay_evidence",
                "native_acceptance",
                "native_results",
            )
        }
        if outcome == "missing":
            results.pop(target)
        else:
            results[target]["outcome"] = outcome
        result = run_inline_python(step, {"ACCEPTANCE_PLAN": json.dumps(plan), "STEP_RESULTS": json.dumps(results)})
        assert (result.returncode == 0) is (outcome == "success"), result.stderr
        if outcome != "success":
            assert target in result.stderr


def test_shared_oceanbase_setup_and_evidence_are_independent_of_replay_selection():
    jobs = WORKFLOW_DATA["jobs"]
    steps = {step.get("id"): step for step in jobs["acceptance"]["steps"] if "id" in step}
    assert steps["oceanbase_setup"]["if"] == "matrix.database == 'oceanbase'"
    assert "scripts/oceanbase_ci.py wait" in steps["oceanbase_setup"]["run"]
    assert steps["native_acceptance"]["if"] == "matrix.native"
    assert steps["acceptance_scenarios"]["if"] == "matrix.replay"
    for name in ("evidence_scan", "replay_evidence"):
        assert "matrix.replay" in steps[name]["if"]
    assert steps["native_results"]["if"] == "always() && matrix.native"
    for name in ("native_results", "replay_evidence"):
        assert steps[name]["with"]["if-no-files-found"] == "error"


def test_standalone_harness_retains_formatting_and_full_fallback():
    assert WORKFLOW_DATA[True]["workflow_call"]["inputs"]["preflight-checked"]["default"] is False
    steps = WORKFLOW_DATA["jobs"]["validate"]["steps"]
    lint = next(step for step in steps if step.get("run") == "make harness-lint")
    assert "!inputs.preflight-checked" in lint["if"]
    plan = next(step for step in steps if step.get("id") == "plan")
    assert '\'{"harness":true,"oceanbase_acceptance":true}\'' in plan["env"]["CI_SUITES"]
    main = yaml.safe_load((Path(__file__).parents[1] / ".github/workflows/master.yml").read_text())
    assert main["jobs"]["harness-validation"]["with"]["preflight-checked"] is True
    assert ".oceanbase_acceptance" in main["jobs"]["harness-validation"]["if"]


def test_e2e_scan_keeps_raw_scanner_output_out_of_artifacts_and_uploads_only_on_failure() -> None:
    steps = WORKFLOW_DATA["jobs"]["acceptance"]["steps"]
    diagnostics = next(
        step for step in steps if step.get("with", {}).get("name", "").startswith("e2e-acceptance-diagnostics-")
    )
    assert diagnostics["with"]["path"].endswith("/summary.txt")
    assert "steps.evidence_scan.outcome != 'success'" in diagnostics["if"]
    assert "steps.acceptance_scenarios.outcome != 'success'" in diagnostics["if"]


def test_native_snapshot_precedes_replay_container_teardown() -> None:
    steps = WORKFLOW_DATA["jobs"]["acceptance"]["steps"]
    collect_index = next(i for i, step in enumerate(steps) if "scripts/oceanbase_ci.py collect" in step.get("run", ""))
    replay_index = next(i for i, step in enumerate(steps) if step.get("id") == "acceptance_scenarios")
    upload_index = next(
        i for i, step in enumerate(steps) if "oceanbase-acceptance" in step.get("with", {}).get("path", "")
    )
    # run.sh removes the container before returning, even when replay fails.
    assert collect_index < replay_index < upload_index
    assert steps[collect_index]["if"] == "always() && matrix.database == 'oceanbase'"
    assert "POWERCONTEXT_E2E_OCEANBASE_DIAGNOSTICS" in steps[replay_index]["env"]


@pytest.mark.parametrize(("native", "replay"), [(True, True), (True, False), (False, True)])
def test_oceanbase_acceptance_reserves_time_for_evidence_and_cleanup(native, replay):
    job = WORKFLOW_DATA["jobs"]["acceptance"]

    def oceanbase_minutes(value):
        if isinstance(value, int):
            return value
        match = re.fullmatch(r"\$\{\{ matrix.database == 'oceanbase' && (\d+) \|\| \d+ }}", value)
        assert match, value
        return int(match[1])

    steps = {step.get("id"): step for step in job["steps"] if "id" in step}
    workload = steps["oceanbase_setup"]["timeout-minutes"]
    if native:
        workload += steps["native_acceptance"]["timeout-minutes"]
    if replay:
        workload += oceanbase_minutes(steps["acceptance_scenarios"]["timeout-minutes"])
    # Reserve ten minutes outside the workload, including bounded diagnostics.
    diagnostics = next(step for step in job["steps"] if "scripts/oceanbase_ci.py collect" in step.get("run", ""))
    assert diagnostics["timeout-minutes"] <= 2
    assert workload + 10 <= oceanbase_minutes(job["timeout-minutes"])


@pytest.mark.skipif(sys.platform == "win32", reason="Workflow steps require a POSIX shell")
def test_native_acceptance_survives_fresh_step_shell_and_uploads_its_report(tmp_path, monkeypatch):
    steps = {step.get("id"): step for step in WORKFLOW_DATA["jobs"]["acceptance"]["steps"] if "id" in step}
    commands = tmp_path / "bin"
    commands.mkdir()
    # Execute the actual workflow scripts in separate shells and use the real
    # diagnostic wrapper. Substitute external commands, not the step handoff.
    executable = (
        f"#!{sys.executable}\n"
        + r"""
import json
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
name = Path(sys.argv[0]).name
if name == "timeout":
    while args[0].startswith("--"):
        args.pop(0)
    os.execvp(args[1], args[1:])
if name == "docker":
    if "ps" in args:
        print("shared-oceanbase")
    elif args[0] == "inspect":
        print("127.0.0.1")
elif name == "python":
    if args[:2] == ["scripts/oceanbase_ci.py", "wait"]:
        raise SystemExit(0)
    assert args[:2] == ["scripts/oceanbase_ci.py", "run"], args
    container = args[args.index("--container") + 1]
    deadline = float(args[args.index("--timeout") + 1])
    assert container == "shared-oceanbase", container
    assert 0 < deadline <= 3450, deadline
    Path(os.environ["RUNNER_TEMP"], "invocation.json").write_text(json.dumps(args))
    os.execv(sys.executable, [sys.executable, *args])
elif name == "uv":
    if "pytest" in args:
        path = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--junitxml=")))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="native"/></testsuite>')
    else:
        script = sys.stdin.read()
        if "ET.parse" in script:
            raise SystemExit(subprocess.run([sys.executable, "-c", script]).returncode)
        # Version query requires the external database, omitted in this boundary test.
        assert "OceanBaseConfig" in script
"""
    )
    for name in ("docker", "timeout", "python", "uv"):
        path = commands / name
        path.write_text(executable, encoding="utf-8")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{commands}{os.pathsep}{os.defpath}")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("POWERCONTEXT_E2E_OUTPUT", str(tmp_path / "replay"))
    monkeypatch.setenv("GITHUB_ENV", str(tmp_path / "env"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.delenv("container_id", raising=False)
    monkeypatch.delenv("native_deadline", raising=False)
    root = Path(__file__).parents[1]
    setup = subprocess.run(
        ["/bin/bash", "-e", "-o", "pipefail", "-c", steps["oceanbase_setup"]["run"]],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert setup.returncode == 0, setup.stderr
    outputs = dict(line.split("=", 1) for line in (tmp_path / "outputs").read_text().splitlines())
    env = dict(os.environ)
    env.update(line.split("=", 1) for line in (tmp_path / "env").read_text().splitlines())
    for key, value in steps["native_acceptance"].get("env", {}).items():
        match = re.fullmatch(r"\$\{\{ steps.oceanbase_setup.outputs.(\w+) }}", value)
        assert match, value
        env[key] = outputs[match[1]]
    native = subprocess.run(
        ["/bin/bash", "-e", "-o", "pipefail", "-c", steps["native_acceptance"]["run"]],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert native.returncode == 0, native.stdout + native.stderr
    assert "OceanBase Atomic Memory, HTTP and archive results:" in native.stdout
    invocation = json.loads((tmp_path / "invocation.json").read_text())
    report = Path(steps["native_results"]["with"]["path"].replace("${{ runner.temp }}", str(tmp_path)))
    assert f"--junitxml={report}" in invocation
    assert report.is_file()


@pytest.mark.parametrize(
    ("proxy_settings", "expected"),
    [
        ({}, ""),
        ({"HTTPS_PROXY": "http://runner.invalid:7890"}, "http://runner.invalid:7890"),
        ({"HTTP_PROXY": "http://runner.invalid:7890"}, "http://runner.invalid:7890"),
        ({"https_proxy": "http://runner.invalid:7890"}, "http://runner.invalid:7890"),
        ({"http_proxy": "http://runner.invalid:7890"}, "http://runner.invalid:7890"),
        (
            {
                "POWERCONTEXT_E2E_AGENT_PROXY_URL": "http://user:secret@task-proxy.invalid:3128",
                "HTTPS_PROXY": "http://runner.invalid:7890",
            },
            "http://user:secret@task-proxy.invalid:3128",
        ),
    ],
)
def test_acceptance_passes_the_outbound_proxy_to_the_harness_without_printing_it(
    tmp_path: Path, proxy_settings: dict[str, str], expected: str
) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is required to execute the acceptance workflow step")
    steps = WORKFLOW_DATA["jobs"]["acceptance"]["steps"]
    command = next(step["run"] for step in steps if step.get("id") == "acceptance_scenarios")
    make = tmp_path / "make"
    make.write_text(
        '#!/bin/sh\nset -eu\n[ "$*" = harness-compose-acceptance ]\n'
        'printf %s "$POWERCONTEXT_E2E_AGENT_PROXY_URL" > "$PROXY_RESULT"\n',
        encoding="utf-8",
    )
    make.chmod(0o755)
    result_path = tmp_path / "proxy.txt"
    env = {key: value for key, value in os.environ.items() if "proxy" not in key.lower()}
    env.update(proxy_settings)
    env["PROXY_RESULT"] = result_path.name
    # Bash resolves its working directory and PATH syntax on both POSIX and Git Bash.
    command = 'export PATH="$PWD:$PATH"\n' + command

    result = subprocess.run(
        [bash, "-e", "-c", command], cwd=tmp_path, env=env, capture_output=True, text=True, check=True
    )

    assert result_path.read_text(encoding="utf-8") == expected
    assert not result.stdout
    assert not result.stderr
