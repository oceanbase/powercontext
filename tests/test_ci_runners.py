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

"""Reject accidental hosted Linux routing before new CI jobs are merged."""

from __future__ import annotations

import itertools
import json
import shutil
import subprocess
import sys
from pathlib import Path

import check_ci_runners
import pytest
import yaml

ROOT = Path(__file__).parents[1]


@pytest.fixture
def repository(tmp_path):
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / ".github/ci-runners.toml").write_text(
        'repository = "oceanbase/powercontext"\n'
        "internal_runners = [\n"
        '  "powercontext-ci-light",\n'
        '  "powercontext-ci-python",\n'
        '  "powercontext-ci-standard",\n'
        '  "powercontext-ci-macos-arm64",\n'
        "]\n"
    )
    return tmp_path


def workflow(root, jobs, *, name="example.yml", triggers=None, directory="workflows"):
    path = root / ".github" / directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"on": triggers or "pull_request", "jobs": jobs}, sort_keys=False))
    return path


def errors(root):
    return "\n".join(check_ci_runners.check_repository(root))


@pytest.mark.parametrize(
    "runner",
    [
        "powercontext-ci-light",
        "powercontext-ci-python",
        "powercontext-ci-standard",
        "powercontext-ci-macos-arm64",
    ],
)
def test_existing_internal_pools_are_accepted(repository, runner):
    workflow(repository, {"test": {"runs-on": runner}})
    assert not errors(repository)


@pytest.mark.parametrize("runner", ["ubuntu-latest", "ubuntu-24.04", "ubuntu-22.04-arm"])
def test_new_hosted_linux_job_reports_location_and_guidance(repository, runner):
    workflow(repository, {"added-test": {"runs-on": runner}})
    result = errors(repository)
    assert "example.yml" in result and "added-test" in result and runner in result
    assert "ci-scope.md" in result and "internal" in result


@pytest.mark.parametrize("runner", ["windows-latest", "windows-2025", "macos-15", "macos-15-intel"])
def test_native_windows_and_macos_are_accepted(repository, runner):
    workflow(repository, {"native": {"runs-on": runner}})
    assert not errors(repository)


@pytest.mark.parametrize("runner", ["powercontext-ci-typo", "${{ vars.RUNNER }}", ["self-hosted", "linux"]])
def test_unknown_routing_is_not_silently_accepted(repository, runner):
    workflow(repository, {"unknown": {"runs-on": runner}})
    assert "unknown" in errors(repository)


def test_linux_row_in_os_matrix_is_rejected(repository):
    workflow(
        repository,
        {"native": {"strategy": {"matrix": {"os": ["macos-15", "ubuntu-latest"]}}, "runs-on": "${{ matrix.os }}"}},
    )
    result = errors(repository)
    assert "ubuntu-latest" in result and "native" in result


def test_linux_os_name_can_map_to_internal_pool(repository):
    workflow(
        repository,
        {
            "native": {
                "strategy": {"matrix": {"os": ["macos-15", "windows-2025", "ubuntu-latest"]}},
                "runs-on": "${{ matrix.os == 'ubuntu-latest' && 'powercontext-ci-light' || matrix.os }}",
            }
        },
    )
    assert not errors(repository)


def test_include_rows_and_exclusions_follow_effective_matrix(repository):
    workflow(
        repository,
        {
            "native": {
                "strategy": {
                    "matrix": {
                        "os": ["ubuntu-latest", "macos-15"],
                        "exclude": [{"os": "ubuntu-latest"}],
                        "include": [{"os": "windows-2025"}],
                    }
                },
                "runs-on": "${{ matrix.os }}",
            }
        },
    )
    assert not errors(repository)
    workflow(
        repository,
        {
            "native": {
                "strategy": {"matrix": {"include": [{"runner": "ubuntu-latest"}]}},
                "runs-on": "${{ matrix.runner }}",
            }
        },
    )
    assert "ubuntu-latest" in errors(repository)


def test_dynamically_sized_work_is_allowed_when_runner_is_fixed(repository):
    workflow(
        repository,
        {
            "test": {
                "strategy": {"matrix": "${{ fromJSON(needs.plan.outputs.matrix) }}"},
                "runs-on": "powercontext-ci-python",
            }
        },
    )
    assert not errors(repository)


