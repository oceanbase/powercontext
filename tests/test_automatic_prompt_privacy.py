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

"""Automatic hooks and in-process adapters must not capture recognized credentials or forward them as queries."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from powercontext_integration_lifecycle.prompt_privacy import scrub_secrets
from tests.inprocess_adapter_turns import ADAPTERS, run_turn

ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads((ROOT / "tests/fixtures/automatic_prompt_privacy.json").read_text(encoding="utf-8"))["cases"]
CASES_BY_ID = {str(case["id"]): case for case in CASES}
# Every synthetic credential value in the fixture contains one of these markers.
VALUE_MARKERS = ("synthetic-value-2084", "synthetic_value_2084", "SyntheticValue2084")
HOOKS = {
    "antigravity": "antigravity/plugins/powercontext/hooks/hook.py",
    "claude": "claude-code/plugins/powercontext/hooks/user_prompt_submit.py",
    "codex": "codex/plugins/powercontext/hooks/recall.py",
    "workbuddy": "workbuddy/plugins/powercontext/hooks/workbuddy_powercontext_hook.py",
}
# All Python hooks and in-process adapters ship generated copies of the shared scrubber
# (verified by `make integration-lifecycle-check`). Exercise the full fixture matrix
# directly in-process and run representative end-to-end cases per host/adapter.
REPRESENTATIVE_CASE_IDS = (
    "ordinary",
    "assignment",
    "authorization-header",
    "private-key",
    "known-server-token",
)
HOOK_CASES = [
    *((CASES_BY_ID[case_id], True) for case_id in REPRESENTATIVE_CASE_IDS),
    (CASES_BY_ID["authorization-header"], False),
    (CASES_BY_ID["private-key"], False),
]
HOOK_CASE_IDS = [
    *REPRESENTATIVE_CASE_IDS,
    "authorization-header-capture-disabled",
    "private-key-capture-disabled",
]
ADAPTER_CASES = [CASES_BY_ID[case_id] for case_id in REPRESENTATIVE_CASE_IDS]
REPLY_CASES = [case for case in ADAPTER_CASES if case["sensitive"]]


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_shared_prompt_privacy_scrubber_matches_all_fixture_cases(case: dict[str, object]) -> None:
    prompt = str(case["prompt"])
    authorization = str(case["authorization"]) if "authorization" in case else None
    scrubbed = scrub_secrets(prompt, authorization)
    if case["sensitive"]:
        assert scrubbed != prompt
        assert "[REDACTED]" in scrubbed
        for marker in VALUE_MARKERS:
            assert marker not in scrubbed
    else:
        assert scrubbed == prompt


def _prepare_privacy_hook_invocation(host: str, hook: Path, tmp_path: Path, prompt: object) -> tuple[list[str], str]:
    if host == "antigravity":
        return (
            [sys.executable, str(hook), "pre-invocation"],
            json.dumps({
                "conversationId": "conv-privacy",
                "invocationNum": 0,
                "workspacePaths": [str(tmp_path)],
                "lastUserInput": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nmeta\n</ADDITIONAL_METADATA>",
            }),
        )
    return (
        [sys.executable, str(hook)],
        json.dumps({
            "hook_event_name": "UserPromptSubmit",
            "prompt": prompt,
            "cwd": str(tmp_path),
        }),
    )


def _assert_privacy_outcome(
    host: str,
    case: dict[str, object],
    requests: list[tuple[str, dict[str, object]]],
    completed: subprocess.CompletedProcess[str],
) -> None:
    prepares = [value for path, value in requests if path == "/v1/context/prepare"]
    captures = [value for path, value in requests if path == "/v1/sources/content"]
    assert prepares, completed.stderr
    output = json.loads(completed.stdout)
    context_blob = (
        json.dumps(output["injectSteps"])
        if host == "antigravity"
        else output["hookSpecificOutput"]["additionalContext"]
    )
    assert "safe historical context" in context_blob
    if case["sensitive"]:
        assert captures == []
        for marker in VALUE_MARKERS:
            assert marker not in json.dumps(requests)
            assert marker not in completed.stdout + completed.stderr
        assert "sensitive_content" in completed.stdout + completed.stderr
    else:
        assert len(captures) == 1
        assert captures[0]["content"] == case["prompt"]
        assert prepares[0]["query"] == case["prompt"]


@pytest.fixture(scope="module")
def _privacy_backend(tmp_path_factory: pytest.TempPathFactory):
    requests: list[tuple[str, dict[str, object]]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, value))
            status = 200
            if self.path == "/v1/scope-bindings/resolve":
                result = {"scope_id": "scope-privacy"}
            elif self.path == "/v1/context/prepare":
                result = {
                    "schema": "powercontext.prepared-context.v1",
                    "status": "ready",
                    "content": "safe historical context",
                    "content_bytes": len("safe historical context"),
                }
            elif self.path == "/v1/sources/content":
                status = 202
                result = {
                    "status": "accepted",
                    "source": {"name": "content", "source_id": value["source_id"]},
                    "position": 1,
                }
            else:
                self.send_error(404)
                return
            body = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self):
            value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, value))
            if self.path != "/v1/scope-bindings":
                self.send_error(404)
                return
            body = json.dumps({"key": value.get("key"), "scope_id": "scope-privacy"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *_args):  # noqa: A002 - BaseHTTPRequestHandler override.
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # Codex's installed MCP configuration intentionally outranks environment URLs.
    codex_source = ROOT / "integrations" / HOOKS["codex"]
    codex_plugin = tmp_path_factory.mktemp("codex-privacy-plugin") / "plugin"
    shutil.copytree(codex_source.parents[1], codex_plugin, ignore=shutil.ignore_patterns("__pycache__", ".venv"))
    configuration = codex_plugin / ".mcp.json"
    value = json.loads(configuration.read_text(encoding="utf-8"))
    value["mcpServers"]["powercontext"]["url"] = f"http://127.0.0.1:{server.server_port}/mcp/"
    configuration.write_text(json.dumps(value), encoding="utf-8")
    try:
        yield server.server_port, requests, codex_plugin / "hooks/recall.py"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize("host", HOOKS)
@pytest.mark.parametrize(("case", "capture_enabled"), HOOK_CASES, ids=HOOK_CASE_IDS)
def test_automatic_hook_skips_credentials_without_disabling_preparation(
    tmp_path, _privacy_backend, host, case, capture_enabled
):
    server_port, requests, codex_hook = _privacy_backend
    requests.clear()
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("POWERCONTEXT_", "CLAUDE_PLUGIN_OPTION_"))
    }
    prefix = f"POWERCONTEXT_{host.upper()}_"
    environment.update({
        f"{prefix}SERVER_URL": f"http://127.0.0.1:{server_port}",
        f"{prefix}CAPTURE_PROMPTS": str(capture_enabled).lower(),
        f"{prefix}FLUSH_ON_CAPTURE": "false",
        "PLUGIN_DATA": str(tmp_path / "plugin-data"),
        "POWERCONTEXT_DIAGNOSTIC_STATE_FILE": str(tmp_path / "diagnostics.json"),
        "POWERCONTEXT_BOOTSTRAP_STATE_DIR": str(tmp_path / "bootstrap"),
        "POWERCONTEXT_CLAUDE_BOOTSTRAP_STATE_DIR": str(tmp_path / "bootstrap"),
        "CODEX_HOME": str(tmp_path / "codex"),
    })
    if "authorization" in case:
        environment[f"{prefix}AUTHORIZATION"] = case["authorization"]
    hook = codex_hook if host == "codex" else ROOT / "integrations" / HOOKS[host]
    command, stdin_payload = _prepare_privacy_hook_invocation(host, hook, tmp_path, case["prompt"])
    completed = subprocess.run(
        command,
        input=stdin_payload,
        capture_output=True,
        text=True,
        env=environment,
        timeout=15,
        check=True,
    )

    _assert_privacy_outcome(host, case, requests, completed)


@pytest.mark.parametrize("case", ADAPTER_CASES, ids=[case["id"] for case in ADAPTER_CASES])
@pytest.mark.parametrize("adapter", ADAPTERS)
def test_inprocess_adapter_skips_credentials_without_disabling_recall(
    adapter: str,
    case: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    prompt = str(case["prompt"])
    token = str(case["authorization"]).removeprefix("Bearer ") if "authorization" in case else None
    with caplog.at_level(logging.DEBUG):
        turn = run_turn(adapter, prompt, monkeypatch=monkeypatch, home=tmp_path, token=token, capture=True)

    # Recall runs either way; the adapter reports the recalled context to its model (checked by run_turn).
    assert len(turn.queries) == 1
    sent = json.dumps(turn.requests)
    if case["sensitive"]:
        for marker in VALUE_MARKERS:
            assert marker not in sent
            assert marker not in caplog.text
        if adapter in {"hermes", "langchain"}:  # The completed turn is skipped as a whole.
            assert turn.captures == []
        if adapter == "pydantic-ai":  # Only the user_prompt event is skipped.
            assert not any('"event": "user_prompt"' in content for content in turn.captures)
        if adapter != "langgraph":  # LangGraph has no automatic capture to skip.
            assert "sensitive_content" in caplog.text
    else:
        assert turn.queries == [prompt]
        if adapter != "langgraph":
            assert any(prompt in content or json.dumps(prompt)[1:-1] in content for content in turn.captures)


@pytest.mark.parametrize("case", REPLY_CASES, ids=lambda case: case["id"])
@pytest.mark.parametrize("adapter", ["hermes", "langchain"])
def test_inprocess_turn_capture_skips_a_credential_only_in_the_assistant_reply(
    adapter: str,
    case: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The completed-turn Source stores the reply too, for example a reply that echoes a configuration file.
    token = str(case["authorization"]).removeprefix("Bearer ") if "authorization" in case else None
    with caplog.at_level(logging.DEBUG):
        turn = run_turn(
            adapter,
            "Show me the deployment settings.",
            monkeypatch=monkeypatch,
            home=tmp_path,
            token=token,
            capture=True,
            answer=str(case["prompt"]),
        )

    assert turn.queries == ["Show me the deployment settings."]
    assert turn.captures == []
    sent = json.dumps(turn.requests)
    for marker in VALUE_MARKERS:
        assert marker not in sent
    assert "sensitive_content in the assistant text" in caplog.text
