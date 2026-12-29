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

"""Compose must wait for database and Server readiness before starting the harness."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="The Compose launcher requires a POSIX shell")


def _run(tmp_path, monkeypatch, *, vector=False, code=False, failed_action=""):
    commands = tmp_path / "bin"
    commands.mkdir()
    events = tmp_path / "events.jsonl"
    # Run the shell launcher against a fake Compose process.
    executable = (
        f"#!{sys.executable}\n"
        + r"""
import json
import os
import sys
from pathlib import Path

def record(action):
    event = {"action": action}
    if not os.environ["BUB_TEST_FAILED_ACTION"]:
        event["model"] = os.getenv("POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL")
        event["code"] = os.environ["POWERCONTEXT_SERVER_CODE"]
    with Path(os.environ["BUB_TEST_EVENTS"]).open("a") as output:
        output.write(json.dumps(event) + "\n")

args = sys.argv[1:]
if "--entrypoint" in args:
    raise SystemExit("unexpected maintenance process")
if "up" in args:
    assert "--wait" in args
    action = args[-1]
    record(action)
    if action == os.environ.get("BUB_TEST_FAILED_ACTION"):
        raise SystemExit(9)
elif "run" in args and "harness" in args:
    record("harness")
"""
    )
    path = commands / "docker"
    path.write_text(executable, encoding="utf-8")
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{commands}{os.pathsep}{os.defpath}")
    monkeypatch.setenv("POWERCONTEXT_VERSION", "1.4.1")
    monkeypatch.setenv("GITHUB_SHA", "compose-regression")
    monkeypatch.setenv("POWERCONTEXT_E2E_DATABASE", "oceanbase")
    monkeypatch.setenv("POWERCONTEXT_E2E_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "oceanbase")
    monkeypatch.setenv(
        "POWERCONTEXT_SERVER_DATABASE_URL", "mysql+aoceanbase://test@database.invalid:2881/test?charset=utf8mb4"
    )
    monkeypatch.setenv("POWERCONTEXT_SERVER_CODE", json.dumps({"enabled": code}))
    monkeypatch.setenv("BUB_TEST_EVENTS", str(events))
    monkeypatch.setenv("BUB_TEST_FAILED_ACTION", failed_action)
    if vector:
        monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL", "openai:test-embedding")
        monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID", "test-embedding")
        monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION", "3")
    else:
        for key in ("MODEL", "PROFILE_ID", "DIMENSION"):
            monkeypatch.delenv(f"POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_{key}", raising=False)
    result = subprocess.run(
        ["/bin/sh", str(_ROOT / "e2e/bub/run.sh"), "acceptance"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return result, [json.loads(line) for line in events.read_text().splitlines()] if events.exists() else []


@pytest.mark.parametrize(("vector", "code"), [(False, False), (True, False), (False, True), (True, True)])
def test_oceanbase_compose_preserves_profile_and_starts_server_before_harness(tmp_path, monkeypatch, vector, code):
    from powercontext.server.settings import ServerSettings

    result, events = _run(tmp_path, monkeypatch, vector=vector, code=code)
    assert result.returncode == 0, result.stderr
    assert [event["action"] for event in events] == ["oceanbase", "powercontext", "harness"]
    # Parse the profile once here instead of importing the Server in every fake Docker process.
    settings = ServerSettings()
    assert (settings.inference.embedding_model is not None) is vector
    assert settings.code.enabled is code
    for event in events:
        assert event["model"] == settings.inference.embedding_model
        assert json.loads(event["code"]) == {"enabled": code}


@pytest.mark.parametrize("failed_action", ["oceanbase", "powercontext"])
def test_oceanbase_compose_waits_for_database_and_server_before_harness(tmp_path, monkeypatch, failed_action):
    result, events = _run(tmp_path, monkeypatch, vector=True, code=True, failed_action=failed_action)
    assert result.returncode != 0
    actions = [event["action"] for event in events]
    assert failed_action in actions
    if failed_action == "oceanbase":
        assert "powercontext" not in actions
    assert "harness" not in actions


@pytest.mark.parametrize(
    ("database", "replay_status", "probe_status"),
    [("oceanbase", 0, 0), ("oceanbase", 7, 0), ("oceanbase", 7, 19), ("oceanbase", 124, 0), ("sqlite", 7, 0)],
)
def test_replay_failure_preserves_diagnostics_before_teardown(
    tmp_path, monkeypatch, database, replay_status, probe_status
):
    commands = tmp_path / "bin"
    commands.mkdir()
    alive = tmp_path / "container-alive"
    diagnostics = tmp_path / "diagnostics"
    # Run the launcher and real collector. Substitute Docker to model a container
    # whose diagnostics become unavailable after down; this is not engine acceptance.
    executable = (
        f"#!{sys.executable}\n"
        + r"""
import os
import sys
from pathlib import Path

args = sys.argv[1:]
if Path(sys.argv[0]).name == "timeout":
    # Deadline enforcement is covered by the collector's Linux tests.
    os.execvp(args[2], args[2:])
alive = Path(os.environ["BUB_TEST_ALIVE"])
if args[0] == "compose":
    if "up" in args:
        alive.touch()
    elif "down" in args:
        alive.unlink(missing_ok=True)
    elif "ps" in args:
        assert alive.exists()
        print("test-oceanbase")
    elif "run" in args and "harness" in args:
        raise SystemExit(int(os.environ["BUB_TEST_REPLAY_STATUS"]))
else:
    assert alive.exists(), "diagnostics requested after container teardown"
    print("diagnostic evidence")
    raise SystemExit(int(os.environ["BUB_TEST_PROBE_STATUS"]))
"""
    )
    for name in ("docker", "timeout"):
        path = commands / name
        path.write_text(executable, encoding="utf-8")
        path.chmod(0o755)
    (commands / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", f"{commands}{os.pathsep}{os.defpath}")
    monkeypatch.setenv("POWERCONTEXT_VERSION", "1.4.1")
    monkeypatch.setenv("GITHUB_SHA", "compose-diagnostics-regression")
    monkeypatch.setenv("POWERCONTEXT_E2E_DATABASE", database)
    monkeypatch.setenv("POWERCONTEXT_E2E_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("POWERCONTEXT_E2E_OCEANBASE_DIAGNOSTICS", str(diagnostics))
    monkeypatch.setenv("BUB_TEST_ALIVE", str(alive))
    monkeypatch.setenv("BUB_TEST_REPLAY_STATUS", str(replay_status))
    monkeypatch.setenv("BUB_TEST_PROBE_STATUS", str(probe_status))
    result = subprocess.run(
        ["/bin/sh", str(_ROOT / "e2e/bub/run.sh"), "acceptance"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == replay_status, result.stderr
    assert not alive.exists(), "diagnostics must not prevent container teardown"
    if database == "oceanbase" and replay_status:
        snapshot = json.loads((diagnostics / "snapshot.json").read_text())
        assert snapshot["exit_codes"]
        assert set(snapshot["exit_codes"].values()) == {probe_status}
        assert "diagnostic evidence" in (diagnostics / "locks.txt").read_text()
    else:
        assert not diagnostics.exists()
