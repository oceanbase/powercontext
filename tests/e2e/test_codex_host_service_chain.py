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

"""Actual `codex exec` with the PowerContext plugin against a real PowerContext Server.

`powercontext setup codex` installs the plugin into an isolated Codex home from this checkout and saves the Server
credential there. The hooks are then trusted through Codex's own app-server, as `/hooks` does in the TUI. The host
model is a streamed Responses API fake and the Server's generation model a Chat Completions fake. These cases
establish the local Codex, plugin, and Server chain and the plugin's documented behavior; they do not qualify
live-model behavior, the TUI, or Codex Desktop.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import queue
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from pydantic import AnyHttpUrl, SecretStr

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import InferenceConfig, RuntimeConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import BearerAuthConfig, ServerSettings
from tests.e2e.host_models.responses import ResponsesModelFixture
from tests.e2e.zcode_acceptance.protocol import HostModelFixture, ObserveServer, ToolAction, WireEvidence
from tests.e2e.zcode_acceptance.runner import serve
from tests.git_worktree_support import make_git_layout

REPOSITORY = Path(__file__).resolve().parents[2]
TOKEN = "codex-host-service-chain-token"  # noqa: S105 - non-secret test credential.
FACT_MARKER = "teal-728"
FACT = f"In the synthetic orchid project, the verification color is {FACT_MARKER}."
QUESTION = "Which verification color does the synthetic orchid project use?"


@dataclass
class CodexTurn:
    thread_id: str
    events: list[dict[str, Any]]

    def tool_calls(self) -> list[dict[str, Any]]:
        """MCP tool calls as `codex exec` finished them."""
        return [
            event["item"]
            for event in self.events
            if event["type"] == "item.completed" and event["item"]["type"] == "mcp_tool_call"
        ]


@dataclass
class CodexStack:
    executable: str
    workspace: Path
    environment: dict[str, str]
    log: Path
    model: ResponsesModelFixture
    generation: HostModelFixture
    wire: WireEvidence
    server: httpx.Client
    plugin_id: str

    def run(self, prompt: str, *, resume: str | None = None, **settings: str | None) -> CodexTurn:
        """Run one `codex exec` turn, in a new session or resuming `resume`; None removes a plugin setting."""
        environment = dict(self.environment)
        for name, value in settings.items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value
        command = [self.executable, "exec", "--json", "--cd", str(self.workspace)]
        if resume is not None:
            command += ["resume", resume]
        command.append(prompt)
        try:
            completed = subprocess.run(
                command,
                cwd=self.workspace,
                env=environment,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except subprocess.TimeoutExpired as timeout:
            # Keep what Codex printed before it hung; CI uploads this log on failure.
            with self.log.open("a", encoding="utf-8") as log:
                log.write(f"$ codex {' '.join(command[1:])}\n{_text(timeout.stdout)}\n{_text(timeout.stderr)}\n")
            raise
        with self.log.open("a", encoding="utf-8") as log:
            log.write(f"$ codex {' '.join(command[1:])}\n{completed.stdout}\n{completed.stderr}\n")
        assert completed.returncode == 0, f"codex_exec_exit_{completed.returncode}; see {self.log}"
        try:
            events = [json.loads(line) for line in completed.stdout.splitlines() if line.startswith("{")]
        except ValueError:
            pytest.fail(f"codex_exec_invalid_event; see {self.log}", pytrace=False)
        assert any(event["type"] == "turn.completed" for event in events), f"codex_turn_incomplete; see {self.log}"
        (thread_id,) = [event["thread_id"] for event in events if event["type"] == "thread.started"]
        return CodexTurn(thread_id, events)

    def approve_tool(self, tool: str) -> None:
        """Persist the user's approval of one PowerContext MCP tool in the Codex configuration."""
        approval = {"mcp_servers": {"powercontext": {"tools": {tool: {"approval_mode": "approve"}}}}}
        with _app_server(self.executable, self.environment, self.workspace, self.log) as call:
            call(
                "config/batchWrite",
                {"edits": [{"keyPath": "plugins", "mergeStrategy": "upsert", "value": {self.plugin_id: approval}}]},
            )

    def create_scope(self, title: str) -> str:
        response = self.server.post(
            "/v1/scopes",
            json={"title": title, "summary": "Disposable Codex host acceptance.", "idempotency_key": title},
        )
        response.raise_for_status()
        return response.json()["scope_id"]

    def bind_workspace(self, scope_id: str) -> None:
        # The plugin keys a workspace by the SHA-256 of its resolved Git root.
        external_id = hashlib.sha256(str(self.workspace.resolve()).encode()).hexdigest()
        response = self.server.put(
            "/v1/scope-bindings",
            json={
                "key": {"integration": "codex", "kind": "workspace", "external_id": external_id},
                "scope_id": scope_id,
            },
        )
        response.raise_for_status()

    def session_scope(self, thread_id: str) -> str:
        """The Scope that Codex session `thread_id` is bound to on the Server."""
        response = self.server.post(
            "/v1/scope-bindings/resolve",
            json={"binding_keys": [{"integration": "codex", "kind": "session", "external_id": thread_id}]},
        )
        response.raise_for_status()
        return response.json()["scope_id"]

    def remember(self, scope_id: str, text: str) -> str:
        response = self.server.post(
            "/v1/memory/remember", json={"scope_id": scope_id, "kind": "decision", "text": text}
        )
        response.raise_for_status()
        return response.json()["records"][0]["artifact"]["artifact_id"]

    def flush(self, scope_id: str) -> None:
        """Process every captured Source, as the Server's schedule would; this stack runs none."""
        for _ in range(8):
            response = self.server.post("/v1/memory/flush", json={"scope_id": scope_id})
            response.raise_for_status()
            result = response.json()
            if result["current_cursor"] >= result["high_watermark"] and not result.get("remaining_work"):
                return
        raise AssertionError("memory_flush_did_not_drain")

    def memories(self, scope_id: str) -> dict[str, dict[str, Any]]:
        response = self.server.post("/v1/memory/entries/list", json={"scope_id": scope_id})
        response.raise_for_status()
        return {entry["text"]: entry for entry in response.json()["entries"]}

    def sources(self, scope_id: str) -> list[dict[str, Any]]:
        response = self.server.get(f"/v1/scopes/{scope_id}/sources")
        response.raise_for_status()
        return response.json()["items"]

    def records(self, path: str) -> list[dict[str, Any]]:
        return [record for record in self.wire.records if record["path"] == path]