def test_unregistered_dynamic_runner_source_cannot_pass(repository):
    workflow(
        repository,
        {
            "test": {
                "strategy": {"matrix": "${{ fromJSON(needs.plan.outputs.matrix) }}"},
                "runs-on": "${{ matrix.runner }}",
            }
        },
    )
    result = errors(repository)
    assert "test" in result and "dynamic" in result


def test_reusable_boolean_input_cannot_hide_hosted_branch(repository):
    workflow(
        repository,
        {"test": {"runs-on": "${{ inputs.internal_runner && 'powercontext-ci-standard' || 'ubuntu-24.04' }}"}},
        name="reusable.yml",
        triggers={"workflow_call": {"inputs": {"internal_runner": {"type": "boolean", "default": True}}}},
    )
    workflow(repository, {"call": {"uses": "./.github/workflows/reusable.yml", "with": {"internal_runner": False}}})
    assert "reusable.yml" in errors(repository) and "ubuntu-24.04" in errors(repository)


def test_reusable_string_runner_input_checks_actual_callers(repository):
    workflow(
        repository,
        {"test": {"runs-on": "${{ inputs.runner }}"}},
        name="reusable.yml",
        triggers={"workflow_call": {"inputs": {"runner": {"type": "string", "required": True}}}},
    )
    workflow(
        repository, {"call": {"uses": "./.github/workflows/reusable.yml", "with": {"runner": "powercontext-ci-light"}}}
    )
    assert not errors(repository)
    workflow(repository, {"call": {"uses": "./.github/workflows/reusable.yml", "with": {"runner": "ubuntu-latest"}}})
    assert "ubuntu-latest" in errors(repository)


def test_omitted_reusable_string_input_uses_empty_default(repository):
    workflow(
        repository,
        {"test": {"runs-on": "${{ inputs.pool == 'internal' && 'powercontext-ci-light' || 'ubuntu-latest' }}"}},
        name="reusable.yml",
        triggers={"workflow_call": {"inputs": {"pool": {"type": "string"}}}},
    )
    workflow(
        repository,
        {
            "explicit": {"uses": "./.github/workflows/reusable.yml", "with": {"pool": "internal"}},
            "default": {"uses": "./.github/workflows/reusable.yml"},
        },
    )
    assert "ubuntu-latest" in errors(repository)


def test_manual_input_cannot_overwrite_called_workflow_default(repository):
    workflow(
        repository,
        {"test": {"runs-on": "${{ inputs.pool == 'internal' && 'powercontext-ci-light' || 'ubuntu-latest' }}"}},
        name="reusable.yml",
        triggers={
            "workflow_call": {"inputs": {"pool": {"type": "string", "default": "external"}}},
            "workflow_dispatch": {
                "inputs": {"pool": {"type": "choice", "options": ["internal"], "default": "internal"}}
            },
        },
    )
    workflow(repository, {"call": {"uses": "./.github/workflows/reusable.yml"}})
    assert "ubuntu-latest" in errors(repository)


def test_free_form_manual_runner_input_is_not_validated_from_default_only(repository):
    workflow(
        repository,
        {"test": {"runs-on": "${{ inputs.pool == 'internal' && 'powercontext-ci-light' || 'ubuntu-latest' }}"}},
        triggers={"workflow_dispatch": {"inputs": {"pool": {"type": "string", "default": "internal"}}}},
    )
    assert "choice" in errors(repository)


def test_push_does_not_inherit_manual_runner_input_defaults(repository):
    workflow(
        repository,
        {"test": {"runs-on": "${{ inputs.pool == 'internal' && 'powercontext-ci-light' || 'ubuntu-latest' }}"}},
        triggers={
            "push": None,
            "workflow_dispatch": {
                "inputs": {"pool": {"type": "choice", "options": ["internal"], "default": "internal"}}
            },
        },
    )
    assert "ubuntu-latest" in errors(repository)


@pytest.mark.parametrize("event", ["repository_dispatch", "merge_group", "pull_request_target"])
def test_new_trigger_cannot_hide_a_hosted_route(repository, event):
    workflow(
        repository,
        {
            "test": {
                "runs-on": "${{ github.event_name == '" + event + "' && 'ubuntu-24.04' || 'powercontext-ci-light' }}"
            }
        },
        triggers=event,
    )
    assert "ubuntu-24.04" in errors(repository)


