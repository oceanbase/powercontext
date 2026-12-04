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


"""Exercise Antigravity through public CLI commands and the installed host hooks."""

import asyncio
import json
import os
import shlex
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from pydantic import SecretStr
from typer.testing import CliRunner

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.cli.app import create_cli
from powercontext.server.factory import create_server_app
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, McpConfig, ServerSettings
from tests.e2e.server_startup import wait_for_server_startup

ROOT = Path(__file__).parents[1]
MCP_SERVER = "powercontext_memory"


def _installed_hook(bundle, event):
    group = json.loads((bundle / "hooks.json").read_text(encoding="utf-8"))["powercontext"]
    handler = group[event][0]
    if event == "PreToolUse":
        assert handler["matcher"] == "call_mcp_tool|mcp_powercontext_memory_resolve_scope_binding"
        handler = handler["hooks"][0]
    command = handler["command"]
    arguments = command if os.name == "nt" else shlex.split(command)

    def invoke(payload):
        result = subprocess.run(
            arguments, cwd=bundle, input=json.dumps(payload), text=True, capture_output=True, timeout=10, check=False
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    return invoke


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(tmp_path / "clients.json"))
    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_STATE_DIR", str(tmp_path / "hook-state"))
    monkeypatch.setenv("POWERCONTEXT_DIAGNOSTIC_STATE_FILE", str(tmp_path / "diagnostics.json"))
    monkeypatch.chdir(tmp_path)