@pytest.fixture
def codex_stack(tmp_path: Path) -> Iterator[CodexStack]:
    executable = os.environ.get("CODEX_CLI_BIN")
    if not executable:
        pytest.skip("Set CODEX_CLI_BIN to a real Codex CLI; CI runs this in the codex-host job")
    assert Path(executable).is_file(), "CODEX_CLI_BIN must name an existing Codex CLI"
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    codex_home = home / ".codex"
    for directory in (workspace, codex_home, home / "config", home / "data", home / "cache", home / "state"):
        directory.mkdir(parents=True)
    # The plugin keys workspace bindings by Git root.
    subprocess.run(["git", "init", "--quiet", str(workspace)], check=True)  # noqa: S607 - Git from PATH.
    model = ResponsesModelFixture()
    generation = HostModelFixture()
    wire = WireEvidence()
    with ExitStack() as stack:
        model_url = stack.enter_context(serve(model.app))
        generation_url = stack.enter_context(serve(generation.app))
        settings = ServerSettings(
            _env_file=None,  # ty: ignore[unknown-argument] BaseSettings runtime option.
            workspace=workspace,
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'server.db'}"),
            auth=BearerAuthConfig(enabled=True, token=SecretStr(TOKEN)),
            # No memory schedule: captured prompts become Memory only when a case flushes them.
            runtime=RuntimeConfig(artifact_processing_families=("memory",)),
            inference=InferenceConfig(
                generation_model="openai-chat:memory-fixture",
                generation_base_url=AnyHttpUrl(generation_url + "/v1"),
                generation_headers={"Authorization": SecretStr("Bearer synthetic-generation-only")},
            ),
        )
        app = create_server_app(settings=settings)
        base_url = stack.enter_context(serve(ObserveServer(app, wire)))
        server = stack.enter_context(
            httpx.Client(base_url=base_url, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=15)
        )
        (codex_home / "config.toml").write_text(_codex_config(model_url), encoding="utf-8")
        environment = _isolated_environment(home, codex_home, tmp_path)
        log = tmp_path / "codex.log"
        _install_plugin(executable, environment, base_url, tmp_path, log)
        plugin_id = _trust_plugin_hooks(executable, environment, workspace, log)
        yield CodexStack(executable, workspace, environment, log, model, generation, wire, server, plugin_id)


def _text(output: str | bytes | None) -> str:
    return output.decode(errors="replace") if isinstance(output, bytes) else output or ""


