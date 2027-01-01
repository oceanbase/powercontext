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

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import ci_changes
import pytest
import yaml
from ci_changes import select_suites

ROOT = Path(__file__).parents[1]
RULES = tomllib.loads((ROOT / ".github/ci-paths.toml").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["docs/zh/docs/quickstart.md"], {"website", "docs_tests"}),
        (["docs/en/rfcs/0001_design.md", "README_CN.md"], {"website", "docs_tests"}),
        (["website/src/app/page.tsx"], {"website"}),
        (["website/public/install.sh"], {"website", "script_installation"}),
        (["website/public/install.ps1"], {"website", "script_installation"}),
        ([".github/workflows/installation.yml"], {"script_installation"}),
        ([".github/workflows/gateway-distribution.yml"], {"tests"}),
        (["scripts/gateway_distribution.py"], {"tests"}),
        (["tests/e2e/gateway_distribution_smoke.py"], {"tests"}),
        (["gateway/crates/pc-gateway-app/src/main.rs"], {"gateway"}),
        (["tests/e2e/gateway_core_process.py"], {"tests", "gateway"}),
        (["tests/e2e/gateway_process_fixture.py"], {"tests", "gateway"}),
        (["tests/e2e/test_gateway_process_fixture.py"], {"tests", "gateway"}),
        (["tests/evaluation/gateway/benchmark.py"], {"tests", "gateway"}),
        (["tests/evaluation/gateway/test_benchmark.py"], {"tests", "gateway"}),
        (["tests/test_installation_contract.py"], {"tests", "script_installation"}),
        (["tests/native/test_installation.py"], {"tests", "native", "script_installation"}),
        (["tests/native/test_install_sources.py"], {"tests", "native", "script_installation"}),
        (["tests/e2e/test_blog_site.py"], {"website", "tests"}),
        (["tests/e2e/test_homepage_browser.py"], {"website", "tests"}),
        (["AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md"], set()),
        ([".github/workflows/AGENTS.md"], set()),
        ([".github/ci-examples/README.md"], set()),
        (
            [
                "AGENTS.md",
                ".github/workflows/AGENTS.md",
                ".github/ci-examples/README.md",
                "docs/en/development/ci-scope.md",
                "docs/zh/development/ci-scope.md",
            ],
            {"website", "docs_tests"},
        ),
        ([".github/workflows/AGENTS.md", ".github/workflows/gateway.yml"], {"gateway"}),
        ([".github/ci-examples/README.md", "integrations/opencode/package.json"], {"tests", "opencode"}),
        (["deploy/helm/powercontext/templates/deployments.yaml"], {"helm"}),
        (["deploy/helm/powercontext/README.md"], {"helm"}),
        (["tests/test_helm_chart.py"], {"tests", "helm"}),
        (["tests/e2e/helm_probe.py"], {"tests", "helm"}),
        (
            ["integrations/langchain/src/powercontext_langchain/middleware.py"],
            {"tests", "isolated_installations", "observability"},
        ),
        (["tests/langchain_middleware/test_default_langfuse_tracing.py"], {"tests", "observability"}),
        (["integrations/pi/plugins/powercontext/index.ts"], {"tests", "pi", "zcode"}),
        (["integrations/hermes/plugins/powercontext/__init__.py"], {"tests", "hermes"}),
        (["tests/integration_conformance/hermes/test_real_manager.py"], {"tests", "hermes"}),
        (["tests/e2e/dream_support.py"], {"tests", "hermes", "oceanbase_acceptance"}),
        (["integrations/kimi-code/plugins/powercontext/skills/context/SKILL.md"], {"tests", "kimi"}),
        (["evaluation/coding/work_continuity/run.py"], {"evaluation"}),
        (["evaluation/agent_tool_recovery/run.py"], {"evaluation"}),
        (["evaluation/zcode_guidance/pin.py"], {"evaluation", "zcode"}),
        (["tests/e2e/test_kimi_code_host.py"], {"tests", "kimi"}),
        (["integrations/alma/src/main.ts"], {"tests", "alma"}),
        (["tests/e2e/test_alma.py"], {"tests", "alma"}),
        (["integrations/cindy/src/worker.ts"], {"tests", "cindy"}),
        (["tests/e2e/test_cindy_hooks_chain.py"], {"tests", "cindy"}),
        (["tests/e2e/cindy_hook_host.mjs"], {"tests", "cindy"}),
        (["integrations/dsh/plugins/powercontext/src/client.ts"], {"tests", "dsh", "cindy", "alma"}),
        (["integrations/dsh/plugins/powercontext/pnpm-lock.yaml"], {"tests", "dsh", "cindy", "alma"}),
        (["scripts/generate_js_operations.py"], {"tests", "dsh", "cindy", "alma"}),
        (["tests/builtin/persistence/test_mysql_schema.py"], {"tests", "database", "upgrade", "candidate_replay"}),
        (["tests/native/test_personal_service_lifecycle.py"], {"tests", "native"}),
        (["e2e/bub/compose.yaml"], {"harness", "oceanbase_acceptance"}),
        (["e2e/bub/compose.oceanbase.yaml"], {"harness", "oceanbase_acceptance"}),
        (["e2e/bub/run.sh"], {"harness", "oceanbase_acceptance"}),
        (["e2e/bub/scenarios/new.json"], {"harness"}),
        (["tests/e2e/test_runtime_server.py"], {"tests", "oceanbase_acceptance"}),
        (["tests/e2e/test_server_metrics_oceanbase.py"], {"tests", "oceanbase_acceptance"}),
        (["tests/e2e/test_portable_archive.py"], {"tests", "oceanbase_acceptance", "windows_portability"}),
        (["tests/e2e/test_atomic_memory_read_snapshot.py"], {"tests", "database", "oceanbase_acceptance"}),
        (["tests/builtin/runtime/test_recall_sufficiency.py"], {"tests"}),
        (["tests/builtin/runtime/test_statistics.py"], {"tests"}),
        (["tests/builtin/runtime/test_prepared_context.py"], {"tests"}),
        (["tests/builtin/runtime/test_model_usage_recorder.py"], {"tests", "observability"}),
        (["tests/e2e/test_recall_sufficiency_gate.py"], {"tests"}),
        (["tests/e2e/test_context_text_assembly.py"], {"tests"}),
        (["tests/builtin/runtime/test_recall_new_backend.py"], {"tests", "database"}),
        (
            ["tests/builtin/runtime/test_recall_sufficiency.py", "tests/builtin/runtime/test_recall_new_backend.py"],
            {"tests", "database"},
        ),
        (["scripts/scan_e2e_evidence.sh"], {"tests", "harness"}),
        (["scripts/run_atomic_memory_clean_migration.py"], {"tests", "database", "upgrade"}),
        (["scripts/check_atomic_memory_migration_shards.py"], {"tests", "database"}),
        ([".github/oceanbase-migration-durations.json"], {"tests", "database"}),
        (
            ["scripts/oceanbase_ci.py"],
            {"tests", "database", "harness", "oceanbase_acceptance", "upgrade", "candidate_replay", "release_schema"},
        ),
        (["scripts/sync_dsh_plugin_tree.py"], {"tests", "dsh"}),
        (
            ["scripts/generate_integration_lifecycle.py"],
            {"tests", "hermes", "dsh", "cindy", "alma", "pi", "opencode", "openclaw", "zcode", "kimi"},
        ),
        (
            ["integrations/lifecycle/transport.ts"],
            {"tests", "dsh", "cindy", "alma", "pi", "opencode", "openclaw", "zcode", "kimi"},
        ),
        (["desktop/ui/src/app/App.tsx"], {"desktop"}),
        (["release/upgrade-support.json"], {"upgrade", "isolated_installations"}),
        (["release/notes/v1.6.4.md"], {"upgrade", "isolated_installations", "script_installation"}),
        ([".env.example"], {"tests"}),
        (["MAINTAINERS.md"], {"website"}),
        ([".github/workflows/desktop.yml"], {"desktop"}),
        ([".github/actions/setup-openapi-generator/action.yml"], {"desktop"}),
        ([".github/actions/setup-playwright/action.yml"], {"website", "knowledge_base"}),
        ([".github/workflows/desktop-candidate.yml"], {"tests"}),
        ([".github/workflows/desktop-release.yml"], {"tests"}),
        (["scripts/desktop_candidate.py"], {"tests"}),
        (["scripts/desktop_linux_package.py"], {"tests", "desktop"}),
        (["scripts/desktop_publication_manifest.py"], {"tests"}),
        (["scripts/publish_desktop_release.py"], {"tests"}),
        ([".github/workflows/managed-resource-candidates.yml"], {"managed_resources"}),
        (["scripts/produce_managed_resources.py"], {"managed_resources"}),
        (["scripts/build_intel_managed_wheel.py"], {"managed_resources"}),
        (["scripts/build_ops_bundle.py"], {"managed_resources", "upgrade", "script_installation"}),
        (["scripts/ci_ops_bundle_smoke.py"], {"managed_resources", "upgrade"}),
        (["tests/test_managed_resource_producer.py"], {"tests", "managed_resources"}),
        (["tests/test_ops_resources.py"], {"tests", "managed_resources"}),
        (
            [".github/actions/cache-pnpm/action.yml"],
            {"tests", "desktop", "website", "dsh", "cindy", "alma", "pi", "opencode", "openclaw", "zcode"},
        ),
        ([".github/workflows/native-service.yml"], {"native"}),
        ([".github/workflows/kimi-code-acceptance.yml"], {"kimi"}),
        ([".github/workflows/zcode-acceptance.yml"], {"zcode"}),
        ([".github/workflows/upgrade-release.yml"], {"upgrade"}),
        (
            [".github/actions/setup-upgrade-oceanbase/action.yml"],
            {"database", "upgrade", "candidate_replay", "release_schema"},
        ),
        (["tests/e2e/test_worker_otlp.py"], {"tests", "observability"}),
        (["scripts/ci_role_smoke.py"], {"tests", "isolated_installations"}),
        (["scripts/ci_installation_roles.py"], {"tests", "isolated_installations"}),
        (["tests/test_ci_installation_roles.py"], {"tests", "isolated_installations"}),
        (["scripts/capture_release_schema.py"], {"upgrade", "release_schema"}),
        (["scripts/probe_seekdb_migration_lock.py"], {"seekdb_lock"}),
        (["tests/seekdb_support.py"], {"tests", "database", "seekdb_lock"}),
        (["tests/test_seekdb_migration_probe.py"], {"tests", "database", "upgrade", "seekdb_lock"}),
        (["tests/e2e/test_seekdb_restart_recovery.py"], {"tests", "database", "seekdb_lock"}),
        (
            ["tests/builtin/persistence/test_mysql_migration_runner.py"],
            {"tests", "database", "upgrade", "candidate_replay", "seekdb_lock"},
        ),
        (["tests/test_database_migration_cli.py"], {"tests", "database", "upgrade"}),
        ([".github/workflows/skill-guidance.yml"], {"skill_guidance"}),
        ([".licenserc.yaml"], set()),
        ([".gitignore"], set()),
        ([".gitattributes"], set()),
        ([".dockerignore"], {"script_installation"}),
        (["tests/test_service_flow_observability.py"], {"tests", "observability"}),
        (["scripts/prepare_desktop_product.py"], {"tests", "desktop"}),
        (["scripts/prepare_managed_resources.py"], {"tests", "desktop", "managed_resources"}),
        (["integrations/bub/src/powercontext_bub/__init__.py"], {"tests", "harness", "bub"}),
        (["e2e/bub/uv.lock"], {"harness", "bub"}),
        (
            ["docs/en/docs/quickstart.md", "integrations/opencode/package.json"],
            {"website", "docs_tests", "tests", "opencode"},
        ),
        (
            ["integrations/agent-plugin/powercontext/skills/powercontext-project-context/SKILL.md"],
            {
                "tests",
                "windows_portability",
                "dify",
                "hermes",
                "dsh",
                "pi",
                "opencode",
                "openclaw",
                "zcode",
                "kimi",
                "skill_guidance",
            },
        ),
    ],
)
def test_pr_selects_affected_suites(paths: list[str], expected: set[str]) -> None:
    selected = select_suites(paths, RULES)
    assert {suite for suite, enabled in selected.items() if enabled} == expected


