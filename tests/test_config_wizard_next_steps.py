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

"""New-user instructions cover remote endpoints, Scope binding, and Profile setup."""

import io
import json
import re
import shlex
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path

import pytest
from typer.testing import CliRunner

import powercontext.cli.config_wizard as wizard
from powercontext.cli.app import create_cli
from powercontext.cli.config import app
from powercontext.cli.config_wizard_ui import WizardUI
from powercontext.cli.native_transport import resolve_host_transport
from powercontext.cli.system import setup_app
from powercontext.env_file import parse_environment
from tests.install_support import stub_installer


@pytest.fixture(autouse=True)
def available_listener(monkeypatch) -> None:
    """Keep instruction tests independent of locally occupied listener ports."""
    monkeypatch.setattr(wizard, "_listener_port_available", lambda host, port: True)


@pytest.mark.parametrize(
    "agents",
    [
        "codex\nother\n\ndefault\nclaude-code\nserver\n\ndefault\n",
        "claude-code\nserver\n\ndefault\ncodex\nother\n\ndefault\n",
    ],
)
def test_mixed_ssh_agents_keep_their_endpoints_and_codex_client_checks(
    tmp_path, agents, monkeypatch, installed_agent_checks
) -> None:
    output = tmp_path / "server.env"
    result = CliRunner().invoke(
        app,
        ["init", "--language", "en", "--output", str(output)],
        input=f"sqlite\n{tmp_path / 'context.db'}\nremote\nbase\ny\nssh\n\nt1\n18000\n{agents}none\ny\n",
    )

    assert result.exit_code == 0, result.output
    client = parse_environment(output.read_text())
    assert client["POWERCONTEXT_CLIENT_SERVER_URL"] == "http://127.0.0.1:18000"
    assert client["POWERCONTEXT_CLAUDE_SERVER_URL"] == "http://127.0.0.1:17429"
    steps = output.with_name("server.env.next-steps.md").read_text()
    assert "Run each Agent's commands on the computer where that Agent will run" in steps
    assert "POWERCONTEXT_CLIENT_SERVER_URL=http://127.0.0.1:17429 powercontext ready" in steps

    setup = next(line for line in steps.splitlines() if "powercontext setup claude-code --source " in line)
    prefix, _, args = setup.partition("powercontext ")
    stub_installer(monkeypatch, "claude-code", lambda request: {})
    result = CliRunner().invoke(create_cli([setup_app]), shlex.split(args), env=client | parse_environment(prefix))
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    "agents",
    [
        "codex\nother\n\ndefault\nopenclaw\nserver\n\ndefault\n",
        "openclaw\nserver\n\ndefault\ncodex\nother\n\ndefault\n",
    ],
)
def test_mixed_ssh_openclaw_keeps_selected_endpoint_for_setup_and_diagnostics(
    tmp_path, agents, monkeypatch, installed_agent_checks
) -> None:
    output = tmp_path / "server.env"
    result = CliRunner().invoke(
        app,
        ["init", "--language", "en", "--output", str(output)],
        input=f"sqlite\n{tmp_path / 'context.db'}\nremote\nbase\ny\nssh\n\nt1\n18000\n{agents}none\ny\n",
    )

    assert result.exit_code == 0, result.output
    client = parse_environment(output.read_text())
    assert client["POWERCONTEXT_CLIENT_SERVER_URL"] == "http://127.0.0.1:18000"
    assert client["POWERCONTEXT_OPENCLAW_BASE_URL"] == "http://127.0.0.1:17429"
    steps = output.with_name("server.env.next-steps.md").read_text()

    setup = next(line for line in steps.splitlines() if "powercontext setup openclaw --source " in line)
    prefix, _, args = setup.partition("powercontext ")
    stub_installer(monkeypatch, "openclaw", lambda request: {})
    result = CliRunner().invoke(create_cli([setup_app]), shlex.split(args), env=client | parse_environment(prefix))
    assert result.exit_code == 0, result.output

    for key, value in client.items():
        monkeypatch.setenv(key, value)
    assert resolve_host_transport("openclaw")[0] == "http://127.0.0.1:17429"