def _codex_config(model_url: str) -> str:
    # Codex 0.167 accepts only the Responses wire API for a custom provider. Plain HTTP streaming and no retries keep
    # a fixture failure from turning into a long wait. The plugin's MCP server is optional, and Codex otherwise lists
    # the first turn's tools after one second whether or not it has connected. A grace of 0 makes Codex wait for it,
    # up to the server's 10 s startup timeout, before the first model request.
    return f"""\
model = "fixture"
model_provider = "fixture"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
check_for_update_on_startup = false
mcp_optional_startup_grace_ms = 0

[analytics]
enabled = false

[model_providers.fixture]
name = "fixture"
base_url = "{model_url}/v1"
wire_api = "responses"
env_key = "CODEX_FIXTURE_MODEL_KEY"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
"""


def _isolated_environment(home: Path, codex_home: Path, tmp_path: Path) -> dict[str, str]:
    # Retain downloaded artifacts across cases, while each case builds its own installed plugin environment.
    uv_cache = subprocess.run(["uv", "cache", "dir"], capture_output=True, text=True, check=True).stdout.strip()  # noqa: S607
    # Proxies would route the loopback Server and model traffic away from this host.
    prefixes = ("POWERCONTEXT_", "CODEX_", "OPENAI_", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(prefixes) and not name.upper().endswith("_PROXY")
    }
    environment.update(
        HOME=str(home),
        USERPROFILE=str(home),
        CODEX_HOME=str(codex_home),
        XDG_CONFIG_HOME=str(home / "config"),
        XDG_DATA_HOME=str(home / "data"),
        XDG_CACHE_HOME=str(home / "cache"),
        XDG_STATE_HOME=str(home / "state"),
        UV_CACHE_DIR=uv_cache,
        # Setup and the hooks both read this, so the hooks reuse the environment setup built; uv rebuilds it for a
        # different interpreter. Without managed interpreters in the isolated home, both use the one running the tests.
        UV_PYTHON=sys.executable,
        POWERCONTEXT_CLIENT_CONFIG_FILE=str(tmp_path / "clients.json"),
        CODEX_FIXTURE_MODEL_KEY="synthetic-only",
        # A loaded runner must not turn a slow Server reply into a silently skipped preparation or capture.
        POWERCONTEXT_CODEX_REQUEST_TIMEOUT_SECONDS="5",
        POWERCONTEXT_CODEX_HTTP_BUDGET_SECONDS="8",
    )
    return environment


def _install_tool(path: Path, command: list[str], phase: str, log: Path, *, fallback: str = "") -> None:
    # Preserve native stdout/stderr for setup's JSON/error handling and stream a copy to the case log.
    # Only the setup subprocess sees these shims. Native hooks and codex exec use their normal PATH.
    passthrough = f'if [[ "$1" != sync ]]; then exec {shlex.quote(fallback)} "$@"; fi\n' if fallback else ""
    path.write_text(
        "#!/usr/bin/env bash\n"
        + passthrough
        + f"""phase="{phase}"
printf '[setup] %s started pid=%s\n' "$phase" "$$" >> {shlex.quote(str(log))}
SECONDS=0
{shlex.join(command)} "$@" > >(tee -a {shlex.quote(str(log))}) 2> >(tee -a {shlex.quote(str(log))} >&2)
status=$?
wait
printf '\n[setup] %s exited status=%s elapsed=%ss\n' "$phase" "$status" "$SECONDS" >> {shlex.quote(str(log))}
exit "$status"
""",
        encoding="utf-8",
    )
    path.chmod(0o755)


def _stop_plugin_setup(process: subprocess.Popen[bytes]) -> None:
    if os.name != "posix":
        process.kill()
        return
    # On macOS an exited group can consist only of zombies reparented to launchd.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)
        # The shared installer restores the original lock on SIGTERM. Bound the wait even
        # if a native process ignores the signal or an orphan remains as a zombie.
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            process.poll()
            os.killpg(process.pid, 0)
            time.sleep(0.02)
        os.killpg(process.pid, signal.SIGKILL)