@pytest.mark.parametrize(
    "path",
    [
        ".github/actions/setup-python-env/action.yml",
        ".github/workflows/ci-changes.yml",
        ".github/workflows/master.yml",
        ".github/ci-paths.toml",
        "tests/e2e/conftest.py",
        "new-component/code.py",
        ".github/workflows/new-workflow.yml",
        ".github/ci-examples/new-example.yml",
    ],
)
def test_shared_or_unclassified_changes_run_every_suite(path: str) -> None:
    assert all(select_suites(["docs/en/docs/quickstart.md", path], RULES).values())


@pytest.mark.parametrize(
    ("path", "expected_present", "expected_absent"),
    [
        (
            "src/powercontext/builtin/authz/owner_recovery.py",
            {"tests", "isolated_installations", "alma", "pi", "claude_code"},
            {
                "desktop",
                "managed_resources",
                "native",
                "script_installation",
                "windows_portability",
                "zcode",
                "kimi",
                "upgrade",
                "pc-mate",
            },
        ),
        (
            "src/powercontext/client/http.py",
            {"tests", "isolated_installations", "harness", "bub", "website"},
            {"desktop", "managed_resources", "native", "script_installation", "windows_portability", "pc-mate"},
        ),
        (
            "src/powercontext/http/models.py",
            {"tests", "isolated_installations", "harness", "bub"},
            {"desktop", "managed_resources", "native", "script_installation", "windows_portability", "pc-mate"},
        ),
        (
            "src/powercontext/transport.py",
            {"tests", "isolated_installations", "harness", "bub"},
            {"desktop", "managed_resources", "native", "script_installation", "windows_portability", "pc-mate"},
        ),
        (
            "src/powercontext/builtin/persistence/mysql.py",
            {"tests", "isolated_installations", "upgrade", "candidate_replay", "harness", "database", "seekdb_lock"},
            {"desktop", "managed_resources", "native", "pc-mate"},
        ),
        (
            "src/powercontext/ops/installer.py",
            {
                "tests",
                "native",
                "script_installation",
                "managed_resources",
                "upgrade",
                "windows_portability",
                "desktop",
            },
            {"pc-mate"},
        ),
        (
            "uv.lock",
            {
                "tests",
                "alma",
                "windows_portability",
                "isolated_installations",
                "script_installation",
                "managed_resources",
                "native",
                "desktop",
                "upgrade",
                "harness",
                "database",
                "seekdb_lock",
            },
            {"release_schema", "pc-mate"},
        ),
        (
            "pyproject.toml",
            {
                "tests",
                "alma",
                "windows_portability",
                "isolated_installations",
                "script_installation",
                "managed_resources",
                "native",
                "desktop",
                "upgrade",
                "harness",
                "database",
                "seekdb_lock",
            },
            {"release_schema", "pc-mate"},
        ),
    ],
)
def test_runtime_and_dependency_scope_boundaries(
    path: str, expected_present: set[str], expected_absent: set[str]
) -> None:
    selected = {suite for suite, enabled in select_suites([path], RULES).items() if enabled}
    assert expected_present <= selected
    assert selected.isdisjoint(expected_absent)


