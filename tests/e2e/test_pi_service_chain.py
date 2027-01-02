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

"""Actual Pi RPC with the Pi package's PowerContext extension against a real PowerContext Server.

Pi loads the extension directly, so package installation and bundled skills are outside these cases. Every case but the
linked-worktree one pins a Scope; that one resolves workspace bindings. The host model and the Server's generation
model are deterministic local fixtures. These cases establish the local Pi, extension, and Server chain and the
package's documented lifecycle; they do not qualify live-model behavior.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from pydantic import AnyHttpUrl, SecretStr
from starlette.types import ASGIApp, Receive, Scope, Send

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import InferenceConfig, RuntimeConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import BearerAuthConfig, ServerSettings
from tests.e2e.cross_host_work_continuity.pi import PiHost
from tests.e2e.zcode_acceptance.protocol import HostModelFixture, ObserveServer, WireEvidence, strings
from tests.e2e.zcode_acceptance.runner import serve
from tests.git_worktree_support import make_git_layout

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PI_PLUGIN = PROJECT_ROOT / "integrations" / "pi" / "plugins" / "powercontext"
PI_CLI = PI_PLUGIN / "node_modules" / "@earendil-works" / "pi-coding-agent" / "dist" / "cli.js"
# PiHost always selects this provider and its "fixture" model.
PI_PROVIDER = "continuity"
TOKEN = "pi-service-chain-token"  # noqa: S105 - non-secret test credential.
PENDING_FACT_MARKER = "amber-314"
PENDING_FACT = f"In the synthetic heron project, the verification color is {PENDING_FACT_MARKER}."


class FlushOutage:
    """Fault only the Server's flush route at the HTTP boundary; every other request reaches the real Server."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.mode: Literal["off", "unavailable", "stalled"] = "off"
        self.released = threading.Event()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        mode = self.mode
        if mode == "off" or scope["type"] != "http" or scope["path"] != "/v1/memory/flush":
            await self.app(scope, receive, send)
            return
        if mode == "stalled":
            # Hold the request past the host's closing budget, then answer without processing anything.
            await asyncio.to_thread(self.released.wait, 60)
        body = b'{"detail":"synthetic flush outage"}'
        await send({
            "type": "http.response.start",
            "status": 503,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})


class CompactionSummaryGate:
    """Hold Pi's compaction summary completion until the test releases it."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.armed = False
        self.reached = threading.Event()
        self.released = threading.Event()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.armed or scope["type"] != "http" or scope["path"] != "/v1/chat/completions":
            await self.app(scope, receive, send)
            return
        chunks: list[dict[str, Any]] = []
        body = bytearray()
        while True:
            message = await receive()
            chunks.append(dict(message))
            if message["type"] == "http.disconnect":
                break
            if message["type"] == "http.request":
                body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    break
        if chunks[-1]["type"] != "http.disconnect":
            payload = json.loads(body) if body else {}
            if payload.get("model") != "memory-fixture" and not payload.get("tools"):
                self.armed = False
                self.reached.set()
                await asyncio.to_thread(self.released.wait, 60)
        pending = iter(chunks)

        async def replay() -> Any:
            chunk = next(pending, None)
            if chunk is not None:
                return chunk
            return await receive()

        await self.app(scope, replay, send)


@dataclass
class PiStack:
    node: str
    workspace: Path
    environment: dict[str, str]
    model: HostModelFixture
    summary_gate: CompactionSummaryGate
    wire: WireEvidence
    outage: FlushOutage
    server: httpx.Client
    scope_id: str
    diagnostics: Path

    def open(self, *, persist_session: bool = False, **settings: str) -> PiHost:
        """Start a Pi process, which is also a new Pi session."""
        return PiHost(
            self.node,
            PI_CLI,
            PI_PLUGIN,
            self.workspace,
            {**self.environment, **settings},
            persist_session=persist_session,
        )

    def memories(self) -> dict[str, dict[str, Any]]:
        response = self.server.post("/v1/memory/entries/list", json={"scope_id": self.scope_id})
        response.raise_for_status()
        return {entry["text"]: entry for entry in response.json()["entries"]}

    def sources(self, scope_id: str | None = None) -> list[Any]:
        response = self.server.get(f"/v1/scopes/{scope_id or self.scope_id}/sources")
        response.raise_for_status()
        return [item["content"] for item in response.json()["items"]]

    def create_scope(self, title: str) -> str:
        response = self.server.post(
            "/v1/scopes", json={"title": title, "summary": "Disposable Pi host acceptance.", "idempotency_key": title}
        )
        response.raise_for_status()
        return response.json()["scope_id"]

    def bind_workspace(self, scope_id: str) -> None:
        # Node hosts key a workspace by the SHA-256 of its resolved path, without resolving symlinks.
        external_id = hashlib.sha256(os.path.abspath(self.workspace).encode()).hexdigest()
        response = self.server.put(
            "/v1/scope-bindings",
            json={"key": {"integration": "pi", "kind": "workspace", "external_id": external_id}, "scope_id": scope_id},
        )
        response.raise_for_status()

    def flush_statuses(self) -> list[int]:
        return [record["status"] for record in self.wire.records if record["path"] == "/v1/memory/flush"]

    def missed_budgets(self) -> list[str]:
        """Lifecycle boundaries whose flush budget expired, from the package's content-free diagnostics."""
        text = self.diagnostics.read_text(encoding="utf-8") if self.diagnostics.exists() else ""
        # A line Pi is still appending has no newline yet.
        events = [json.loads(line) for line in text.split("\n")[:-1] if line.strip()]
        return [event["lifecycle_event"] for event in events if event.get("outcome") == "deadline_exceeded"]