def _install_plugin(executable: str, environment: dict[str, str], base_url: str, tmp_path: Path, log: Path) -> None:
    """Run `powercontext setup codex` from this checkout, with the Codex under test first on PATH."""
    setup_environment = dict(environment)
    setup_environment["PATH"] = os.pathsep.join((str(Path(executable).parent), environment.get("PATH", "")))
    # Setup saves this credential for the hooks and the MCP header helper; `codex exec` runs without it.
    setup_environment["POWERCONTEXT_CODEX_AUTHORIZATION"] = f"Bearer {TOKEN}"
    setup_environment["PYTHONPATH"] = str(REPOSITORY / "src")
    if os.name == "posix":
        path = setup_environment["PATH"]
        tools = tmp_path / "setup-tools"
        tools.mkdir()
        _install_tool(tools / "codex", [executable], "codex $1 $2", log)
        if uv := shutil.which("uv", path=path):
            command = [uv]
            if installer := setup_environment.get("PC_CI_PYTHON_INSTALLER"):
                # Resolve the real uv on the original PATH in the shared adapter, avoiding recursive shims.
                command = ["/usr/bin/env", f"PATH={path}", sys.executable, installer]
                proxy = {key: value for key, value in os.environ.items() if key.upper().endswith("_PROXY")}
                mirror = urlsplit(setup_environment.get("PC_CI_PYTHON_MIRROR", "")).hostname or ""
                bypass = [*proxy.get("NO_PROXY", "").split(","), *proxy.get("no_proxy", "").split(","), mirror]
                no_proxy = ",".join(dict.fromkeys(filter(None, [*bypass, "localhost", "127.0.0.1", "::1"])))
                setup_environment.update(proxy, NO_PROXY=no_proxy, no_proxy=no_proxy)
            _install_tool(tools / "uv", command, "uv sync", log, fallback=uv)
        setup_environment["PATH"] = os.pathsep.join((str(tools), path))
    script = (
        "import sys; from powercontext.cli.installation import setup; "
        "setup('codex', source=sys.argv[1], server_url=sys.argv[2])"
    )
    with (
        log.open("a", encoding="utf-8") as output,
        subprocess.Popen(
            [sys.executable, "-u", "-c", script, str(REPOSITORY), base_url],
            cwd=tmp_path,
            env=setup_environment,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=os.name == "posix",
        ) as process,
    ):
        start = time.monotonic()
        print(f"$ powercontext setup codex (pid={process.pid})", file=output, flush=True)
        try:
            result = process.wait(timeout=180)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            print(f"[setup] {type(error).__name__} after {time.monotonic() - start:.2f}s", file=output, flush=True)
            error.add_note(f"Codex setup diagnostics: {log}")
            _stop_plugin_setup(process)
            raise
        if result:
            # A native command can time out inside setup before the fixture's own deadline.
            _stop_plugin_setup(process)
        print(f"[setup] exit={result} elapsed={time.monotonic() - start:.2f}s", file=output, flush=True)
    assert result == 0, f"powercontext_setup_codex_failed; see {log}"


@pytest.mark.skipif(os.name != "posix", reason="Uses POSIX process groups to exercise setup timeout cleanup")
def test_codex_setup_timeout_keeps_native_output_and_stops_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "installer-pids"
    executable = tmp_path / "codex"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print('native setup stdout', flush=True)\n"
        "print('native setup stderr', file=sys.stderr, flush=True)\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(f'{{os.getpid()}} {{child.pid}}')\n"
        "child.wait()\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)

    def short_timeout(timeout: float | None) -> float | None:
        if timeout != 180:
            return timeout
        deadline = time.monotonic() + 20
        while not pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.01)
        return 0.2

    class SetupPopen(subprocess.Popen[bytes]):
        def wait(self, timeout: float | None = None) -> int:
            return super().wait(short_timeout(timeout))

    monkeypatch.setattr(subprocess, "Popen", SetupPopen)
    log = tmp_path / "codex.log"
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            _install_plugin(str(executable), {"PATH": os.environ["PATH"]}, "http://127.0.0.1:1", tmp_path, log)
        diagnostics = log.read_text(encoding="utf-8")
        assert "codex plugin marketplace" in diagnostics
        assert "native setup stdout" in diagnostics
        assert "native setup stderr" in diagnostics
        for pid in pid_file.read_text().split():
            status = subprocess.run(
                ["ps", "-o", "stat=", "-p", pid],  # noqa: S607 - inspect the spawned test process.
                check=False,
                capture_output=True,
                text=True,
            ).stdout.strip()
            assert not status or status.startswith("Z"), f"setup descendant {pid} is still running: {status}"
    finally:
        if pid_file.exists():
            for pid in pid_file.read_text().split():
                with suppress(ProcessLookupError):
                    os.kill(int(pid), signal.SIGKILL)