def test_non_src_precision_fixes_avoid_false_positive_suites() -> None:
    assert {s for s, on in select_suites(["tests/test_api_contract.py"], RULES).items() if on} == {"tests"}
    assert {s for s, on in select_suites(["tests/test_api_generation.py"], RULES).items() if on} == {"tests"}
    assert {s for s, on in select_suites(["tests/test_server.py"], RULES).items() if on} == {"tests", "native"}
    assert {s for s, on in select_suites(["deploy/observability/init.py"], RULES).items() if on} == {
        "tests",
        "observability",
    }
    assert select_suites(["src/powercontext_service_bootstrap/__main__.py"], RULES)["native"]
    assert select_suites(["src/powercontext/server/cursor_secret.py"], RULES)["native"]
    assert {s for s, on in select_suites(["tests/claude_code_plugin/conftest.py"], RULES).items() if on} == {
        "tests",
        "windows_portability",
    }
    assert len(ci_changes.test_matrix("pull_request", ["tests/claude_code_plugin/conftest.py"], RULES)["include"]) == 4


def test_windows_unit_portability_inputs_retain_windows_validation() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/master.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["windows-unit-portability"]["steps"]
    referenced_tests = {
        match.group(0) for step in steps for match in re.finditer(r"tests/[A-Za-z0-9_./-]+\.py", step.get("run", ""))
    }
    assert "tests/test_system_cli.py" in referenced_tests
    assert "tests/test_opencode_cli.py" in referenced_tests
    for path in sorted(referenced_tests):
        selected = select_suites([path], RULES)
        assert selected["windows_portability"], f"{path} must trigger windows_portability"

    for input_path in (
        "src/powercontext/cli/minimax.py",
        "src/powercontext/cli/opencode.py",
        "src/powercontext/cli/openclaw.py",
        "src/powercontext/cli/guidance.py",
        "src/powercontext/cli/zcode.py",
        "src/powercontext/cli/archive.py",
        "src/powercontext/cli/native_transport.py",
        "src/powercontext/cli/transport.py",
        "src/powercontext/paths.py",
        "src/powercontext/builtin/code/application.py",
        "src/powercontext/builtin/portability/bundle.py",
        "src/powercontext/builtin/artifacts/skill/package.py",
        "src/powercontext_service_bootstrap/__main__.py",
        "integrations/minimax/plugins/powercontext/README.md",
        "integrations/claude-code/plugins/powercontext/hooks/session_start.py",
        "integrations/codex/plugins/powercontext/hooks/session_binding.py",
        "tests/install_support.py",
        "tests/git_worktree_support.py",
    ):
        assert select_suites([input_path], RULES)["windows_portability"], (
            f"{input_path} must trigger windows_portability"
        )