def test_reusable_workflow_inherits_callers_trigger_for_routing(repository):
    workflow(
        repository,
        {
            "test": {
                "runs-on": "${{ github.event_name == 'repository_dispatch' && 'ubuntu-24.04' || 'powercontext-ci-light' }}"
            }
        },
        name="reusable.yml",
        triggers="workflow_call",
    )
    workflow(repository, {"call": {"uses": "./.github/workflows/reusable.yml"}}, triggers="repository_dispatch")
    assert "ubuntu-24.04" in errors(repository)


def test_unreachable_event_branch_is_not_a_routing_violation(repository):
    workflow(
        repository,
        {
            "test": {
                "runs-on": "${{ github.event_name == 'repository_dispatch' && 'ubuntu-24.04' || 'powercontext-ci-light' }}"
            }
        },
        triggers="push",
    )
    assert not errors(repository)


def test_independent_fork_fallback_does_not_redirect_upstream_fork_pr(repository):
    workflow(
        repository,
        {
            "test": {
                "runs-on": "${{ github.repository == 'oceanbase/powercontext' && 'powercontext-ci-light' || 'ubuntu-latest' }}"
            }
        },
    )
    assert not errors(repository)
    workflow(
        repository,
        {
            "test": {
                "runs-on": "${{ github.event.pull_request.head.repo.fork && 'ubuntu-latest' || 'powercontext-ci-light' }}"
            }
        },
    )
    assert "ubuntu-latest" in errors(repository)


def test_separate_job_can_provide_independent_fork_fallback(repository):
    workflow(
        repository,
        {
            "internal": {"if": "github.repository == 'oceanbase/powercontext'", "runs-on": "powercontext-ci-light"},
            "fork": {"if": "github.repository != 'oceanbase/powercontext'", "runs-on": "ubuntu-latest"},
        },
    )
    assert not errors(repository)


def test_expression_arrays_follow_actions_truthiness(repository):
    workflow(repository, {"test": {"runs-on": "${{ fromJSON('[]') && 'ubuntu-latest' || 'powercontext-ci-light' }}"}})
    assert "ubuntu-latest" in errors(repository)


def test_implicit_expression_coercion_cannot_pass_as_internal(repository):
    workflow(repository, {"test": {"runs-on": "${{ '0' == false && 'ubuntu-latest' || 'powercontext-ci-light' }}"}})
    assert "matching types" in errors(repository)


def test_exception_matches_one_job_runner_and_matrix_target(repository):
    with (repository / ".github/ci-runners.toml").open("a") as stream:
        stream.write(
            '\n[[hosted_exceptions]]\nworkflow = ".github/workflows/example.yml"\n'
            'job = "native"\nrunner = "ubuntu-22.04-arm"\nmatrix = {target = "arm64"}\n'
            'reason = "This target requires native ARM64 execution."\nevidence = "docs/en/development/ci-scope.md"\n'
        )
    workflow(
        repository,
        {
            "native": {
                "strategy": {"matrix": {"include": [{"target": "arm64", "runner": "ubuntu-22.04-arm"}]}},
                "runs-on": "${{ matrix.runner }}",
            }
        },
    )
    assert not errors(repository)
    workflow(repository, {"new": {"runs-on": "ubuntu-22.04-arm"}}, name="new.yml")
    assert "new.yml" in errors(repository)


def test_copied_example_is_checked_by_same_policy(repository):
    workflow(repository, {"example": {"runs-on": "ubuntu-latest"}}, directory="ci-examples")
    assert ".github/ci-examples/example.yml" in errors(repository)


def test_exception_without_capability_evidence_is_rejected(repository):
    with (repository / ".github/ci-runners.toml").open("a") as stream:
        stream.write(
            '\n[[hosted_exceptions]]\nworkflow = ".github/workflows/example.yml"\njob = "test"\nrunner = "ubuntu-latest"\n'
        )
    workflow(repository, {"test": {"runs-on": "ubuntu-latest"}})
    assert "reason" in errors(repository) or "evidence" in errors(repository)


def install_managed_selector(repository):
    scripts = repository / "scripts"
    scripts.mkdir(exist_ok=True)
    shutil.copyfile(ROOT / "scripts/ci_managed_resource_matrix.py", scripts / "ci_managed_resource_matrix.py")
    return workflow(
        repository,
        {
            "select-targets": {
                "runs-on": "powercontext-ci-light",
                "outputs": {"hosted-matrix": "${{ steps.select.outputs.hosted-matrix }}"},
                "steps": [
                    {
                        "id": "select",
                        "env": {"TARGETS": "${{ inputs.targets }}"},
                        "run": 'python3 scripts/ci_managed_resource_matrix.py >> "$GITHUB_OUTPUT"',
                    }
                ],
            },
            "candidate": {
                "needs": ["select-targets"],
                "strategy": {"matrix": "${{ fromJSON(needs.select-targets.outputs.hosted-matrix) }}"},
                "runs-on": "${{ matrix.runner }}",
            },
        },
        name="managed-resource-candidates.yml",
    )