@pytest.mark.parametrize(
    "override_key",
    [
        "POWERCONTEXT_OPENCLAW_BASE_URL",
        "POWERCONTEXT_OPENCLAW_SERVER_URL",
        "POWERCONTEXT_OPENCLAW_ENDPOINT",
    ],
)
def test_rerun_converging_openclaw_endpoint_updates_existing_override(
    tmp_path, override_key, monkeypatch, installed_agent_checks
) -> None:
    output = tmp_path / "server.env"
    first = CliRunner().invoke(
        app,
        ["init", "--language", "en", "--output", str(output)],
        input=(
            f"sqlite\n{tmp_path / 'context.db'}\nremote\nbase\ny\nssh\n\nt1\n18000\n"
            "codex\nother\n\ndefault\nopenclaw\nserver\n\ndefault\nnone\ny\n"
        ),
    )
    assert first.exit_code == 0, first.output
    if override_key != "POWERCONTEXT_OPENCLAW_BASE_URL":
        output.write_text(
            output.read_text().replace("POWERCONTEXT_OPENCLAW_BASE_URL=", f"{override_key}="),
            encoding="utf-8",
        )
    sourced_before_rerun = parse_environment(output.read_text())
    assert sourced_before_rerun[override_key] == "http://127.0.0.1:17429"

    rerun = CliRunner().invoke(
        app,
        ["init", "--language", "en", "--output", str(output)],
        input=(
            "sqlite\n\nconfigure\nremote\nbase\ny\nssh\n\nt1\n18000\n"
            "codex\nother\n\ndefault\nopenclaw\nother\n\ndefault\nnone\ny\n"
        ),
    )
    assert rerun.exit_code == 0, rerun.output
    client = parse_environment(output.read_text())
    assert client["POWERCONTEXT_CLIENT_SERVER_URL"] == "http://127.0.0.1:18000"
    assert client[override_key] == "http://127.0.0.1:18000"

    reloaded_env = sourced_before_rerun | client
    steps = output.with_name("server.env.next-steps.md").read_text()
    setup = next(line for line in steps.splitlines() if "powercontext setup openclaw --source " in line)
    prefix, _, args = setup.partition("powercontext ")
    stub_installer(monkeypatch, "openclaw", lambda request: {})
    setup_result = CliRunner().invoke(
        create_cli([setup_app]), shlex.split(args), env=reloaded_env | parse_environment(prefix)
    )
    assert setup_result.exit_code == 0, setup_result.output

    for key, value in reloaded_env.items():
        monkeypatch.setenv(key, value)
    assert resolve_host_transport("openclaw")[0] == "http://127.0.0.1:18000"


def test_openclaw_endpoint_updates_inherited_process_override_and_edit_network_order(
    tmp_path, monkeypatch, installed_agent_checks
) -> None:
    monkeypatch.setenv("POWERCONTEXT_OPENCLAW_BASE_URL", "http://127.0.0.1:19999")
    output = tmp_path / "server.env"
    result = CliRunner().invoke(
        app,
        ["init", "--language", "en", "--output", str(output)],
        input=f"sqlite\n{tmp_path / 'context.db'}\nlocal\nbase\ny\n\ny\nopenclaw\ndefault\nnone\ny\n",
    )
    assert result.exit_code == 0, result.output
    client = parse_environment(output.read_text())
    assert client["POWERCONTEXT_CLIENT_SERVER_URL"] == "http://127.0.0.1:17429"
    assert client["POWERCONTEXT_OPENCLAW_BASE_URL"] == "http://127.0.0.1:17429"

    monkeypatch.delenv("POWERCONTEXT_OPENCLAW_BASE_URL")
    state = wizard.Wizard(WizardUI("en", interactive=False), {}, {})
    state.agents = ("openclaw",)
    state.agent_addresses = {"openclaw": "http://127.0.0.1:17429"}
    state.client = {"POWERCONTEXT_CLIENT_SERVER_URL": "http://127.0.0.1:18000"}
    assert wizard._client_updates(state)["POWERCONTEXT_OPENCLAW_BASE_URL"] == "http://127.0.0.1:17429"