def git(repository: Path, *arguments: str) -> str:
    return subprocess.check_output(["git", "-C", str(repository), *arguments], text=True).strip()  # noqa: S607


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    for relative in ("scripts/ci_changes.py", ".github/ci-paths.toml"):
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, destination)
    git(tmp_path, "init", "--initial-branch=master")
    git(tmp_path, "config", "user.name", "CI scope test")
    git(tmp_path, "config", "user.email", "ci-scope@example.invalid")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "Initial")
    return tmp_path


def commit(repository: Path, *paths: str) -> str:
    for relative in paths:
        destination = repository / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text("test content\n", encoding="utf-8")
    git(repository, "add", "--all")
    git(repository, "commit", "-m", "Change files")
    return git(repository, "rev-parse", "HEAD")


def run_selector(repository: Path, event: str, base: str = "", head: str = "") -> dict[str, bool]:
    output = repository / "outputs.txt"
    output.unlink(missing_ok=True)
    subprocess.run(
        [
            sys.executable,
            str(repository / "scripts/ci_changes.py"),
            "--event-name",
            event,
            "--base",
            base,
            "--head",
            head,
        ],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(repository / "summary.md")},
    )
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    return json.loads(outputs["suites"])


@pytest.mark.parametrize("event", ["pull_request", "push"])
@pytest.mark.parametrize(
    ("extra_paths", "expected_suites", "extra_jobs"),
    [
        ([], set(), set()),
        (
            ["docs/en/development/ci-scope.md", "docs/zh/development/ci-scope.md"],
            {"website", "docs_tests"},
            {"check-website", "docs-tests", "website-link-validation-windows"},
        ),
    ],
)
def test_guidance_cli_keeps_only_required_checks(repository, event, extra_paths, expected_suites, extra_jobs):
    base = git(repository, "rev-parse", "HEAD")
    head = commit(repository, "AGENTS.md", ".github/workflows/AGENTS.md", ".github/ci-examples/README.md", *extra_paths)

    selected = run_selector(repository, event, base, head)

    assert {suite for suite, enabled in selected.items() if enabled} == expected_suites
    outputs = dict(line.split("=", 1) for line in (repository / "outputs.txt").read_text().splitlines())
    assert set(json.loads(outputs["required-jobs"])) == {"quality", "upgrade-release-gate"} | extra_jobs