@pytest.fixture
def pi_stack(tmp_path: Path) -> Iterator[PiStack]:
    node = shutil.which("node")
    if node is None or not PI_CLI.is_file():
        reason = "Pi host acceptance needs Node and the Pi package dependencies installed by make pi-test"
        if os.environ.get("POWERCONTEXT_TEST_PI_HOST") == "1":
            pytest.fail(reason, pytrace=False)
        pytest.skip(f"{reason}; CI runs it in the pi-package job")
    workspace = tmp_path / "workspace"
    agent = tmp_path / "pi-agent"
    home = tmp_path / "home"
    for directory in (workspace, agent, home):
        directory.mkdir()
    model = HostModelFixture()
    summary_gate = CompactionSummaryGate(model.app)
    wire = WireEvidence()
    with ExitStack() as stack:
        model_url = stack.enter_context(serve(summary_gate))
        stack.callback(summary_gate.released.set)
        settings = ServerSettings(
            _env_file=None,  # ty: ignore[unknown-argument] BaseSettings runtime option.
            workspace=workspace,
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'server.db'}"),
            auth=BearerAuthConfig(enabled=True, token=SecretStr(TOKEN)),
            # No memory schedule: only the package's own flush calls turn captured prompts into Memory.
            runtime=RuntimeConfig(artifact_processing_families=("memory",)),
            inference=InferenceConfig(
                generation_model="openai-chat:memory-fixture",
                generation_base_url=AnyHttpUrl(model_url + "/v1"),
                generation_headers={"Authorization": SecretStr("Bearer synthetic-generation-only")},
            ),
        )
        outage = FlushOutage(create_server_app(settings=settings))
        base_url = stack.enter_context(serve(ObserveServer(outage, wire)))
        # Let a held flush answer before the Server stops.
        stack.callback(outage.released.set)
        server = stack.enter_context(
            httpx.Client(base_url=base_url, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=15)
        )
        response = server.post(
            "/v1/scopes",
            json={
                "title": "Pi service chain",
                "summary": "Disposable Pi host acceptance.",
                "idempotency_key": "pi-service-chain",
            },
        )
        response.raise_for_status()
        scope_id = response.json()["scope_id"]
        (agent / "models.json").write_text(
            json.dumps({
                "providers": {
                    PI_PROVIDER: {
                        "baseUrl": model_url + "/v1",
                        "api": "openai-completions",
                        "apiKey": "synthetic-only",
                        "models": [{"id": "fixture", "contextWindow": 65536, "maxTokens": 4096}],
                    }
                }
            }),
            encoding="utf-8",
        )
        # Compact only on request, and allow a short conversation to be compacted.
        (agent / "settings.json").write_text(
            json.dumps({"compaction": {"enabled": False, "keepRecentTokens": 1}}), encoding="utf-8"
        )
        diagnostics = tmp_path / "pi-diagnostics.jsonl"
        environment = {key: value for key, value in os.environ.items() if not key.startswith(("POWERCONTEXT_", "PI_"))}
        environment.update(
            HOME=str(home),
            USERPROFILE=str(home),
            PI_CODING_AGENT_DIR=str(agent),
            PI_OFFLINE="1",
            POWERCONTEXT_PI_BASE_URL=base_url,
            POWERCONTEXT_PI_AUTHORIZATION=f"Bearer {TOKEN}",
            POWERCONTEXT_PI_SCOPE_ID=scope_id,
            POWERCONTEXT_PI_DIAGNOSTICS=str(diagnostics),
        )
        yield PiStack(node, workspace, environment, model, summary_gate, wire, outage, server, scope_id, diagnostics)