@contextmanager
def _app_server(
    executable: str, environment: dict[str, str], workspace: Path, log: Path
) -> Iterator[Callable[..., Any]]:
    """Call Codex's own app-server over stdio, as its TUI does."""
    with log.open("a", encoding="utf-8") as stderr:
        process = subprocess.Popen(
            [executable, "app-server"],
            cwd=workspace,
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
        )
    assert process.stdin is not None and process.stdout is not None
    stdin, stdout = process.stdin, process.stdout
    lines: queue.Queue[str] = queue.Queue()
    threading.Thread(target=lambda: [lines.put(line) for line in stdout], daemon=True).start()
    identifiers = iter(range(1, 1_000))

    def call(method: str, params: dict[str, Any]) -> Any:
        identifier = next(identifiers)
        stdin.write(json.dumps({"jsonrpc": "2.0", "id": identifier, "method": method, "params": params}) + "\n")
        stdin.flush()
        while True:
            # Notifications may precede the response.
            try:
                message = json.loads(lines.get(timeout=30))
            except queue.Empty:
                raise AssertionError(f"codex_app_server_{method}_timeout") from None
            if message.get("id") == identifier:
                assert "error" not in message, f"codex_app_server_{method}_failed"
                return message["result"]

    try:
        call("initialize", {"clientInfo": {"name": "powercontext-e2e", "version": "0"}})
        stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n")
        yield call
    finally:
        stdin.close()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


def _trust_plugin_hooks(executable: str, environment: dict[str, str], workspace: Path, log: Path) -> str:
    """Trust each plugin hook at the hash Codex reports, as the TUI's `/hooks` review does; return the plugin id."""
    with _app_server(executable, environment, workspace, log) as call:
        hooks = [
            hook
            for entry in call("hooks/list", {"cwds": [str(workspace)]})["data"]
            for hook in entry["hooks"]
            if (hook.get("pluginId") or "").startswith("powercontext@")
        ]
        assert {hook["eventName"] for hook in hooks} == {"sessionStart", "userPromptSubmit", "preToolUse", "stop"}
        state = {hook["key"]: {"trusted_hash": hook["currentHash"]} for hook in hooks}
        call("config/batchWrite", {"edits": [{"keyPath": "hooks.state", "mergeStrategy": "upsert", "value": state}]})
        trusted = call("hooks/list", {"cwds": [str(workspace)]})["data"]
        assert {hook["trustStatus"] for entry in trusted for hook in entry["hooks"] if hook["key"] in state} == {
            "trusted"
        }
    return hooks[0]["pluginId"]


def test_codex_prompt_is_recalled_in_a_later_session(codex_stack: CodexStack, task_outcome_guidance: str) -> None:
    credential = "sk-codexe2ecredential0123456789"
    first = codex_stack.run(FACT)
    codex_stack.run(f"Deploy the synthetic orchid project with {credential} today.", resume=first.thread_id)
    scope_id = codex_stack.session_scope(first.thread_id)
    # The credential prompt reached the model but was not captured.
    assert [item["content"] for item in codex_stack.sources(scope_id)] == [FACT]
    assert codex_stack.records("/v1/sources/content")[0]["request"]["metadata"]["session_id"] == first.thread_id
    codex_stack.flush(scope_id)
    assert FACT in codex_stack.memories(scope_id)

    start = len(codex_stack.model.requests)
    second = codex_stack.run(QUESTION)
    assert codex_stack.session_scope(second.thread_id) == scope_id
    prepared = codex_stack.records("/v1/context/prepare")[-1]["response"]
    assert prepared["status"] == "ready"
    assert FACT_MARKER in prepared["content"]
    # The new session's first model request carries the prepared context unchanged, after the user's prompt.
    sent = codex_stack.model.texts(codex_stack.model.requests[start])
    hook_context = f"{task_outcome_guidance}\n\n{prepared['content']}"
    assert 0 <= sent.find(QUESTION) < sent.find(hook_context)

    queries = [record["request"]["query"] for record in codex_stack.records("/v1/context/prepare")]
    assert queries == [FACT, "Deploy the synthetic orchid project with [REDACTED] today.", QUESTION]
    server_side = [codex_stack.wire.arrivals, codex_stack.wire.records, codex_stack.generation.generation_requests]
    assert credential not in json.dumps(server_side)