@pytest.mark.parametrize(
    ("path", "required_jobs"),
    [
        ("integrations/alma/manifest.json", {"alma-package"}),
        ("openapi/powercontext.yaml", {"alma-package", "cindy-package"}),
        ("scripts/run_atomic_memory_clean_migration.py", {"upgrade-acceptance"}),
        (
            ".github/actions/cache-pnpm/action.yml",
            {"tests", "cindy-package", "alma-package", "zcode-acceptance"},
        ),
        ("deploy/helm/powercontext/values.yaml", {"helm"}),
        ("plugins/knowledge-base/pc_knowledge_base/content.py", {"knowledge-base"}),
        ("tests/e2e/test_knowledge_base_ocr.py", {"tests", "knowledge-base"}),
        ("integrations/claude-code/plugins/powercontext/.mcp.json", {"tests", "claude-code-host"}),
        ("scripts/produce_managed_resources.py", {"managed-resource-candidates"}),
    ],
)
def test_changed_shared_input_requires_its_consumers_in_result_gate(repository, path, required_jobs):
    base = git(repository, "rev-parse", "HEAD")
    head = commit(repository, path)
    run_selector(repository, "pull_request", base, head)
    outputs = dict(line.split("=", 1) for line in (repository / "outputs.txt").read_text().splitlines())
    assert required_jobs <= set(json.loads(outputs["required-jobs"]))


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("evaluation/memory/locomo/dataset.py", {"tests", "evaluation"}),
        ("evaluation/memory/locomo_plus/metrics.py", {"tests", "evaluation"}),
        ("evaluation/memory/write_gate/runner.py", {"tests", "evaluation"}),
        ("evaluation/performance/input_encoding/semantics.py", {"tests", "evaluation"}),
        ("evaluation/performance/input_encoding/semantic_cases.json", {"tests", "evaluation"}),
        ("integrations/pi/plugins/powercontext/package.json", {"tests", "pi", "zcode"}),
        ("tests/e2e/test_cross_host_work_continuity.py", {"tests", "zcode"}),
        ("tests/e2e/cross_host_work_continuity/pi.py", {"tests", "zcode", "pi"}),
        (
            "tests/e2e/zcode_acceptance/protocol.py",
            {"tests", "zcode", "pi", "opencode", "openclaw", "codex", "bub", "claude_code", "kimi", "alma"},
        ),
        (
            "tests/e2e/zcode_acceptance/runner.py",
            {"tests", "zcode", "pi", "opencode", "openclaw", "codex", "bub", "claude_code", "kimi", "alma"},
        ),
        ("tests/e2e/test_pi_service_chain.py", {"tests", "pi"}),
        ("tests/e2e/test_opencode_service_chain.py", {"tests", "opencode"}),
        ("tests/e2e/test_openclaw_service_chain.py", {"tests", "openclaw"}),
        ("tests/e2e/test_bub_service_chain.py", {"tests", "bub"}),
        ("tests/e2e/test_codex_host_service_chain.py", {"tests", "codex"}),
        ("tests/e2e/host_models/responses.py", {"tests", "codex", "pi", "kimi", "zcode"}),
        ("integrations/codex/plugins/powercontext/hooks/recall.py", {"tests", "codex", "windows_portability"}),
        ("tests/e2e/test_claude_code_host_service_chain.py", {"tests", "claude_code"}),
        ("tests/e2e/host_models/messages.py", {"tests", "codex", "claude_code"}),
        ("tests/e2e/host_models/script.py", {"tests", "codex", "claude_code", "pi", "kimi", "zcode"}),
        ("tests/e2e/test_gateway_authentication.py", {"tests", "pi", "gateway", "kimi", "zcode"}),
        ("tests/e2e/test_gateway_http1_lifecycle.py", {"tests", "gateway"}),
        ("tests/e2e/test_server_uds.py", {"tests", "pi", "kimi", "zcode"}),
        ("tests/e2e/test_zcode_gateway_chain.py", {"tests", "zcode"}),
        (
            "integrations/claude-code/plugins/powercontext/hooks/user_prompt_submit.py",
            {"tests", "claude_code", "windows_portability"},
        ),
        (".claude-plugin/marketplace.json", {"tests", "claude_code"}),
        ("tests/e2e/cross_host_work_continuity/fixtures/task.py", {"tests", "zcode"}),
    ],
)
def test_legacy_evaluation_and_cross_host_changes_select_behavioral_suites(
    repository: Path, path: str, expected: set[str]
) -> None:
    base = git(repository, "rev-parse", "HEAD")
    head = commit(repository, path)

    selected = run_selector(repository, "pull_request", base, head)

    assert {suite for suite, enabled in selected.items() if enabled} == expected


def test_harness_workflow_change_selects_acceptance_and_database_suites(repository: Path) -> None:
    base = git(repository, "rev-parse", "HEAD")
    head = commit(repository, ".github/workflows/e2e-harness.yml")

    selected = run_selector(repository, "pull_request", base, head)

    assert {suite for suite, enabled in selected.items() if enabled} == {"harness"}


@pytest.mark.parametrize(
    "path",
    [
        "tests/e2e/atomic_memory_migration_backend.py",
        "tests/e2e/atomic_memory_migration_fixture.py",
        "tests/e2e/server_storage.py",
        "tests/e2e/dream_support.py",
        "tests/builtin/persistence/contract.py",
        "tests/legacy_memory.py",
    ],
)
def test_native_acceptance_helper_changes_keep_real_backend_coverage(path: str) -> None:
    selected = select_suites([path], RULES)
    assert selected["tests"]
    assert selected["oceanbase_acceptance"]


def test_test_only_exclusion_cannot_suppress_shared_or_full_coverage() -> None:
    for path in ("src/powercontext/server/settings.py", "tests/conftest.py", "uv.lock", "new-component/code.py"):
        assert select_suites(["tests/builtin/runtime/test_recall_sufficiency.py", path], RULES) == select_suites(
            [path], RULES
        )


def test_native_acceptance_moves_and_deletions_preserve_coverage(repository: Path) -> None:
    base = commit(repository, "tests/e2e/test_runtime_server.py", "tests/e2e/test_server_metrics_oceanbase.py")
    (repository / "e2e/bub").mkdir(parents=True)
    git(repository, "mv", "tests/e2e/test_runtime_server.py", "e2e/bub/moved.py")
    git(repository, "rm", "tests/e2e/test_server_metrics_oceanbase.py")
    git(repository, "commit", "-m", "Move and remove native test inputs")
    selected = run_selector(repository, "pull_request", base, git(repository, "rev-parse", "HEAD"))
    assert {suite for suite, enabled in selected.items() if enabled} == {"tests", "harness"}


def test_diff_covers_all_pr_commits_and_excludes_base_branch_changes(repository: Path) -> None:
    git(repository, "checkout", "-b", "feature")
    commit(repository, "integrations/pi/plugin.ts")
    head = commit(repository, "docs/zh/说明.md")
    git(repository, "checkout", "master")
    base = commit(repository, "src/powercontext/unrelated.py")
    git(repository, "checkout", "feature")

    selected = run_selector(repository, "pull_request", base, head)

    assert {suite for suite, enabled in selected.items() if enabled} == {
        "tests",
        "pi",
        "website",
        "docs_tests",
        "zcode",
    }