def test_pi_prompt_is_recalled_in_a_later_pi_session(pi_stack: PiStack) -> None:
    fact = "In the synthetic orchid project, the verification color is teal-728."
    credential = "sk-pie2ecredential0123456789"
    first = pi_stack.open()
    try:
        first.prompt(fact)
        first.prompt(f"Before the release, rotate the deploy key api_key={credential}.")
    finally:
        first.close()
    # The Server runs no memory schedule, so only the package's lifecycle flush can extract the captured Source.
    _wait_until(lambda: fact in pi_stack.memories(), "pi_lifecycle_flush_missing")
    assert pi_stack.sources() == [fact]
    # Pi's own model receives the credential prompt; neither the Server nor its generation model may receive it.
    server_side = json.dumps([pi_stack.wire.arrivals, pi_stack.wire.records, pi_stack.model.generation_requests])
    assert credential not in server_side

    question = "What is the verification color in the synthetic orchid project?"
    start = len(pi_stack.model.requests)
    second = pi_stack.open()
    try:
        second.prompt(question)
    finally:
        second.close()
    prepares = [
        record["response"]
        for record in pi_stack.wire.records
        if record["path"] == "/v1/context/prepare" and question in record["request"].get("query", "")
    ]
    assert prepares, "pi_recall_prepare_missing"
    prepared = prepares[-1]
    assert prepared["status"] == "ready"
    assert fact in prepared["content"]
    # The new session's first model call carries the Server's prepared content unchanged, after the package's label.
    sent = "\n".join(strings(pi_stack.model.requests[start]["messages"]))
    assert prepared["content"] in sent
    assert 0 <= sent.find("PowerContext host-supplied context.") < sent.find(prepared["content"])


def test_pi_capture_pause_skips_only_paused_inputs_even_after_compaction(pi_stack: PiStack) -> None:
    wednesday = "We normally release on Wednesday"
    thursday = "What if we moved to Thursday?"
    friday = "Friday is confirmed for the release"
    host = pi_stack.open()
    try:
        host.prompt(wednesday)
        host.request("prompt", message="/pc capture pause")
        host.request("prompt", message="/pc capture status")
        host.prompt(thursday)
        host.request("prompt", message="/pc capture resume")
        host.prompt(friday)
        assert host.request("compact")["summary"]
    finally:
        host.close()

    # Check the wire as well as stored Sources: deterministic IDs could otherwise hide duplicate submissions.
    requests = pi_stack.wire.arrivals
    assert [r["request"]["query"] for r in requests if r["path"] == "/v1/context/prepare"] == [
        wednesday,
        thursday,
        friday,
    ]
    assert [r["request"]["content"] for r in requests if r["path"] == "/v1/sources/content"] == [wednesday, friday]
    assert sorted(pi_stack.sources()) == sorted([wednesday, friday])