def test_codex_replays_guidance_only_messages(codex_stack: CodexStack, task_outcome_guidance: str) -> None:
    scope_id = codex_stack.create_scope("Guidance-only Codex session")
    codex_stack.bind_workspace(scope_id)
    prompts = ("First orchid prompt.", "Continue with the orchids.", "Check the orchid progress.")
    thread_id = None
    for count, prompt in enumerate(prompts, start=1):
        start = len(codex_stack.model.requests)
        turn = codex_stack.run(prompt, resume=thread_id, POWERCONTEXT_CODEX_PROMPT_RECALL="false")
        thread_id = turn.thread_id
        items = codex_stack.model.requests[start]["input"]
        guidance_indices = [
            index
            for index, item in enumerate(items)
            if item.get("type") == "message"
            and item.get("role") == "developer"
            and item["content"] == [{"type": "input_text", "text": task_outcome_guidance}]
        ]
        # A fresh, bare developer message follows the current prompt, and Codex replays the earlier ones.
        assert len(guidance_indices) == count
        assert any(
            item.get("role") == "user" and {"type": "input_text", "text": prompt} in item["content"]
            for item in items[: guidance_indices[-1]]
        )
        assert turn.tool_calls() == []

    assert thread_id is not None
    assert codex_stack.session_scope(thread_id) == scope_id
    assert codex_stack.records("/v1/context/prepare") == []
    assert [item["content"] for item in codex_stack.sources(scope_id)] == list(prompts)


def test_codex_resumed_session_keeps_its_scope(codex_stack: CodexStack) -> None:
    first_scope = codex_stack.create_scope("First Codex workspace")
    second_scope = codex_stack.create_scope("Second Codex workspace")
    codex_stack.bind_workspace(first_scope)
    first = codex_stack.run("First synthetic orchid prompt.")

    # A later workspace binding governs new sessions; a resumed one keeps the Scope it resolved at startup.
    codex_stack.bind_workspace(second_scope)
    codex_stack.run("Resumed synthetic orchid prompt.", resume=first.thread_id)
    fresh = codex_stack.run("Fresh synthetic orchid prompt.")

    assert [item["content"] for item in codex_stack.sources(first_scope)] == [
        "First synthetic orchid prompt.",
        "Resumed synthetic orchid prompt.",
    ]
    assert [item["content"] for item in codex_stack.sources(second_scope)] == ["Fresh synthetic orchid prompt."]
    assert (codex_stack.session_scope(first.thread_id), codex_stack.session_scope(fresh.thread_id)) == (
        first_scope,
        second_scope,
    )
    bootstraps = [record["request"]["lifecycle"] for record in codex_stack.records("/v1/context/bootstrap")]
    assert bootstraps == ["startup", "resume", "startup"]


