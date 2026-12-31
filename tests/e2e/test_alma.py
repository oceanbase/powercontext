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

"""Exercise the packaged hooks over HTTP, optionally in a real Alma Node server."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, ServerSettings
from tests.e2e.zcode_acceptance.protocol import HostModelFixture
from tests.e2e.zcode_acceptance.runner import serve

INTEGRATIONS = Path(__file__).resolve().parents[2] / "integrations"
ALMA = INTEGRATIONS / "alma"
PLUGIN = ALMA / "dist/powercontext"
FACT = "Almaprobe uses cyan."
THREAD_KEY = {"integration": "alma", "kind": "thread"}


@contextmanager
def _server(tmp_path: Path, token: str | None = None) -> Iterator[httpx.Client]:
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'server.db'}"),
        auth=BearerAuthConfig(enabled=True, token=SecretStr(token)) if token else BearerAuthConfig(enabled=False),
        access=AccessControlConfig(mode="enforced" if token else "disabled"),
    )
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with serve(create_server_app(settings=settings)) as url, httpx.Client(base_url=url, headers=headers) as client:
        yield client


def _project(client: httpx.Client, thread: str) -> str:
    project = client.post("/v1/scopes", json={"title": "Alma", "summary": "Test project", "idempotency_key": thread})
    scope = project.raise_for_status().json()["scope_id"]
    client.put(
        "/v1/scope-bindings", json={"key": {**THREAD_KEY, "external_id": thread}, "scope_id": scope}
    ).raise_for_status()
    client.post("/v1/memory/remember", json={"scope_id": scope, "kind": "decision", "text": FACT}).raise_for_status()
    return scope


def _contents(client: httpx.Client, scope: str) -> list[str]:
    items = client.get(f"/v1/scopes/{scope}/sources").raise_for_status().json()["items"]
    return [row["content"] for row in items if row["source_id"].startswith(("alma:", "alma-user-prompt:"))]


def _wait_for_sources(client: httpx.Client, scope: str, expected: list[str]) -> None:
    # Alma dispatches its completion hook asynchronously after the turn finishes.
    deadline = time.monotonic() + 30
    contents = _contents(client, scope)
    while len(contents) < len(expected) and time.monotonic() < deadline:
        time.sleep(0.2)
        contents = _contents(client, scope)
    assert contents == expected


def test_alma_scoped_recall_and_idempotent_capture(tmp_path: Path) -> None:
    """Simulate Alma callbacks and the thread view only. Exercise a real authenticated Server."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Alma requires Node")
    if (
        not PLUGIN.is_dir()
        and subprocess.run([node, "-e", "process.exit(process.features.typescript ? 0 : 1)"], check=False).returncode
    ):
        pytest.skip("Run make alma-test or use Node 22.18+ with TypeScript support")
    token = "synthetic-alma-credential"  # noqa: S105 - local fixture.
    with _server(tmp_path, token) as pc:
        assert httpx.get(f"{pc.base_url}/v1/scopes").status_code == 401
        scope = _project(pc, "thread-1")
        other = _project(pc, "other")
        subprocess.run(
            [node, "tests/server.mjs", "bundle" if PLUGIN.is_dir() else "source"],
            cwd=ALMA,
            input=json.dumps({"url": str(pc.base_url), "token": token, "scope": scope}),
            text=True,
            check=True,
            timeout=30,
        )
        assert _contents(pc, scope) == ["Almaprobe", "Assistant text"]
        assert _contents(pc, other) == []


