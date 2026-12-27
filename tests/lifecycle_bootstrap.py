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

"""Receipt and recovery contract exercised by both Windows bootstrap suites."""

from __future__ import annotations

import io
import json
import os
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.error import HTTPError

import pytest

from tests.lifecycle_support import (
    BOOTSTRAP,
    CAPTURE,
    PREPARE,
    RECEIPTS,
    LifecycleServer,
    Reply,
    Request,
    already_delivered_bootstrap,
    empty_bootstrap,
    run_hook,
    skipped_bootstrap,
)

START = {"source": "startup", "session_id": "session-1", "event_id": "event-1", "cwd": "/workspace"}
PROMPT = {
    "hook_event_name": "UserPromptSubmit",
    "session_id": "session-1",
    "cwd": "/workspace",
    "prompt": "What applies?",
}


@dataclass
class Hooks:
    start: ModuleType
    prompt: ModuleType
    state: Any
    integration: str
    prefix: str
    server: LifecycleServer


class BootstrapContract:
    def test_lifecycle_is_forwarded_with_bootstrap_off_by_default(self, hooks: Hooks, lifecycle: str) -> None:
        hooks.server.routes[BOOTSTRAP] = Reply(200, skipped_bootstrap())
        assert run_hook(hooks.start, dict(START, source=lifecycle)) == ("", "")
        assert hooks.server.bodies(BOOTSTRAP) == [
            {
                "scope_id": "scope:test",
                "enabled": False,
                "profile": "powercontext.scope-bootstrap.v1",
                "lifecycle": lifecycle,
                "integration": hooks.integration,
                "max_bytes": 4096,
                "event_id": "event-1",
            }
        ]

    def test_replay_preserves_only_an_unconsumed_receipt(
        self, enabled: Hooks, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        hooks = enabled
        handoff = {"family": "handoff", "artifact_id": "handoff-1", "revision": 3}
        monkeypatch.setenv(hooks.prefix + "AUTHORIZATION", "Bearer configured-token")
        monkeypatch.setenv(hooks.prefix + "BOOTSTRAP_MAX_BYTES", "2048")
        monkeypatch.setenv(hooks.prefix + "BOOTSTRAP_HANDOFF", json.dumps(handoff))
        out, err = run_hook(hooks.start, START)
        assert err == ""
        assert json.loads(out) == {
            "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "curated bootstrap context"}
        }
        (request,) = [r for r in hooks.server.requests if r.path == BOOTSTRAP]
        assert request.headers["Authorization"] == "Bearer configured-token"
        assert request.body["max_bytes"] == 2048
        assert request.body["handoff"] == handoff
        assert request.body["enabled"] is True
        assert hooks.server.bodies(RECEIPTS) == [
            {"scope_id": "scope:test", "receipt_id": "bcr_test", "outcome": "injected"}
        ]
        (state_file,) = (tmp_path / "plugin-data" / "powercontext-bootstrap").glob("*.json")
        state = state_file.read_text()
        for private in ("curated bootstrap context", "session-1", "event-1", "configured-token"):
            assert private not in state
        if os.name != "nt":
            assert state_file.stat().st_mode & 0o077 == 0

        hooks.server.routes[BOOTSTRAP] = Reply(200, already_delivered_bootstrap())
        for _ in range(2):
            assert run_hook(hooks.start, START) == ("", "")
            run_hook(hooks.prompt, PROMPT)
            assert not state_file.exists()
        first, second = hooks.server.bodies(PREPARE)
        assert first["bootstrap_receipt_id"] == "bcr_test"
        assert "bootstrap_receipt_id" not in second
        assert len(hooks.server.bodies(RECEIPTS)) == 1

    @pytest.fixture
    def enabled(self, hooks: Hooks, monkeypatch: pytest.MonkeyPatch) -> Hooks:
        monkeypatch.setenv(hooks.prefix + "BOOTSTRAP_CONTEXT", "true")
        return hooks

    @pytest.mark.parametrize("terminal_retry", [True, False], ids=["terminal-replay", "failed-claim"])
    def test_concurrent_delivery_preserves_winning_receipt(self, enabled: Hooks, terminal_retry: bool) -> None:
        hooks = enabled
        if not terminal_retry:
            hooks.state.save_receipt("session-1", "scope:test", "bcr_previous")

        def concurrent_winner(request: Request) -> Reply:
            # The HTTP thread commits after the hook read its old receipt, before it can clean up.
            if terminal_retry or request.body["outcome"] == "injected":
                hooks.state.save_receipt("session-1", "scope:test", "bcr_test")
            return Reply(200, already_delivered_bootstrap()) if terminal_retry else Reply(409, {})

        hooks.server.routes[BOOTSTRAP if terminal_retry else RECEIPTS] = concurrent_winner
        out, err = run_hook(hooks.start, START)
        assert not out
        if terminal_retry:
            assert not err
        else:
            assert json.loads(err)["outcome"] == "delivery_failed"
        run_hook(hooks.prompt, PROMPT)
        (first,) = hooks.server.bodies(PREPARE)
        assert first["bootstrap_receipt_id"] == "bcr_test"

    def test_unconfirmed_delivery_releases_no_context(self, enabled: Hooks) -> None:
        hooks = enabled
        hooks.state.save_receipt("session-1", "scope:test", "bcr_previous")
        hooks.server.routes[RECEIPTS] = None
        out, err = run_hook(hooks.start, START)
        assert not out
        assert json.loads(err)["outcome"] == "delivery_failed"
        assert [r["outcome"] for r in hooks.server.bodies(RECEIPTS)] == ["injected", "failed"]
        assert hooks.state.load_receipt_state("session-1") is None

    def test_broken_output_clears_receipt_even_on_replay(self, enabled: Hooks, monkeypatch: pytest.MonkeyPatch) -> None:
        hooks = enabled
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        output = os.fdopen(write_fd, "w")
        try:
            with monkeypatch.context() as patch:
                errors = io.StringIO()
                patch.setattr(sys, "stdin", io.StringIO(json.dumps(START)))
                patch.setattr(sys, "stdout", output)
                patch.setattr(sys, "stderr", errors)
                assert hooks.start.main() == 0
        finally:
            # Windows can repeat the flush error on close.
            with suppress(OSError):
                output.close()
        assert json.loads(errors.getvalue())["outcome"] == "delivery_failed"
        assert hooks.state.load_receipt_state("session-1") is None
        hooks.server.routes[BOOTSTRAP] = Reply(200, already_delivered_bootstrap())
        assert run_hook(hooks.start, START) == ("", "")
        assert hooks.state.load_receipt_state("session-1") is None

    def test_invalid_settings_clear_stale_receipt(self, enabled: Hooks, monkeypatch: pytest.MonkeyPatch) -> None:
        enabled.state.save_receipt("session-1", "scope:test", "bcr_previous")
        monkeypatch.setenv(enabled.prefix + "BOOTSTRAP_MAX_BYTES", "invalid")
        assert run_hook(enabled.start, START) == ("", "")
        assert enabled.state.load_receipt_state("session-1") is None
        assert not enabled.server.requests

    @pytest.mark.parametrize(
        ("reply", "outcome"),
        [
            (Reply(200, empty_bootstrap()), "empty"),
            (Reply(200, {"status": "ready"}), "invalid_response"),
            (Reply(403, {"detail": "private"}), "authorization_denied"),
            (None, "server_unavailable"),
        ],
    )
    def test_no_injection_clears_stale_receipt(self, enabled: Hooks, reply: Reply | None, outcome: str) -> None:
        enabled.state.save_receipt("session-1", "scope:test", "bcr_previous")
        enabled.server.routes[BOOTSTRAP] = reply
        out, err = run_hook(enabled.start, START)
        assert not out
        assert json.loads(err)["outcome"] == outcome
        assert "private" not in err
        assert enabled.state.load_receipt_state("session-1") is None

    def test_bootstrap_error_headers_and_body_share_the_configured_timeout(
        self, enabled: Hooks, session_start_flow, scope_binding_client, monkeypatch
    ) -> None:
        # Spend most of the request timeout on headers. A fresh timeout for the body
        # would incorrectly accept the error code and keep the host waiting.
        monkeypatch.setenv(enabled.prefix + "REQUEST_TIMEOUT_SECONDS", "0.5")
        monkeypatch.setenv(enabled.prefix + "HTTP_BUDGET_SECONDS", "5")
        started = elapsed = time.monotonic()
        timeouts = []

        class SlowBody(io.BytesIO):
            def read(self, size=-1, /):
                nonlocal elapsed
                elapsed += 0.02
                return super().read(1)

        body = SlowBody(b'{"error":{"code":"scope_not_found"}}')

        def delayed_error(request, *, timeout):
            nonlocal elapsed
            timeouts.append(timeout)
            elapsed += 0.4
            raise HTTPError(request.full_url, 404, "missing", Message(), body)

        monkeypatch.setattr(session_start_flow, "monotonic", lambda: elapsed)
        monkeypatch.setattr(scope_binding_client, "monotonic", lambda: elapsed)
        monkeypatch.setattr(session_start_flow, "open_bounded", delayed_error)
        out, err = run_hook(enabled.start, START)
        assert not out
        assert timeouts == [pytest.approx(0.5)]
        assert json.loads(err)["outcome"] == "server_unavailable"
        assert elapsed - started == pytest.approx(0.5, abs=0.025)

    def test_unexpected_recall_failure_still_captures_within_remaining_budget(
        self, hooks: Hooks, prompt_flow, monkeypatch
    ) -> None:
        # A recall exception outside the recognized HTTP failures used to lose the Source too.
        monkeypatch.setenv(hooks.prefix + "REQUEST_TIMEOUT_SECONDS", "10")
        monkeypatch.setenv(hooks.prefix + "HTTP_BUDGET_SECONDS", "5")
        send = prompt_flow.open_bounded
        timeouts = []
        now = time.monotonic()

        def fail_recall(request, *, timeout):
            nonlocal now
            timeouts.append(timeout)
            if request.full_url.endswith(PREPARE):
                now += 3
                raise RuntimeError("unexpected")
            return send(request, timeout=timeout)

        monkeypatch.setattr(prompt_flow, "open_bounded", fail_recall)
        monkeypatch.setattr(prompt_flow, "monotonic", lambda: now)
        out, err = run_hook(hooks.prompt, PROMPT)
        assert not err
        assert "record_task_outcome" in json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert hooks.server.bodies(CAPTURE)[0]["content"] == PROMPT["prompt"]
        recall, capture = timeouts
        assert recall - capture == pytest.approx(3)