def test_pi_capture_pause_retains_decision_when_resumed_during_pre_prompt_compaction(pi_stack: PiStack) -> None:
    prompt_a = "Alpha prompt submitted before pause"
    prompt_b = "Beta prompt submitted while paused before automatic compaction"
    prompt_c = "Gamma prompt submitted after resume"
    pi_stack.model.streamed_prompt_tokens = 60_000
    host = pi_stack.open()
    try:
        host.prompt(prompt_a)
        host.request("set_auto_compaction", enabled=True)
        host.request("prompt", message="/pc capture pause")

        # Hold the compaction summary triggered by prompt B so we can resume capture at compaction_start.
        pi_stack.summary_gate.armed = True
        before_b = len(host.events)
        prompt_b_id = "prompt-b-compaction"
        host.send({"id": prompt_b_id, "type": "prompt", "message": prompt_b})
        deadline = time.monotonic() + 90
        while not any(event.get("type") == "compaction_start" for event in host.events[before_b:]):
            host.next(deadline)
        assert pi_stack.summary_gate.reached.wait(timeout=30), "compaction_summary_gate_not_reached"

        # Resume capture while compaction is still in flight, before releasing the summary.
        host.request("prompt", message="/pc capture resume")
        pi_stack.model.streamed_prompt_tokens = None
        pi_stack.summary_gate.released.set()

        while not any(event.get("type") == "agent_end" for event in host.events[before_b:]):
            host.next(deadline)
        assert any(event.get("type") == "compaction_end" for event in host.events[before_b:])

        host.prompt(prompt_c)
    finally:
        host.close()

    requests = pi_stack.wire.arrivals
    assert [r["request"]["query"] for r in requests if r["path"] == "/v1/context/prepare"] == [
        prompt_a,
        prompt_b,
        prompt_c,
    ]
    assert [r["request"]["content"] for r in requests if r["path"] == "/v1/sources/content"] == [prompt_a, prompt_c]
    assert sorted(pi_stack.sources()) == sorted([prompt_a, prompt_c])


def test_pi_capture_pause_isolates_concurrent_prompt_during_pre_prompt_compaction(pi_stack: PiStack) -> None:
    prompt_a = "Alpha prompt submitted before pause"
    prompt_b = "Beta prompt submitted while paused before concurrent compaction"
    prompt_c = "Gamma prompt submitted after resume while beta is still compacting"
    pi_stack.model.streamed_prompt_tokens = 60_000
    host = pi_stack.open()
    try:
        host.prompt(prompt_a)
        host.request("set_auto_compaction", enabled=True)
        host.request("prompt", message="/pc capture pause")

        # Hold prompt B's compaction summary so a resumed prompt C arrives while B is still compacting.
        pi_stack.summary_gate.armed = True
        before_b = len(host.events)
        host.send({"id": "prompt-b-compaction", "type": "prompt", "message": prompt_b})
        deadline = time.monotonic() + 90
        while not any(event.get("type") == "compaction_start" for event in host.events[before_b:]):
            host.next(deadline)
        assert pi_stack.summary_gate.reached.wait(timeout=30), "compaction_summary_gate_not_reached"

        # Resume and submit C concurrently before releasing B's compaction summary.
        host.request("prompt", message="/pc capture resume")
        pi_stack.model.streamed_prompt_tokens = None
        before_c = len(host.events)
        host.send({"id": "prompt-c-concurrent", "type": "prompt", "message": prompt_c})
        while not any(event.get("type") == "agent_end" for event in host.events[before_c:]):
            host.next(deadline)

        after_c = len(host.events)
        pi_stack.summary_gate.released.set()
        while not any(event.get("type") == "agent_end" for event in host.events[after_c:]):
            host.next(deadline)
    finally:
        host.close()

    requests = pi_stack.wire.arrivals
    assert sorted(r["request"]["query"] for r in requests if r["path"] == "/v1/context/prepare") == sorted([
        prompt_a,
        prompt_b,
        prompt_c,
    ])
    assert [r["request"]["content"] for r in requests if r["path"] == "/v1/sources/content"] == [prompt_a, prompt_c]
    assert sorted(pi_stack.sources()) == sorted([prompt_a, prompt_c])