def _state() -> wizard.Wizard:
    state = wizard.Wizard(WizardUI("en", interactive=False), {}, {})
    state.client = {"POWERCONTEXT_CLIENT_SERVER_URL": "http://127.0.0.1:8000"}
    state.agents = ("claude-code",)
    state.agent_addresses = {"claude-code": "http://127.0.0.1:8000"}
    state.planned_scopes = {"claude-code": "claude-example"}
    return state


def test_scope_binding_reloads_client_environment_before_agent_installation(tmp_path) -> None:
    state = _state()
    client_file = tmp_path / ".env"

    steps = wizard._next_steps(state, tmp_path / ".env", client_file)

    creation = steps.index("POST http://127.0.0.1:8000/v1/scopes")
    installation = steps.index("powercontext setup claude-code")
    assert f". {client_file}" in steps[creation:installation]
    assert "Reload the edited client environment before starting a new Agent" in steps


def _profile_script() -> str:
    state = _state()
    state.features = {"profile"}
    steps = wizard._next_steps(state, Path("/example/.env"), Path("/example/.env"))
    scripts = re.findall(r"python3 - <<'PY'\n(.*?)\nPY", steps, re.DOTALL)
    assert len(scripts) == 1, "Profile setup must include a runnable standard-library Python command"
    return scripts[0]


@pytest.mark.parametrize("existing_version", [None, 7])
def test_profile_setup_uses_current_version_and_review_required(monkeypatch, existing_version) -> None:
    script = _profile_script()
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_SCOPE_ID", "scope_test")
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_AUTHORIZATION", "Bearer test-token")
    requests = []

    def urlopen(request, **kwargs):
        requests.append(request)
        if request.get_method() == "GET":
            if existing_version is None:
                raise urllib.error.HTTPError(request.full_url, 404, "not found", Message(), None)
            return io.BytesIO(
                json.dumps({
                    "scope_id": "scope_test",
                    "generation_enabled": False,
                    "activation_mode": "automatic",
                    "pending_candidate_id": None,
                    "version": existing_version,
                    "updated_at": "2026-09-10T00:00:00Z",
                }).encode()
            )
        return io.BytesIO(json.dumps({"version": (existing_version or 0) + 1}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    exec(compile(script, "generated-profile-setup", "exec"), {})  # noqa: S102 - execute our generated acceptance command

    assert [request.get_method() for request in requests] == ["GET", "PUT"]
    assert all(request.full_url.endswith("/v1/scopes/scope_test/profile-policy") for request in requests)
    assert all(request.get_header("Authorization") == "Bearer test-token" for request in requests)
    assert json.loads(requests[-1].data) == {
        "generation_enabled": True,
        "activation_mode": "review_required",
        "expected_version": existing_version or 0,
    }


def test_profile_setup_stops_on_authentication_failure_without_put(monkeypatch) -> None:
    script = _profile_script()
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_SCOPE_ID", "scope_test")
    requests = []

    def urlopen(request, **kwargs):
        requests.append(request)
        raise urllib.error.HTTPError(request.full_url, 401, "unauthorized", Message(), None)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    with pytest.raises(SystemExit, match="401"):
        exec(compile(script, "generated-profile-setup", "exec"), {})  # noqa: S102 - execute our generated acceptance command
    assert [request.get_method() for request in requests] == ["GET"]


def test_profile_setup_requires_the_agent_scope_before_any_request(monkeypatch) -> None:
    script = _profile_script()
    monkeypatch.delenv("POWERCONTEXT_CLAUDE_SCOPE_ID", raising=False)
    requests = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, **kwargs: requests.append(request))

    with pytest.raises(SystemExit, match="POWERCONTEXT_CLAUDE_SCOPE_ID"):
        exec(compile(script, "generated-profile-setup", "exec"), {})  # noqa: S102 - execute our generated acceptance command
    assert not requests