def test_codex_linked_worktree_falls_back_to_its_checkout_binding(
    codex_stack: CodexStack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = make_git_layout(tmp_path / "git", monkeypatch)
    worktree = replace(codex_stack, workspace=layout.worktree)
    checkout_scope = codex_stack.create_scope("Codex checkout")
    replace(codex_stack, workspace=layout.checkout).bind_workspace(checkout_scope)

    # Until the worktree has a binding of its own, its sessions resolve its checkout's Scope.
    unbound = worktree.run("Synthetic orchid prompt from the unbound worktree.")
    assert codex_stack.session_scope(unbound.thread_id) == checkout_scope
    assert [item["content"] for item in codex_stack.sources(checkout_scope)] == [
        "Synthetic orchid prompt from the unbound worktree."
    ]

    # The worktree's own binding wins over its checkout's.
    worktree_scope = codex_stack.create_scope("Codex worktree")
    worktree.bind_workspace(worktree_scope)
    bound = worktree.run("Synthetic orchid prompt from the bound worktree.")
    assert codex_stack.session_scope(bound.thread_id) == worktree_scope
    assert [item["content"] for item in codex_stack.sources(worktree_scope)] == [
        "Synthetic orchid prompt from the bound worktree."
    ]


def test_codex_bootstrap_context_reaches_the_first_model_request(codex_stack: CodexStack) -> None:
    scope_id = codex_stack.create_scope("Codex bootstrap")
    codex_stack.bind_workspace(scope_id)
    bootstrap = "The synthetic orchid project always runs its release checklist before tagging."
    artifact_id = codex_stack.remember(scope_id, bootstrap)
    path = f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/tags"
    tags = codex_stack.server.get(path)
    tags.raise_for_status()
    codex_stack.server.put(
        path, json={"tags": ["bootstrap-context"]}, headers={"If-Match": tags.headers["ETag"]}
    ).raise_for_status()

    prompt = "Start the synthetic orchid release."
    codex_stack.run(prompt, POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT="true")
    # Startup context precedes the first prompt, and the turn's own preparation does not repeat it.
    sent = codex_stack.model.texts(codex_stack.model.requests[-1])
    assert sent.count(bootstrap) == 1
    assert 0 <= sent.find(bootstrap) < sent.find(prompt)
    receipts = codex_stack.records("/v1/context/bootstrap/receipts")
    assert [record["request"]["outcome"] for record in receipts] == ["injected"]
    prepared = codex_stack.records("/v1/context/prepare")[-1]
    assert prepared["request"]["bootstrap_receipt_id"] == receipts[0]["request"]["receipt_id"]
    assert prepared["response"]["status"] == "empty"

    # Bootstrap context is opt-in; without it only prompt-time recall supplies the Memory, after the prompt.
    codex_stack.run(prompt)
    sent = codex_stack.model.texts(codex_stack.model.requests[-1])
    assert 0 <= sent.find(prompt) < sent.find(bootstrap)
    assert "BEGIN_POWERCONTEXT_BOOTSTRAP_CONTEXT_V1" not in sent
    assert "bootstrap_receipt_id" not in codex_stack.records("/v1/context/prepare")[-1]["request"]


def test_codex_memory_tools_write_to_the_session_scope_after_approval(codex_stack: CodexStack) -> None:
    other_scope = codex_stack.create_scope("Another Codex project")
    decision = "The synthetic kestrel project uses coral-512 as its verification color."
    # The model names another Scope; the plugin binds every data-plane call to the session's own Scope.
    remember = ("remember_memory", {"kind": "decision", "text": decision, "scope_id": other_scope})
    codex_stack.model.plan([remember])
    declined = codex_stack.run("Save the kestrel verification color decision.")
    scope_id = codex_stack.session_scope(declined.thread_id)
    # A Memory write needs approval, which `codex exec` cannot ask for, so nothing reaches the Server.
    assert [(call["tool"], call["status"]) for call in declined.tool_calls()] == [("remember_memory", "failed")]
    assert codex_stack.wire.calls("remember_memory") == []
    assert codex_stack.memories(scope_id) == {}

    codex_stack.approve_tool("remember_memory")
    codex_stack.model.plan([remember, ("search_memory", {"query": "kestrel verification color", "mode": "fts"})])
    approved = codex_stack.run("Yes, save it and check that it is there.", resume=declined.thread_id)
    assert [(call["tool"], call["status"]) for call in approved.tool_calls()] == [
        ("remember_memory", "completed"),
        ("search_memory", "completed"),
    ]
    assert decision in codex_stack.memories(scope_id)
    assert codex_stack.memories(other_scope) == {}
    found = codex_stack.wire.result("search_memory")
    assert decision in json.dumps(found)


def test_codex_recall_and_capture_settings_are_independent(codex_stack: CodexStack) -> None:
    turn = codex_stack.run(FACT, POWERCONTEXT_CODEX_PROMPT_RECALL="false")
    scope_id = codex_stack.session_scope(turn.thread_id)
    assert codex_stack.records("/v1/context/prepare") == []
    assert [item["content"] for item in codex_stack.sources(scope_id)] == [FACT]

    codex_stack.run(QUESTION, POWERCONTEXT_CODEX_CAPTURE_PROMPTS="false")
    assert [record["request"]["query"] for record in codex_stack.records("/v1/context/prepare")] == [QUESTION]
    assert [item["content"] for item in codex_stack.sources(scope_id)] == [FACT]

    unsent = "A synthetic orchid prompt that stays on this host."
    codex_stack.run(unsent, POWERCONTEXT_CODEX_PROMPT_RECALL="false", POWERCONTEXT_CODEX_CAPTURE_PROMPTS="false")
    assert unsent in codex_stack.model.texts(codex_stack.model.requests[-1])
    assert unsent not in json.dumps([codex_stack.wire.arrivals, codex_stack.wire.records])


@pytest.mark.skipif(os.name != "posix", reason="Interrupt the native CLI with SIGINT.")
def test_codex_stop_supplies_final_text_for_session_capture(tmp_path):
    executable = os.environ.get("CODEX_CLI_BIN")
    if not executable:
        pytest.skip("Set CODEX_CLI_BIN to exercise the real Codex CLI.")
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    environment = _isolated_environment(tmp_path / "home", codex_home, tmp_path)
    environment["CODEX_FIXTURE_MODEL_KEY"] = "local-fixture"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    hook_result = tmp_path / "hook-result.json"
    hook = tmp_path / "capture.py"
    hook.write_text(
        """import json, os, pathlib, sys, urllib.error, urllib.request
event = json.load(sys.stdin)
final = event.get("last_assistant_message")
if isinstance(final, str) and final.strip():
    raw = json.dumps({
        "type": "powercontext.session.v1",
        "session_id": event["session_id"],
        "messages": [
            {"role": "user", "content": os.environ["SESSION_PROBE_PROMPT"]},
            {"role": "assistant", "content": final},
        ],
    })
    request = urllib.request.Request(
        os.environ["SESSION_PROBE_URL"] + "/v1/sources/content",
        data=json.dumps({
            "scope_id": os.environ["SESSION_PROBE_SCOPE"],
            "source_id": os.environ["SESSION_PROBE_SOURCE"],
            "content": raw,
        }).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            status = response.status
    except urllib.error.HTTPError as error:
        status = error.code
    pathlib.Path(os.environ["SESSION_PROBE_RESULT"]).write_text(json.dumps({"status": status, "final": final}))
""",
        encoding="utf-8",
    )
    hooks = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": shlex.join((sys.executable, str(hook)))}]}]}}
    (codex_home / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    server = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'capture.db'}"),
            runtime=RuntimeConfig(artifact_processing_families=()),
        )
    )
    model = ResponsesModelFixture()
    waiting, blocked, release = threading.Event(), threading.Event(), threading.Event()

    @model.app.middleware("http")
    async def stall_model(request, call_next):
        if waiting.is_set():
            blocked.set()
            await asyncio.to_thread(release.wait, 20)
        return await call_next(request)

    command = [
        executable,
        "exec",
        "--json",
        "--ephemeral",
        "--skip-git-repo-check",
        "--dangerously-bypass-hook-trust",
    ]
    with serve(model.app) as model_url, serve(server) as server_url, httpx.Client(base_url=server_url) as client:
        (codex_home / "config.toml").write_text(_codex_config(model_url), encoding="utf-8")
        scope = client.post("/v1/scopes", json={"title": "Capture", "summary": "Probe", "idempotency_key": "probe"})
        scope.raise_for_status()
        scope_id = scope.json()["scope_id"]
        environment.update(
            SESSION_PROBE_URL=server_url,
            SESSION_PROBE_SCOPE=scope_id,
            SESSION_PROBE_RESULT=str(hook_result),
        )
        turns: tuple[tuple[str, list[ToolAction], int], ...] = (
            ("direct", [], 202),
            ("tool", [("exec_command", {"cmd": "printf session-probe"})], 202),
            ("", [], 422),
        )
        for source_id, actions, expected_status in turns:
            prompt = f"Synthetic turn {expected_status} {source_id}."
            model.plan(actions)
            prior_requests = len(model.requests)
            hook_result.unlink(missing_ok=True)
            environment.update(SESSION_PROBE_PROMPT=prompt, SESSION_PROBE_SOURCE=source_id)
            run = subprocess.run(
                [*command, prompt],
                cwd=workspace,
                env=environment,
                capture_output=True,
                text=True,
                timeout=35,
                check=False,
            )
            assert run.returncode == 0, run.stderr
            events = [json.loads(line) for line in run.stdout.splitlines() if line.startswith("{")]
            finished = [
                event["item"]["text"]
                for event in events
                if event["type"] == "item.completed" and event["item"]["type"] == "agent_message"
            ]
            assert len(model.requests) == prior_requests + len(actions) + 1
            assert hook_result.exists(), run.stderr
            observed = json.loads(hook_result.read_text(encoding="utf-8"))
            assert observed["status"] == expected_status
            assert finished == [observed["final"]]
            if source_id:
                result = client.get(f"/v1/scopes/{scope_id}/sources/content/{source_id}")
                result.raise_for_status()
                assert json.loads(result.json()["content"])["messages"] == [
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": observed["final"]},
                ]

        model.plan()
        hook_result.unlink(missing_ok=True)
        environment.update(SESSION_PROBE_PROMPT="Interrupted turn.", SESSION_PROBE_SOURCE="interrupted")
        waiting.set()
        with subprocess.Popen(
            [*command, "Interrupted turn."],
            cwd=workspace,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as run:
            try:
                assert blocked.wait(15), "Codex did not reach the model before interruption."
                run.send_signal(signal.SIGINT)
                stdout, _ = run.communicate(timeout=10)
            finally:
                release.set()
                if run.poll() is None:
                    run.kill()
                    run.communicate(timeout=5)
        events = [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]
        assert all(event["type"] != "turn.completed" for event in events)
        assert not hook_result.exists()
        assert client.get(f"/v1/scopes/{scope_id}/sources/content/interrupted").status_code == 404