def test_pi_capture_pause_persists_across_session_switch_in_same_process(pi_stack: PiStack) -> None:
    session_a_initial = "Session A initial prompt before pause"
    session_b_prompt = "Session B prompt at configured default"
    session_a_paused = "Session A prompt after switching back while paused"
    host = pi_stack.open(persist_session=True)
    try:
        # Save session A on disk so switch_session can reopen its original session file.
        host.prompt(session_a_initial)
        state_a = host.request("get_state")
        session_a_id = state_a["sessionId"]
        session_a_file = state_a["sessionFile"]
        assert session_a_id
        assert session_a_file

        host.request("prompt", message="/pc capture pause")

        # Start a new session B in the same Pi process: B starts active at its configured default.
        assert host.request("new_session") == {"cancelled": False}
        state_b = host.request("get_state")
        assert state_b["sessionId"] != session_a_id
        before_b_status = len(host.events)
        host.request("prompt", message="/pc capture status")
        b_notices = [
            e.get("message", "")
            for e in host.events[before_b_status:]
            if e.get("type") == "extension_ui_request" and e.get("method") == "notify"
        ]
        assert any("active" in msg for msg in b_notices), f"expected active status on new session, got {b_notices}"
        host.prompt(session_b_prompt)

        # Switch back to session A's saved file in the same Pi process: A must remain paused.
        assert host.request("switch_session", sessionPath=session_a_file) == {"cancelled": False}
        state_a_returned = host.request("get_state")
        assert state_a_returned["sessionId"] == session_a_id
        before_a_status = len(host.events)
        host.request("prompt", message="/pc capture status")
        a_notices = [
            e.get("message", "")
            for e in host.events[before_a_status:]
            if e.get("type") == "extension_ui_request" and e.get("method") == "notify"
        ]
        assert any("paused" in msg for msg in a_notices), f"expected paused status after switch back, got {a_notices}"
        host.prompt(session_a_paused)
    finally:
        host.close()

    requests = pi_stack.wire.arrivals
    assert [r["request"]["content"] for r in requests if r["path"] == "/v1/sources/content"] == [
        session_a_initial,
        session_b_prompt,
    ]
    assert sorted(pi_stack.sources()) == sorted([session_a_initial, session_b_prompt])


def test_pi_compaction_checkpoints_a_pending_prompt_source(pi_stack: PiStack) -> None:
    with _pending_prompt(pi_stack) as host:
        pi_stack.outage.mode = "off"
        assert host.request("compact")["summary"]
        # The checkpoint completed before Pi finished compacting.
        assert PENDING_FACT in pi_stack.memories(), f"missed budgets: {pi_stack.missed_budgets()}"


def test_pi_stalled_compaction_checkpoint_keeps_the_source_pending(pi_stack: PiStack) -> None:
    with _pending_prompt(pi_stack) as host:
        pi_stack.outage.mode = "stalled"
        started = time.monotonic()
        assert host.request("compact")["summary"]
        # The one-second boundary budget, not the 30-second request timeout, ends the held checkpoint.
        assert time.monotonic() - started < 3
        assert PENDING_FACT not in pi_stack.memories()
        assert pi_stack.missed_budgets() == ["session_before_compact"]
        # Diagnostics are content-free and correlate the Scope only by hash.
        recorded = pi_stack.diagnostics.read_text(encoding="utf-8")
        assert PENDING_FACT_MARKER not in recorded
        assert pi_stack.scope_id not in recorded

        # The missed checkpoint keeps the position pending; the next lifecycle boundary flushes it.
        pi_stack.outage.mode = "off"
        pi_stack.outage.released.set()
        assert host.request("new_session") == {"cancelled": False}
        assert PENDING_FACT in pi_stack.memories(), f"missed budgets: {pi_stack.missed_budgets()}"