def test_migration_check_uses_the_tested_merge_first_parent(repository: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is required to run the preflight step")
    event_base = git(repository, "rev-parse", "HEAD")
    git(repository, "checkout", "-b", "feature")
    head = commit(repository, "plugin.py")
    git(repository, "checkout", "master")
    base = commit(repository, "release.py")
    git(repository, "merge", "--no-edit", "feature")
    merge = git(repository, "rev-parse", "HEAD")

    workflow = yaml.safe_load((ROOT / ".github/workflows/master.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["quality"]["steps"]
    step = next(step for step in steps if "schema_release.py check" in step.get("run", ""))
    # Record the CLI arguments without installing a project in the fixture.
    probe = 'uv() { printf "%s\\n" "$@"; }'

    def check(sha: str, pr_head: str):
        values = {
            "${{ github.event.pull_request.base.sha }}": event_base,
            "${{ github.event.pull_request.head.sha }}": pr_head,
        }
        env = {key: values[value] for key, value in step["env"].items()}
        return subprocess.run(
            [bash, "-e", "-c", probe + "\n" + step["run"]],
            cwd=repository,
            env={**os.environ, **env, "GITHUB_SHA": sha},
            capture_output=True,
            text=True,
            check=False,
        )

    result = check(merge, head)
    assert result.returncode == 0, result.stderr
    args = result.stdout.splitlines()
    assert git(repository, "rev-parse", args[args.index("--base-ref") + 1]) == base
    assert check(merge, event_base).returncode != 0
    assert check(head, head).returncode != 0
    git(repository, "checkout", "--detach", head)
    assert check(head, head).returncode != 0


def test_moves_and_deletions_keep_the_original_suite(repository: Path) -> None:
    base = commit(repository, "integrations/pi/plugin.ts", "tests/native/test_service.py")
    (repository / "docs").mkdir()
    git(repository, "mv", "integrations/pi/plugin.ts", "docs/moved.md")
    git(repository, "rm", "tests/native/test_service.py")
    git(repository, "commit", "-m", "Move and delete")
    head = git(repository, "rev-parse", "HEAD")

    selected = run_selector(repository, "pull_request", base, head)

    assert {suite for suite, enabled in selected.items() if enabled} == {
        "tests",
        "pi",
        "website",
        "docs_tests",
        "native",
        "zcode",
    }


def test_large_diff_includes_code_after_hundreds_of_docs(repository: Path) -> None:
    base = git(repository, "rev-parse", "HEAD")
    head = commit(repository, *(f"docs/page-{index}.md" for index in range(350)), "src/powercontext/client/client.py")
    selected = run_selector(repository, "pull_request", base, head)
    assert selected["tests"] and selected["isolated_installations"]
    assert not selected["database"]
    assert selected["website"] and selected["bub"] and selected["opendal"]


@pytest.mark.parametrize("event", ["workflow_dispatch"])
def test_non_pr_events_run_every_suite(repository: Path, event: str) -> None:
    head = commit(repository, "docs/README.md")
    assert all(run_selector(repository, event, head, head).values())


def test_nightly_includes_schema_capture_and_short_lock_probes(repository: Path) -> None:
    head = commit(repository, "docs/README.md")
    selected = run_selector(repository, "schedule", head, head)
    assert all(selected.values())


@pytest.mark.parametrize("base", ["", "not-a-commit", "0" * 40])
def test_unavailable_diff_runs_every_suite(repository: Path, base: str) -> None:
    selected = run_selector(repository, "pull_request", base, git(repository, "rev-parse", "HEAD"))
    assert {suite for suite, enabled in selected.items() if not enabled} == set(RULES["nightly_suites"])


def test_push_uses_two_dot_range_from_the_verified_baseline(repository: Path) -> None:
    base = git(repository, "rev-parse", "HEAD")
    commit(repository, "scripts/upgrade_release_gate.py")
    head = commit(repository, "docs/zh/说明.md")

    selected = run_selector(repository, "push", base, head)

    assert {suite for suite, enabled in selected.items() if enabled} == {"upgrade", "website", "docs_tests"}


def test_rewritten_push_baseline_runs_every_suite(repository: Path) -> None:
    initial = git(repository, "rev-parse", "HEAD")
    old_head = commit(repository, "integrations/pi/index.ts")
    git(repository, "checkout", "-b", "rewritten", initial)
    head = commit(repository, "docs/new.md")

    selected = run_selector(repository, "push", old_head, head)
    assert {suite for suite, enabled in selected.items() if not enabled} == set(RULES["nightly_suites"])


def test_successful_push_baseline_retains_changes_from_cancelled_runs(repository: Path, monkeypatch) -> None:
    base = git(repository, "rev-parse", "HEAD")
    # The migration commit has no successful run; the docs push must still test it.
    commit(repository, "scripts/upgrade_release_gate.py")
    head = commit(repository, "docs/new.md")
    real_run = subprocess.run

    def run(command, **kwargs):
        if command[0] == "gh":
            return subprocess.CompletedProcess(command, 0, json.dumps({"workflow_runs": [{"head_sha": base}]}))
        return real_run(command, **kwargs)

    monkeypatch.setattr(ci_changes, "ROOT", repository)
    monkeypatch.setattr(subprocess, "run", run)
    output = repository / "outputs.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ci_changes.py",
            "--event-name",
            "push",
            "--base",
            "",
            "--head",
            head,
            "--baseline-workflow",
            "master.yml",
            "--repository",
            "example/project",
            "--branch",
            "master",
        ],
    )

    ci_changes.main()

    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    selected = json.loads(outputs["suites"])
    assert {suite for suite, enabled in selected.items() if enabled} == {"upgrade", "website", "docs_tests"}


def test_no_successful_push_baseline_runs_every_suite(repository: Path) -> None:
    head = commit(repository, "docs/new.md")
    selected = run_selector(repository, "push", "", head)
    assert {suite for suite, enabled in selected.items() if not enabled} == set(RULES["nightly_suites"])


def test_successful_baseline_ignores_a_newer_success_on_rewritten_history(repository: Path, monkeypatch) -> None:
    base = git(repository, "rev-parse", "HEAD")
    unrelated = commit(repository, "integrations/pi/index.ts")
    git(repository, "checkout", "-b", "rewritten", base)
    head = commit(repository, "docs/new.md")
    real_run = subprocess.run

    def run(command, **kwargs):
        if command[0] == "gh":
            history = {"workflow_runs": [{"head_sha": unrelated}, {"head_sha": base}]}
            return subprocess.CompletedProcess(command, 0, json.dumps(history))
        return real_run(command, **kwargs)

    monkeypatch.setattr(ci_changes, "ROOT", repository)
    monkeypatch.setattr(subprocess, "run", run)

    assert ci_changes.successful_baseline("master.yml", "example/project", "master", head) == base


def test_selector_cli_exposes_full_matrix_and_required_jobs_on_missing_baseline(repository: Path) -> None:
    run_selector(repository, "pull_request", "", git(repository, "rev-parse", "HEAD"))
    outputs = dict(line.split("=", 1) for line in (repository / "outputs.txt").read_text().splitlines())
    matrix = json.loads(outputs["test-matrix"])
    assert len(matrix["include"]) == 12
    assert {row["python-version"] for row in matrix["include"]} == {"3.11", "3.12", "3.13", "3.14"}
    assert {row["suite"] for row in matrix["include"]} == {"unit", "e2e"}
    assert set(json.loads(outputs["required-jobs"])) == {
        job for suite, jobs in RULES["checks"].items() if suite not in RULES["nightly_suites"] for job in jobs
    } | {
        "quality",
        "upgrade-release-gate",
    }


@pytest.mark.parametrize("event", ["pull_request", "push", "merge_group", "schedule", "workflow_dispatch"])
@pytest.mark.parametrize("full", [False, True])
def test_database_execution_policy_controls_required_jobs_even_for_full_scope(repository, monkeypatch, event, full):
    base = git(repository, "rev-parse", "HEAD")
    head = commit(repository, ".github/workflows/master.yml")
    monkeypatch.setenv("CI_FULL_VALIDATION", str(full).lower())
    selected = run_selector(repository, event, base, head)
    outputs = dict(line.split("=", 1) for line in (repository / "outputs.txt").read_text().splitlines())
    required = set(json.loads(outputs["required-jobs"]))
    native = event in {"schedule", "workflow_dispatch"}
    assert selected["database"] is native
    assert selected["oceanbase_acceptance"] is native
    assert selected["harness"] and selected["upgrade"] and selected["candidate_replay"]
    native_jobs = {"seekdb-managed-startup", "code-seekdb", "atomic-memory-clean-seekdb", "oceanbase-engine-recovery"}
    assert required & native_jobs == (native_jobs if native else set())
    assert {"harness-validation", "upgrade-acceptance", "candidate-replay"} <= required
    assert ("seekdb-lock" in required) is native
    assert "release-schema" in required
    if not native:
        assert "deferred to the nightly or manual run" in (repository / "summary.md").read_text()


@pytest.mark.parametrize("path", ["src/powercontext/cli/system.py", "src/powercontext/builtin/plugins/writer.py"])
def test_unrelated_core_changes_skip_optional_plugin_gate(repository, path):
    base = git(repository, "rev-parse", "HEAD")
    selected = run_selector(repository, "pull_request", base, commit(repository, path))
    assert not selected["knowledge_base"]
    outputs = dict(line.split("=", 1) for line in (repository / "outputs.txt").read_text().splitlines())
    assert "knowledge-base" not in json.loads(outputs["required-jobs"])


@pytest.mark.parametrize("change", ["core", "extra", "test_group", "locked_plugin", "locked_unrelated"])
def test_plugin_dependency_changes_select_only_relevant_plugin_gate(repository, change):
    manifest = "\n".join([
        "[project]",
        'name = "powercontext"',
        'dependencies = ["httpx>=1"]',
        "[project.optional-dependencies]",
        'knowledge-base = ["rapidocr>=3"]',
        "[dependency-groups]",
        'knowledge-base-tests = ["playwright>=1"]',
    ])
    lock = "\n".join([
        "[[package]]",
        'name = "powercontext"',
        'version = "1"',
        "[package.optional-dependencies]",
        'knowledge-base = [{name="rapidocr"}]',
        "[package.dev-dependencies]",
        'knowledge-base-tests = [{name="playwright"}]',
        "[[package]]",
        'name = "rapidocr"',
        'version = "3"',
        'dependencies = [{name="numpy"}]',
        "[[package]]",
        'name = "numpy"',
        'version = "2"',
        "[[package]]",
        'name = "playwright"',
        'version = "1"',
        "[[package]]",
        'name = "httpx"',
        'version = "1"',
    ])
    (repository / "pyproject.toml").write_text(manifest)
    (repository / "uv.lock").write_text(lock)
    git(repository, "add", ".")
    git(repository, "commit", "-m", "Dependency baseline")
    base = git(repository, "rev-parse", "HEAD")
    if change == "core":
        manifest = manifest.replace("httpx>=1", "httpx>=2")
    elif change == "extra":
        manifest = manifest.replace("rapidocr>=3", "rapidocr>=4")
    elif change == "test_group":
        manifest = manifest.replace("playwright>=1", "playwright>=2")
    elif change == "locked_plugin":
        lock = lock.replace('name = "numpy"\nversion = "2"', 'name = "numpy"\nversion = "3"')
    else:
        lock = lock.replace('name = "httpx"\nversion = "1"', 'name = "httpx"\nversion = "2"')
    (repository / "pyproject.toml").write_text(manifest)
    (repository / "uv.lock").write_text(lock)
    git(repository, "add", ".")
    git(repository, "commit", "-m", "Change dependency")
    selected = run_selector(repository, "pull_request", base, git(repository, "rev-parse", "HEAD"))
    assert selected["knowledge_base"] is (change not in {"core", "locked_unrelated"})


def test_explicit_full_validation_includes_plugin_on_core_only_pr(repository, monkeypatch):
    base = git(repository, "rev-parse", "HEAD")
    head = commit(repository, "src/powercontext/cli/system.py")
    monkeypatch.setenv("CI_FULL_VALIDATION", "true")
    assert run_selector(repository, "pull_request", base, head)["knowledge_base"]


def test_check_ownership_cli_reports_unclassified_tracked_files(repository: Path) -> None:
    ok = subprocess.run(
        [sys.executable, str(repository / "scripts/ci_changes.py"), "--check-ownership"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0

    commit(repository, "brand-new-top-dir/module.py")
    failed = subprocess.run(
        [sys.executable, str(repository / "scripts/ci_changes.py"), "--check-ownership"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert failed.returncode != 0
    assert "brand-new-top-dir/module.py" in failed.stderr
    assert "docs/en/development/ci-scope.md#ownership-and-comparison-baseline" in failed.stderr
    assert "full CI scope" in failed.stderr


@pytest.mark.parametrize(
    ("paths", "expected_macos"),
    [
        (["src/powercontext/server/settings.py"], set()),
        (["src/powercontext/builtin/persistence/mysql.py"], set()),
        (["src/powercontext/cli/system.py"], set()),
        (["openapi/powercontext.yaml"], set()),
        (["pyproject.toml", "uv.lock"], set()),
        (["Makefile"], set()),
        (["tests/conftest.py"], set()),
        (["release/upgrade-support.json"], set()),
        (["docker/Dockerfile", ".dockerignore"], set()),
        (["website/public/install.ps1"], set()),
        (["scripts/desktop_linux_package.py"], set()),
        (["tests/test_service_flow_observability.py"], set()),
        (["desktop/ui/src/app/App.tsx"], {"desktop"}),
        (["src/powercontext/ops/resources.py"], {"desktop", "managed_resources"}),
        (["src/powercontext/ops/cli.py"], {"managed_resources"}),
        (["src/powercontext/service/adapters/launchd.py"], {"managed_resources", "native"}),
        (["src/powercontext_service_bootstrap/__main__.py"], {"native"}),
        (["src/powercontext/paths.py"], {"native"}),
        (["src/powercontext/env_file.py"], {"native"}),
        (["scripts/prepare_managed_resources.py"], {"desktop", "managed_resources"}),
        (["scripts/produce_managed_resources.py"], {"managed_resources"}),
        (["tests/native/test_personal_service_lifecycle.py"], {"native"}),
        (["website/public/install.sh"], {"script_installation"}),
        (["tests/native/test_installation.py"], {"script_installation"}),
        ([".github/actions/setup-python-env/action.yml"], {"native", "script_installation"}),
        (["new-component/code.py"], set(RULES["macos"])),
        ([".github/workflows/new-workflow.yml"], set(RULES["macos"])),
    ],
)
def test_macos_pr_selection_gates_only_direct_native_inputs_and_unclassified_paths(
    paths: list[str], expected_macos: set[str]
) -> None:
    macos = ci_changes.select_macos_suites(paths, RULES)
    assert {suite for suite, enabled in macos.items() if enabled} == expected_macos


def test_service_bootstrap_only_change_selects_native_and_macos_launchagent() -> None:
    paths = ["src/powercontext_service_bootstrap/__main__.py"]
    assert select_suites(paths, RULES)["native"] is True
    assert ci_changes.select_macos_suites(paths, RULES)["native"] is True


def test_every_macos_trigger_pattern_belongs_to_its_parent_suite() -> None:
    for suite, patterns in RULES["macos"].items():
        assert suite in RULES["suites"]
        for pattern in patterns:
            sample = pattern.replace("/**", "/sample.py").replace("*", "sample")
            assert not ci_changes.unclassified_paths([sample], RULES), (suite, pattern)
            assert select_suites([sample], RULES)[suite], (suite, pattern)
            assert ci_changes.select_macos_suites([sample], RULES)[suite], (suite, pattern)


def test_selector_cli_defers_hosted_macos_on_shared_delivery_pr_and_enables_full_modes(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = git(repository, "rev-parse", "HEAD")
    head = commit(repository, "src/powercontext/cli/system.py")

    for event in ("pull_request", "push"):
        selected = run_selector(repository, event, base, head)
        outputs = dict(line.split("=", 1) for line in (repository / "outputs.txt").read_text().splitlines())
        macos = json.loads(outputs["macos"])
        required = set(json.loads(outputs["required-jobs"]))
        assert all(selected[suite] for suite in RULES["macos"])
        assert {
            "desktop-validation",
            "managed-resource-candidates",
            "script-installation",
            "native-service",
        } <= required
        assert macos == dict.fromkeys(RULES["macos"], False)
        summary = (repository / "summary.md").read_text(encoding="utf-8")
        for suite in RULES["macos"]:
            assert f"| {suite} | yes | deferred |" in summary

    for event, base_arg, full in (
        ("pull_request", "", False),
        ("schedule", base, False),
        ("workflow_dispatch", base, False),
        ("pull_request", base, True),
    ):
        monkeypatch.setenv("CI_FULL_VALIDATION", str(full).lower())
        (repository / "summary.md").unlink(missing_ok=True)
        run_selector(repository, event, base_arg, head)
        outputs = dict(line.split("=", 1) for line in (repository / "outputs.txt").read_text().splitlines())
        assert json.loads(outputs["macos"]) == dict.fromkeys(RULES["macos"], True)
