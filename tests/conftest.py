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

"""Repository-wide pytest collection controls."""

import gc
import hashlib
import importlib.util
import json
import os
from collections.abc import Generator, Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from _pytest.mark.expression import Expression

# The Gateway job supplies PC_GATEWAY_BINARY and selects its benchmark explicitly.
collect_ignore = ["evaluation/gateway"]

_REAL_E2E_ROOT = Path(__file__).parent / "e2e" / "real_experience_skill"
_DATABASE_MIGRATION_ENV = Path(__file__).parent / "fixtures" / "database_migrations" / "env.py"


@pytest.fixture
def otlp_exporter():
    """Run exporter-dependent configuration cases in the tracing-otlp CI job."""
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http._log_exporter")


@pytest.fixture
def short_tmp_path() -> Iterator[Path]:
    """Leave room for nested checkout caches and backup names on Windows."""
    # pytest's user/session/test-name directories can exhaust MAX_PATH before
    # the fixture's cache, commit hash, and plugin files have been appended.
    # Native database tests also need per-test cleanup to avoid accumulating
    # preallocated engine logs across a complete CI session.
    with TemporaryDirectory(prefix="pc-") as directory:
        yield Path(directory)


@pytest.fixture(autouse=True)
def isolated_artifact_family_profiles():
    """Plugin registration in one test must not change another Server's readiness."""
    from powercontext.builtin.authz.profiles import ARTIFACT_FAMILY_PROFILES

    original = dict(ARTIFACT_FAMILY_PROFILES)
    try:
        yield
    finally:
        ARTIFACT_FAMILY_PROFILES.clear()
        ARTIFACT_FAMILY_PROFILES.update(original)


@pytest.fixture(autouse=True)
def isolated_client_connection_settings(tmp_path, monkeypatch, request):
    """Isolate daily runtime settings and persistent setup consent, preserving explicit real E2E runs."""

    if not request.config.getoption("run_real_e2e"):
        # Developer runtime overrides must not alter hermetic tests or their subprocesses.
        for name in tuple(os.environ):
            if name.upper().startswith((
                "POWERCONTEXT_SERVER_",
                "POWERCONTEXT_CLIENT_",
                "POWERCONTEXT_CODEX_",
                "POWERCONTEXT_ANTIGRAVITY_",
            )):
                monkeypatch.delenv(name)
        # Local fixture servers must remain reachable even when the shell uses a proxy.
        no_proxy = ",".join(
            filter(None, (os.environ.get("NO_PROXY"), os.environ.get("no_proxy"), "localhost,127.0.0.1,::1"))
        )
        monkeypatch.setenv("NO_PROXY", no_proxy)
        monkeypatch.setenv("no_proxy", no_proxy)
        monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(tmp_path / "client-settings.json"))
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
        monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh-home"))
        if importlib.util.find_spec("typer") is not None:
            monkeypatch.setattr(
                "powercontext.cli.antigravity.antigravity_home", lambda: tmp_path / "antigravity-config"
            )


@pytest.fixture(scope="session")
def task_outcome_guidance() -> str:
    """The exact guidance text the Rust Gateway recognizes in Codex history."""
    path = Path(__file__).resolve().parents[1] / "gateway/crates/pc-gateway-app/src/codex_task_outcome_guidance.rs"
    _, _, literal = path.read_text(encoding="utf-8").partition("pub(crate) const CODEX_TASK_OUTCOME_GUIDANCE: &str =")
    return json.loads(literal.strip().removesuffix(";"))