def test_registered_generator_is_checked_from_real_output(repository):
    install_managed_selector(repository)
    assert not errors(repository)
    helper = repository / "scripts/ci_managed_resource_matrix.py"
    helper.write_text(helper.read_text().replace('"macos-15-intel"', '"ubuntu-latest"'))
    assert "ubuntu-latest" in errors(repository)


def test_dynamic_generator_checks_selected_subsets_not_only_default(repository):
    install_managed_selector(repository)
    helper = repository / "scripts/ci_managed_resource_matrix.py"
    helper.write_text(
        helper.read_text().replace(
            '    hosted = [row for row in rows if row["target"] in selected]',
            '    if selected == {"macos-arm64"}:\n'
            '        rows[1]["runner"] = "ubuntu-latest"\n'
            '    hosted = [row for row in rows if row["target"] in selected]',
        )
    )
    assert "ubuntu-latest" in errors(repository)


def test_changed_dynamic_producer_cannot_reuse_old_validation(repository):
    path = install_managed_selector(repository)
    data = yaml.safe_load(path.read_text())
    data["jobs"]["select-targets"]["steps"][0]["run"] = "echo 'hosted-matrix=unvalidated' >> $GITHUB_OUTPUT"
    path.write_text(yaml.safe_dump(data))
    assert "dynamic" in errors(repository)


def test_managed_selector_preserves_all_target_subsets():
    from ci_managed_resource_matrix import select_targets

    targets = ["linux-x86_64", "windows-x86_64", "macos-arm64", "macos-x86_64"]
    for size in range(1, len(targets) + 1):
        for selected in itertools.combinations(targets, size):
            result = select_targets(json.dumps(selected))
            assert {row["target"] for row in result["hosted-matrix"]["include"]} == set(selected) - {"linux-x86_64"}
            assert result["linux-selected"] == ("linux-x86_64" in selected)
            assert result["hosted-selected"] == bool(set(selected) - {"linux-x86_64"})
    assert select_targets("") == select_targets(json.dumps(targets))
    fork_rows = {
        row["target"]: row["runner"]
        for row in select_targets("", repository="contributor/powercontext")["hosted-matrix"]["include"]
    }
    assert fork_rows["macos-arm64"] == "macos-15"
    for invalid in ("[]", '["invalid"]', '"linux-x86_64"', "{}"):
        with pytest.raises(ValueError):
            select_targets(invalid)


def test_ordinary_macos_arm64_jobs_use_internal_pool_with_fork_fallback():
    documents = check_ci_runners.load_workflows(ROOT)
    upstream = {"github.repository": "oceanbase/powercontext"}
    fork = {"github.repository": "contributor/powercontext"}

    desktop_runs_on = documents[".github/workflows/desktop.yml"]["jobs"]["macos"]["runs-on"]
    assert (
        check_ci_runners.resolve(desktop_runs_on, {**upstream, "matrix.runner": "macos-15"})
        == "powercontext-ci-macos-arm64"
    )
    assert check_ci_runners.resolve(desktop_runs_on, {**fork, "matrix.runner": "macos-15"}) == "macos-15"
    assert (
        check_ci_runners.resolve(desktop_runs_on, {**upstream, "matrix.runner": "macos-15-intel"}) == "macos-15-intel"
    )

    for workflow_path, job_name in (
        (".github/workflows/installation.yml", "installation-macos"),
        (".github/workflows/native-service.yml", "macos-launchagent"),
    ):
        runs_on = documents[workflow_path]["jobs"][job_name]["runs-on"]
        assert check_ci_runners.resolve(runs_on, upstream) == "powercontext-ci-macos-arm64"
        assert check_ci_runners.resolve(runs_on, fork) == "macos-latest"


def test_cli_reports_violation_as_nonzero(repository):
    workflow(repository, {"bad": {"runs-on": "ubuntu-latest"}})
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/check_ci_runners.py"), "--root", str(repository)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "example.yml" in result.stderr and "bad" in result.stderr