def test_pi_memory_tools_write_only_after_user_confirmation(pi_stack: PiStack) -> None:
    decision = "The synthetic kestrel project uses coral-512 as its verification color."
    remember = ("pc_remember", {"kind": "decision", "text": decision})
    request = "Save the kestrel verification color decision."
    # Without automatic prompt capture, the explicit tools are the only writers.
    host = pi_stack.open(POWERCONTEXT_PI_CAPTURE_PROMPTS="false")
    try:
        host.allowed = set()
        pi_stack.model.plan([remember])
        before = len(host.events)
        host.prompt(request, allow_tool_errors=True)
        # Pi asked the user to confirm the durable write; the declined write leaves nothing behind.
        assert any(
            event.get("type") == "extension_ui_request" and event.get("method") == "confirm"
            for event in host.events[before:]
        ), "pi_confirmation_not_requested"
        declined = _last_tool_result(pi_stack.model.requests[-1])
        assert declined["ok"] is False
        assert pi_stack.memories() == {}

        host.allowed = {"remember_memory"}
        pi_stack.model.plan([remember])
        host.prompt(request)
        assert host.confirmations == ["remember_memory"]
        entry = pi_stack.memories()[decision]
        assert entry["kind"] == "decision"

        pi_stack.model.plan([("pc_search", {"query": "kestrel verification color"})])
        host.prompt("Which verification color did we decide on for kestrel?")
        found = _last_tool_result(pi_stack.model.requests[-1])
        assert found["ok"] is True
        assert decision in json.dumps(found)
        assert entry["artifact"]["artifact_id"] in json.dumps(found)
    finally:
        host.close()


def test_pi_linked_worktree_falls_back_to_its_checkout_binding(
    pi_stack: PiStack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = make_git_layout(tmp_path / "git", monkeypatch)
    replace(pi_stack, workspace=layout.checkout).bind_workspace(pi_stack.scope_id)
    # Without the pinned Scope, the extension resolves the workspace binding.
    unpinned = {name: value for name, value in pi_stack.environment.items() if name != "POWERCONTEXT_PI_SCOPE_ID"}
    worktree = replace(pi_stack, workspace=layout.worktree, environment=unpinned)

    def prompt(text: str) -> None:
        host = worktree.open()
        try:
            host.prompt(text)
        finally:
            host.close()

    # Until the worktree has a binding of its own, its prompts are captured in its checkout's Scope.
    unbound = "Synthetic orchid prompt from the unbound worktree."
    prompt(unbound)
    _wait_until(lambda: pi_stack.sources() == [unbound], "pi_worktree_checkout_source_missing")

    # The worktree's own binding wins over its checkout's.
    worktree_scope = pi_stack.create_scope("Pi worktree")
    worktree.bind_workspace(worktree_scope)
    bound = "Synthetic orchid prompt from the bound worktree."
    prompt(bound)
    _wait_until(lambda: pi_stack.sources(worktree_scope) == [bound], "pi_worktree_own_source_missing")


@contextmanager
def _pending_prompt(pi_stack: PiStack) -> Iterator[PiHost]:
    """Run Pi with one accepted prompt Source left pending behind an unavailable flush route."""
    pi_stack.outage.mode = "unavailable"
    # Generous request limits leave the lifecycle budget as the only bound on a held flush.
    host = pi_stack.open(POWERCONTEXT_PI_REQUEST_TIMEOUT_MS="30000", POWERCONTEXT_PI_HTTP_BUDGET_MS="60000")
    try:
        host.prompt(PENDING_FACT)
        _wait_until(lambda: 503 in pi_stack.flush_statuses(), "pi_agent_end_flush_missing")
        assert PENDING_FACT not in pi_stack.memories()
        yield host
    finally:
        host.close()


def _last_tool_result(request: dict[str, Any]) -> dict[str, Any]:
    """Decode the latest tool result that Pi delivered to the model in one request."""
    results = [message for message in request["messages"] if message.get("role") == "tool"]
    assert results, "pi_tool_result_missing"
    return json.loads("".join(strings(results[-1].get("content"))))


def _wait_until(condition: Callable[[], bool], failure: str, *, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, failure
        time.sleep(0.05)