def pytest_addoption(parser: pytest.Parser) -> None:
    shard = parser.getgroup("powercontext-ci-shard")
    shard.addoption("--ci-shard-count", type=int, default=None, help="Number of disjoint CI test partitions.")
    shard.addoption("--ci-shard-index", type=int, default=None, help="Zero-based CI partition to collect.")
    continuity = parser.getgroup("powercontext-cross-host")
    continuity.addoption(
        "--cross-host-acceptance-output",
        type=Path,
        default=Path(".powercontext/cross-host-acceptance"),
        help="Selected evidence from actual Pi to ZCode Work Continuity acceptance.",
    )
    dsh = parser.getgroup("powercontext-dsh")
    dsh.addoption(
        "--require-dsh-runtime",
        action="store_true",
        default=False,
        help="Require both the DSH CLI and native configuration APIs instead of skipping their tests.",
    )
    dsh.addoption(
        "--require-dsh-config-runtime",
        action="store_true",
        default=False,
        help="Require native DSH configuration APIs without requiring the DSH CLI.",
    )
    claude_code = parser.getgroup("powercontext-claude-code")
    claude_code.addoption(
        "--require-claude-code-python-floor",
        action="store_true",
        default=False,
        help="Require Python 3.9 for the Claude Code plugin entry point test instead of skipping it.",
    )
    zcode = parser.getgroup("zcode-host-acceptance")
    zcode.addoption("--run-zcode-acceptance", action="store_true", help="Run real ZCode CLI acceptance.")
    zcode.addoption(
        "--zcode-model-config", type=Path, default=None, help="Existing CLI provider/model JSON for live mode."
    )
    zcode.addoption(
        "--zcode-host-model",
        default=None,
        help="Optional existing provider/model selection for the isolated live profile.",
    )
    zcode.addoption(
        "--zcode-generation-env", type=Path, default=None, help="Existing Server Generation env for live mode."
    )
    zcode.addoption(
        "--zcode-acceptance-output",
        type=Path,
        default=Path(".powercontext/zcode-acceptance"),
        help="Private acceptance evidence directory; each run creates a unique child.",
    )
    group = parser.getgroup("powercontext-real-e2e")
    group.addoption(
        "--run-real-e2e",
        action="store_true",
        dest="run_real_e2e",
        help="Collect tests that use real Codex, model providers, and configured databases.",
    )
    group.addoption(
        "--real-e2e-mode",
        choices=("baseline", "configured", "all"),
        default="all",
        help="Select the real Experience/Skill journey to run.",
    )
    group.addoption(
        "--real-codex-timeout",
        type=int,
        default=600,
        help="Per-session timeout used by real Codex acceptance tests.",
    )
    group.addoption(
        "--real-e2e-env-file",
        type=Path,
        default=Path(".env"),
        help="Environment file used by configured real-service acceptance tests.",
    )


def pytest_configure(config: pytest.Config) -> None:
    count = config.getoption("ci_shard_count")
    index = config.getoption("ci_shard_index")
    if count is None and index is None:
        return
    if count is None or index is None:
        message = "--ci-shard-count and --ci-shard-index must be provided together"
        raise pytest.UsageError(message)
    if count < 1:
        message = "--ci-shard-count must be at least 1"
        raise pytest.UsageError(message)
    if not 0 <= index < count:
        message = "--ci-shard-index must be between 0 and --ci-shard-count minus 1"
        raise pytest.UsageError(message)


@pytest.hookimpl(wrapper=True)
def pytest_collection() -> Generator[None, object, object]:
    """Keep the collected suite out of garbage collections.

    Every xdist worker holds all tests and the modules they import: about a million objects that live until the end.
    A full garbage collection visits each of them. On a busy CI runner that pauses a test for seconds, longer than
    many of the deadlines and delays under test.
    """
    gc.disable()
    try:
        result = yield
        gc.collect()
        gc.freeze()
        # Full collections run in pytest_runtest_logfinish. Only a test that leaves millions of objects starts its own.
        gc.set_threshold(2000, 10, 100)
        return result
    finally:
        gc.enable()