@contextmanager
def _alma(root: Path, home: Path, server_url: str) -> Iterator[httpx.Client]:
    node = shutil.which(os.environ.get("ALMA_NODE", "node"))
    assert node and (root / "bin/server.mjs").is_file(), "Build Alma with pnpm build:server and select its Node runtime"
    assert (PLUGIN / "main.mjs").is_file(), "Run make alma-build before native acceptance"
    portable = home / ".agents/plugins/powercontext"
    shutil.copytree(INTEGRATIONS / "agent-plugin/powercontext", portable)
    config = json.loads((portable / "mcp.json").read_text())
    config["mcpServers"]["powercontext"]["url"] = server_url + "/mcp"
    (portable / "mcp.json").write_text(json.dumps(config))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = {
        "HOME": str(home),
        "PATH": os.pathsep.join([str(Path(node).parent), os.defpath]),
        "ALMA_PORT": str(port),
        "ALMA_DATA_DIR": str(home / "data"),
        "ALMA_PLUGINS_DIR": str(home / "plugins"),
    }
    with (
        (home / "alma.log").open("w") as log,
        httpx.Client(base_url=f"http://127.0.0.1:{port}/api/", timeout=15) as client,
    ):
        process = subprocess.Popen([node, str(root / "bin/server.mjs")], cwd=home, env=env, stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                assert process.poll() is None, "Alma exited during startup"
                try:
                    if client.get("plugins").is_success:
                        break
                except httpx.ConnectError:
                    pass
                time.sleep(0.1)
            else:
                pytest.fail("Alma plugin API did not start")
            installed = client.post("plugins", json={"sourcePath": str(PLUGIN)}).raise_for_status().json()
            assert installed["id"] == "powercontext"
            client.post("plugins/powercontext/enable", json={}).raise_for_status()
            client.put(
                "plugins/powercontext/settings",
                json={
                    "serverUrl": server_url,
                    "recall": True,
                    "capturePrompts": True,
                    "captureReplies": True,
                },
            ).raise_for_status()
            yield client
        finally:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _send(alma: httpx.Client, thread: str, model: str, text: str, *, retry: str | None = None) -> None:
    from websockets.sync.client import connect

    # The REST /send endpoint marks its submissions as automated. Use the composer's protocol.
    message = {"role": "user", "parts": [{"type": "text", "text": text}]}
    submission = (
        {"retryOfMessageId": retry} if retry else {"userMessage": message, "ephemeralContext": "Host-only note"}
    )
    data = {"threadId": thread, "model": model, "tools": [], **submission}
    with connect(f"ws://127.0.0.1:{alma.base_url.port}/ws/threads", proxy=None) as ws:
        ws.send(json.dumps({"type": "generate_response", "data": data}))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            view = alma.get(f"threads/{thread}?tail=2").raise_for_status().json()
            if len(view["messages"]) == 2 and view["messages"][-1]["id"] != retry and not view["isGenerating"]:
                return
            time.sleep(0.2)
        pytest.fail("Alma did not finish the turn")


def _check_project_binding(
    alma: httpx.Client, pc: httpx.Client, folder: Path, model: HostModelFixture, model_id: str, scope: str
) -> None:
    folder.mkdir()
    workspace = alma.post("workspaces", json={"name": "Test", "path": str(folder)}).raise_for_status().json()["id"]
    options = {"title": "Project", "model": model_id, "workspaceId": workspace}
    thread = alma.post("threads", json=options).raise_for_status().json()["id"]
    alma.post(f"threads/{thread}/activate", json={}).raise_for_status()
    alma.put("plugins/powercontext/settings", json={"bindingMode": "project", "scopeId": ""}).raise_for_status()
    command = {"commandId": "powercontext.status", "args": []}
    unbound = alma.post("plugins/execute-command", json=command).json()["result"]
    assert unbound["projectId"] == workspace and unbound["scope"] == "scope_not_found"
    binding = {"integration": "alma", "kind": "project", "external_id": workspace}
    pc.put("/v1/scope-bindings", json={"key": binding, "scope_id": scope}).raise_for_status()
    assert alma.post("plugins/execute-command", json=command).json()["result"]["scope"] == scope

    expected = [*_contents(pc, scope), "Project Almaprobe", "Synthetic operation complete."]
    _send(alma, thread, model_id, "Project Almaprobe")
    _wait_for_sources(pc, scope, expected)
    previous = alma.get(f"threads/{thread}?tail=1").json()["messages"][0]["id"]
    start = len(model.requests)
    _send(alma, thread, model_id, "Project Almaprobe", retry=previous)
    assert any(FACT in json.dumps(body["messages"]) for body in model.requests[start:] if body.get("stream"))
    _wait_for_sources(pc, scope, [*expected, "Synthetic operation complete."])

    # Hosts with their own PowerContext backend take over the same project. Keep the plugin enabled.
    picker = alma.post("memories/powercontext/scopes", json={"serverUrl": str(pc.base_url)})
    if picker.status_code == 404:
        return
    assert scope in {entry["id"] for entry in picker.raise_for_status().json()}
    native = {"serverUrl": str(pc.base_url), "autoCapture": True, "scopes": {workspace: scope}}
    memory = {"source": "powercontext", "enabled": True, "autoRetrieve": True, "powerContext": native}
    alma.put("settings", json={"memory": memory}).raise_for_status()
    assert alma.post("plugins/execute-command", json=command).json()["result"]["backend"] == "native"
    thread = alma.post("threads", json=options).raise_for_status().json()["id"]
    _send(alma, thread, model_id, "Native Almaprobe")
    requests = [json.dumps(body["messages"]) for body in model.requests if body.get("stream")]
    assert any("Native Almaprobe" in request and request.count(FACT) == 1 for request in requests)
    assert _contents(pc, scope) == [*expected, "Synthetic operation complete.", "Native Almaprobe"]


def test_alma_native_turn(tmp_path: Path) -> None:
    """Run the actual Alma plugin loader, MCP manager, turn hooks and model request with controlled inference."""
    checkout = os.environ.get("POWERCONTEXT_ALMA_SOURCE")
    if not checkout:
        pytest.skip("Set POWERCONTEXT_ALMA_SOURCE to a built Alma checkout")
    root = Path(checkout).resolve()
    model = HostModelFixture()
    model.streamed_prompt_tokens = 100
    with (
        _server(tmp_path) as pc,
        serve(model.app) as model_url,
        _alma(root, tmp_path / "host", str(pc.base_url)) as alma,
    ):
        assert any(s["name"] == "powercontext-project-context" for s in alma.get("skills").json()["skills"])
        provider = (
            alma
            .post(
                "providers",
                json={
                    "name": "Fixture",
                    "type": "custom",
                    "enabled": True,
                    "apiKey": "fixture",
                    "baseURL": model_url + "/v1",
                    "models": ["fixture"],
                    "apiFormat": "openai",
                },
            )
            .raise_for_status()
            .json()
        )
        model_id = provider["id"] + ":fixture"
        thread = alma.post("threads", json={"title": "Alma", "model": model_id}).raise_for_status().json()["id"]
        scope = _project(pc, thread)
        alma.post(f"threads/{thread}/activate", json={}).raise_for_status()
        command = {"commandId": "powercontext.status", "args": []}
        assert alma.post("plugins/execute-command", json=command).json()["result"]["scope"] == scope
        _send(alma, thread, model_id, "Almaprobe")
        _wait_for_sources(pc, scope, ["Almaprobe", "Synthetic operation complete."])
        assert any(
            FACT in json.dumps(body["messages"]) and "Host-only note" in json.dumps(body["messages"])
            for body in model.requests
            if body.get("stream")
        )
        # Replay the native payload. PowerContext rejects a reused ID with different content or metadata.
        row = alma.get(f"threads/{thread}?tail=2").json()["messages"][0]
        prompt = row["message"]["id"]
        identity = "\0".join([scope, thread, prompt, "Almaprobe"]).encode()
        native_payload = {
            "scope_id": scope,
            "source_id": "alma-user-prompt:" + hashlib.sha256(identity).hexdigest(),
            "content": "Almaprobe",
            "metadata": {"origin": "alma", "event": "user_prompt_submit", "session_id": thread, "prompt_id": prompt},
        }
        pc.post("/v1/sources/content", json=native_payload).raise_for_status()
        tools = alma.get("mcp-client/tools").raise_for_status().json()["tools"]
        assert {"search_memory", "remember_memory"} <= {t["name"] for t in tools if t["serverName"] == "powercontext"}

        # A fixed binding must still respect an incognito conversation.
        alma.put("plugins/powercontext/settings", json={"scopeId": scope}).raise_for_status()
        private = alma.post("threads", json={"title": "Private", "model": model_id}).raise_for_status().json()["id"]
        alma.put(f"threads/{private}", json={"isIncognito": True}).raise_for_status()
        _send(alma, private, model_id, "Private Almaprobe")
        streamed_messages = (json.dumps(body["messages"]) for body in model.requests if body.get("stream"))
        private_requests = [messages for messages in streamed_messages if "Private Almaprobe" in messages]
        assert private_requests and all(FACT not in messages for messages in private_requests)
        assert _contents(pc, scope) == ["Almaprobe", "Synthetic operation complete."]
        _check_project_binding(alma, pc, tmp_path / "project", model, model_id, scope)