def test_antigravity_setup_configure_and_doctor(tmp_path, monkeypatch, server_checks):
    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION", "fixture-token")
    runner, cli = CliRunner(), create_cli()
    result = runner.invoke(
        cli, ["setup", "antigravity", "--source", str(ROOT), "--server-url", "https://memory.example", "--json"]
    )
    assert result.exit_code == 0, result.output
    bundle = tmp_path / ".gemini/config/plugins/powercontext"
    assert json.loads((bundle / "plugin.json").read_text(encoding="utf-8"))["name"] == "powercontext"
    assert (bundle / "skills/powercontext-project-context/SKILL.md").is_file()
    mcp = bundle / "mcp_config.json"
    assert json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]["memory"]["url"] == "https://memory.example/mcp"
    assert json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]["memory"]["headers"] == {
        "Authorization": "Bearer fixture-token"
    }
    assert "fixture-token" not in result.output
    if os.name != "nt":
        assert mcp.stat().st_mode & 0o077 == 0
    hooks = (bundle / "hooks.json").read_bytes()

    monkeypatch.delenv("POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION")
    result = runner.invoke(cli, ["config", "agent", "antigravity", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]["memory"]["headers"] == {
        "Authorization": "Bearer fixture-token"
    }

    result = runner.invoke(cli, ["config", "agent", "antigravity", "--server-url", "https://other.example", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]["memory"]["url"] == "https://other.example/mcp"
    assert "headers" not in json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]["memory"]
    assert (bundle / "hooks.json").read_bytes() == hooks
    result = runner.invoke(cli, ["doctor", "antigravity", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["hosts"]["antigravity"]["checks"]["hooks"]["status"] == "ok"

    (bundle / "hooks.json").write_text("{}", encoding="utf-8")
    result = runner.invoke(cli, ["doctor", "antigravity", "--json"])
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["hosts"]["antigravity"]["checks"]["hooks"]["status"] == "failed"


def test_antigravity_reinstall_preserves_user_skill_content(tmp_path, server_checks):
    runner, cli = CliRunner(), create_cli()
    args = ["setup", "antigravity", "--source", str(ROOT), "--server-url", "https://memory.example", "--json"]
    result = runner.invoke(cli, args)
    assert result.exit_code == 0, result.output
    skill = tmp_path / ".gemini/config/plugins/powercontext/skills/powercontext-project-context"
    entry = skill / "SKILL.md"
    packaged = entry.read_text(encoding="utf-8")
    personal = "\n## Personal workflow\n\nKeep my local build notes.\n"
    entry.write_text(packaged + personal, encoding="utf-8")
    resource = skill / "references/local-workflow.md"
    resource.write_text("# Local reference\n", encoding="utf-8")

    result = runner.invoke(cli, args)
    assert result.exit_code == 0, result.output
    assert entry.read_text(encoding="utf-8") == packaged + personal
    assert resource.read_text(encoding="utf-8") == "# Local reference\n"


@pytest.fixture
def lifecycle_server():
    bootstrap_content = "Bootstrap context"
    recall_content = "Recalled context"
    requests = []
    fail_scope = []
    replies = {
        "/v1/scope-bindings/resolve": {"scope_id": "scope:test"},
        "/v1/scope-bindings": {"scope_id": "scope:test"},
        "/v1/context/bootstrap": {
            "schema": "powercontext.bootstrap-context.v1",
            "status": "ready",
            "reason": None,
            "profile": "powercontext.scope-bootstrap.v1",
            "content": bootstrap_content,
            "content_bytes": len(bootstrap_content),
            "package_digest": "sha256:" + sha256(bootstrap_content.encode()).hexdigest(),
            "items": [
                {
                    "kind": "atomic-memory",
                    "scope_id": "scope:test",
                    "artifact": {"family": "atomic-memory", "artifact_id": "memory", "revision": 3},
                    "content_digest": "sha256:" + "a" * 64,
                    "truncated": False,
                }
            ],
            "truncated": False,
            "receipt": {"receipt_id": "bcr_test", "state": "pending"},
        },
        "/v1/context/bootstrap/receipts": {"receipt_id": "bcr_test", "state": "injected"},
        "/v1/context/prepare": {
            "schema": "powercontext.prepared-context.v1",
            "status": "ready",
            "content": recall_content,
            "content_bytes": len(recall_content),
        },
        "/v1/sources/content": {},
    }

    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.command, self.path, payload, self.headers.get("Authorization")))
            if self.path == "/v1/scope-bindings/resolve" and fail_scope:
                fail_scope.pop()
                self.send_error(503)
                return
            body = json.dumps(replies[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_PUT = respond

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests, fail_scope
        finally:
            server.shutdown()
            thread.join()


def test_installed_antigravity_hooks_inject_and_capture_once_per_prompt(
    tmp_path, monkeypatch, server_checks, lifecycle_server
):
    endpoint, requests, fail_scope = lifecycle_server
    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION", "fixture-token")
    runner, cli = CliRunner(), create_cli()
    result = runner.invoke(cli, ["setup", "antigravity", "--source", str(ROOT), "--server-url", endpoint, "--json"])
    assert result.exit_code == 0, result.output
    bundle = tmp_path / ".gemini/config/plugins/powercontext"
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    session = {"conversationId": "first", "workspacePaths": [str(workspace)]}

    def invoke(event, payload):
        return _installed_hook(bundle, event)(payload)

    def inject(content):
        return {"injectSteps": [{"systemMessage": {"systemMessage": content}}]}

    assert invoke("SessionStart", session) == inject("Bootstrap context")
    first_key = {"integration": "antigravity", "kind": "session", "external_id": "first"}
    assert requests[1] == (
        "PUT",
        "/v1/scope-bindings",
        {"key": first_key, "scope_id": "scope:test"},
        "Bearer fixture-token",
    )
    assert invoke("PreInvocation", {**session, "lastUserInput": "Recall this", "invocationNum": 0}) == inject(
        "Recalled context"
    )
    assert requests[-1][2]["bootstrap_receipt_id"] == "bcr_test"
    assert all(path != "/v1/sources/content" for _, path, _, _ in requests)

    result = runner.invoke(cli, ["config", "agent", "antigravity", "--capture-prompts", "--json"])
    assert result.exit_code == 0, result.output
    prompt = {**session, "lastUserInput": "Implement the change", "invocationNum": 1}
    assert invoke("PreInvocation", prompt) == inject("Recalled context")
    assert requests[-1][1] == "/v1/sources/content"
    assert requests[-1][2]["content"] == prompt["lastUserInput"]
    assert requests[-1][2]["metadata"]["cwd"] == str(workspace)
    before = len(requests)
    assert invoke("PreInvocation", {**prompt, "invocationNum": 2}) == {}
    assert invoke("PreInvocation", {**session, "invocationNum": 3}) == {}
    assert invoke("SessionStart", {"conversationId": "no-workspace"}) == {}
    assert len(requests) == before

    assert invoke("PreInvocation", {**prompt, "conversationId": "another"}) == inject("Recalled context")
    before = len(requests)
    sensitive = {**session, "lastUserInput": "Diagnose token fixture-token", "invocationNum": 4}
    assert invoke("PreInvocation", sensitive) == inject("Recalled context")
    recent = requests[before:]
    assert [path for _, path, _, _ in recent] == ["/v1/scope-bindings/resolve", "/v1/context/prepare"]
    assert "fixture-token" not in recent[-1][2]["query"]
    assert "Diagnose token" in recent[-1][2]["query"]
    assert invoke("PreInvocation", {**prompt, "invocationNum": 5}) == inject("Recalled context")
    assert requests[-1][2]["metadata"]["prompt_id"] == "5"

    # A failure before recall/capture must be retryable, but concurrent retries
    # of the same prompt must still result in one recall and one capture.
    retry_prompt = {**session, "lastUserInput": "Retry after Scope failure"}
    fail_scope.append(True)
    before = len(requests)
    assert invoke("PreInvocation", {**retry_prompt, "invocationNum": 6}) == {}
    assert [path for _, path, _, _ in requests[before:]] == ["/v1/scope-bindings/resolve"]
    before = len(requests)
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(invoke, "PreInvocation", {**retry_prompt, "invocationNum": n}) for n in (7, 8)]
        outputs = [attempt.result() for attempt in attempts]
    assert outputs.count(inject("Recalled context")) == outputs.count({}) == 1
    assert [path for _, path, _, _ in requests[before:]] == [
        "/v1/scope-bindings/resolve",
        "/v1/context/prepare",
        "/v1/sources/content",
    ]

    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_PROMPT_RECALL", "false")
    result = runner.invoke(cli, ["config", "agent", "antigravity", "--no-capture-prompts", "--json"])
    assert result.exit_code == 0, result.output
    before = len(requests)
    assert invoke("PreInvocation", {**session, "lastUserInput": "Gateway turn", "invocationNum": 9}) == {}
    assert len(requests) == before


def test_installed_antigravity_skill_resolves_an_empty_conversation_scope(tmp_path, monkeypatch, server_checks):
    token = "fixture-token"  # noqa: S105 - isolated test credential.
    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION", token)
    app = create_server_app(
        settings=ServerSettings(
            auth=BearerAuthConfig(token=SecretStr(token)),
            access=AccessControlConfig(mode="enforced"),
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'antigravity.db'}"),
            mcp=McpConfig(enabled=True),
        )
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        endpoint = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", lifespan="on"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            wait_for_server_startup(server, thread)
            runner, cli = CliRunner(), create_cli()
            result = runner.invoke(
                cli, ["setup", "antigravity", "--source", str(ROOT), "--server-url", endpoint, "--json"]
            )
            assert result.exit_code == 0, result.output
            bundle = tmp_path / ".gemini/config/plugins/powercontext"
            _check_skill_scope(bundle, endpoint, tmp_path)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def _check_skill_scope(bundle, endpoint, tmp_path):
    config = json.loads((bundle / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["memory"]
    start, prompt, pre_tool = (
        _installed_hook(bundle, event) for event in ("SessionStart", "PreInvocation", "PreToolUse")
    )
    workspace = tmp_path / "work tree"
    workspace.mkdir()
    session = {"conversationId": "fixture-conversation", "workspacePaths": [str(workspace)]}
    session_key = {"integration": "antigravity", "kind": "session", "external_id": session["conversationId"]}
    workspace_key = {
        "integration": "antigravity",
        "kind": "workspace",
        "external_id": sha256(os.fsencode(workspace.resolve())).hexdigest(),
    }
    with httpx.Client(base_url=endpoint, headers=config["headers"]) as http:
        default = http.get("/v1/scopes/default")
        assert default.status_code == 200, default.text
        default_scope = default.json()["scope_id"]
        created = http.post(
            "/v1/scopes",
            json={"title": "Fixture project", "summary": "An empty bound project", "idempotency_key": "fixture"},
        )
        assert created.status_code == 201, created.text
        bound_scope = created.json()["scope_id"]
        assert bound_scope != default_scope
        created = http.post(
            "/v1/scopes",
            json={"title": "Fixture workspace", "summary": "A different bound scope", "idempotency_key": "workspace"},
        )
        assert created.status_code == 201, created.text
        workspace_scope = created.json()["scope_id"]
        assert workspace_scope not in {bound_scope, default_scope}
        assert http.put("/v1/scope-bindings", json={"key": session_key, "scope_id": bound_scope}).status_code == 200
        assert (
            http.put("/v1/scope-bindings", json={"key": workspace_key, "scope_id": workspace_scope}).status_code == 200
        )

    assert start(session) == {}
    assert prompt({**session, "lastUserInput": "Find the project notes", "invocationNum": 0}) == {}
    reference = bundle / "skills/powercontext-project-context/references/examples.json"
    example = json.loads(reference.read_text(encoding="utf-8"))["resolve_scope_binding"]
    assert example == {"allow_default": False}
    wrapper = {"ServerName": MCP_SERVER, "ToolName": "resolve_scope_binding", "Arguments": example}
    call = {"name": "call_mcp_tool", "args": wrapper}
    scoped = pre_tool({**session, "toolCall": call})
    assert scoped["decision"] == "allow"
    resolve = {**wrapper, **scoped["overwrite"]}["Arguments"]
    expected_resolve = {"allow_default": False, "binding_keys": [session_key, workspace_key]}
    assert resolve == expected_resolve

    # The same resolver works without SessionStart when the current workspace is bound.
    other = pre_tool({**session, "conversationId": "workspace-only", "toolCall": call})
    workspace_only = other["overwrite"]["Arguments"]
    absent_workspace = tmp_path / "unbound"
    absent_workspace.mkdir()
    absent = pre_tool({"conversationId": "unbound", "cwd": str(absent_workspace), "toolCall": call})
    assert absent["decision"] == "allow"
    assert pre_tool({"toolCall": call})["decision"] == "deny"
    assert pre_tool({"toolCall": {"name": "call_mcp_tool", "args": {**wrapper, "ServerName": "another"}}}) == {
        "decision": "allow"
    }

    eager = {"name": "mcp_powercontext_memory_resolve_scope_binding", "args": example}
    eager_result = pre_tool({**session, "toolCall": eager})
    assert eager_result["decision"] == "allow"
    eager_resolve = {**example, **eager_result["overwrite"]}
    assert eager_resolve == {**expected_resolve, "explicit_scope_id": None}

    async def resolve_over_mcp():
        async with Client(StreamableHttpTransport(config["url"], headers=config["headers"])) as mcp:
            for arguments in (resolve, eager_resolve):
                result = await mcp.call_tool("resolve_scope_binding", arguments)
                assert (result.structured_content or {})["scope_id"] == bound_scope
            result = await mcp.call_tool("resolve_scope_binding", workspace_only)
            assert (result.structured_content or {})["scope_id"] == workspace_scope
            for denied in (example, absent["overwrite"]["Arguments"]):
                assert (await mcp.call_tool("resolve_scope_binding", denied, raise_on_error=False)).is_error

    asyncio.run(resolve_over_mcp())