def pytest_runtest_logfinish() -> None:
    """Run full garbage collections between tests, where their pause cannot fail one."""
    if gc.get_count()[2] >= 20:
        gc.collect()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Daily tests deselect external hosts; explicit selection fails missing prerequisites."""
    expression = config.option.markexpr or ""
    marker_expression = Expression.compile(expression)
    without_host = marker_expression.evaluate(lambda name, **kwargs: False)
    controlled_requested = (
        marker_expression.evaluate(lambda name, **kwargs: name == "zcode_host_acceptance" and not kwargs)
        and not without_host
    )
    live_requested = (
        marker_expression.evaluate(
            lambda name, **kwargs: name in {"zcode_host_acceptance", "zcode_live_model"} and not kwargs
        )
        and not without_host
    )
    selected = config.getoption("run_zcode_acceptance") or controlled_requested or live_requested
    selected = selected or any("test_zcode_host_acceptance.py" in str(argument) for argument in config.args)
    live = (live_requested and not controlled_requested) or (
        not expression and any("::test_zcode_live_model_acceptance" in str(argument) for argument in config.args)
    )
    deselected = [
        item
        for item in items
        if item.get_closest_marker("zcode_host_acceptance")
        and (not selected or (item.get_closest_marker("zcode_live_model") is not None) != live)
    ]
    cross_requested = marker_expression.evaluate(lambda name, **kwargs: name == "cross_host_acceptance" and not kwargs)
    cross_selected = (cross_requested and not without_host) or any(
        "test_cross_host_work_continuity.py" in str(argument) for argument in config.args
    )
    deselected.extend(item for item in items if item.get_closest_marker("cross_host_acceptance") and not cross_selected)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = [item for item in items if item not in deselected]

    count = config.getoption("ci_shard_count")
    if count is not None:
        index = config.getoption("ci_shard_index")
        # Node IDs keep assignment stable across independent Pods and xdist workers.
        deselected = [
            item for item in items if int.from_bytes(hashlib.sha256(item.nodeid.encode()).digest()) % count != index
        ]
        config.hook.pytest_deselected(items=deselected)
        items[:] = [item for item in items if item not in deselected]


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    # Installed-release suites run only through the mandatory artifact gate.
    # The gate uses --confcutdir to exclude this repository conftest entirely.
    if collection_path.resolve() == (Path(__file__).parent / "release_upgrades").resolve():
        return True
    # Alembic executes env.py as migration configuration; doctest collection
    # must not import it as a test module.
    if collection_path.resolve() == _DATABASE_MIGRATION_ENV.resolve():
        return True
    if config.getoption("run_real_e2e"):
        return None
    try:
        collection_path.resolve().relative_to(_REAL_E2E_ROOT.resolve())
    except ValueError:
        return None
    return True


@pytest.fixture
def installed_agent_checks(monkeypatch):
    """Isolate native installation behavior from separately exercised runtime probes."""
    from powercontext.cli import hosts
    from powercontext.cli.system import Diagnostic, DiagnosticStatus

    monkeypatch.setattr(
        hosts, "doctor_checks", lambda *args, **kwargs: {"integration": Diagnostic(DiagnosticStatus.OK, "available")}
    )


@pytest.fixture
def server_checks(monkeypatch):
    """Exercise native agent diagnostics without contacting an external Server."""
    from powercontext.cli import system

    monkeypatch.setattr(system, "server_diagnostics", lambda **kwargs: {})


@pytest.fixture
def hermes_activation(monkeypatch):
    """Model Hermes' native config writes for filesystem installation scenarios."""
    from subprocess import CompletedProcess

    import yaml

    from powercontext.cli import hermes

    run = hermes._run_hermes_command

    def native(command):
        if command[1:3] not in (["plugins", "enable"], ["memory", "setup"]):
            return run(command)
        path = hermes.hermes_home() / "config.yaml"
        config = yaml.safe_load(path.read_text()) if path.exists() else {}
        if command[1] == "plugins":
            config.setdefault("plugins", {}).setdefault("enabled", []).append("powercontext-command")
        else:
            config.setdefault("memory", {})["provider"] = "powercontext"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(config))
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(hermes, "_run_hermes_command", native)
