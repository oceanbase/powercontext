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

import io
import json
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_CONTEXT_BLOCK_BYTES = 20_000
_SCOPE_BODY = json.dumps({"scope_id": "scope-1"}).encode()
_DRIP_INTERVAL_SECONDS = 0.02
_DRIP_WRITES = 60


def _prepared(content: str | None = "prepared context", *, status: str = "ready") -> dict[str, object]:
    return {
        "schema": "powercontext.prepared-context.v1",
        "status": status,
        "content": content,
        "content_bytes": 0 if content is None else len(content.encode("utf-8")),
    }


def _host_message(question: str, *, context_bytes: int = _CONTEXT_BLOCK_BYTES) -> str:
    """Build the shape WorkBuddy submits: an injected context block plus the user query."""

    reminder = "<system-reminder>" + "x" * context_bytes + "</system-reminder>"
    return f"{reminder}\n<user_query>{question}</user_query>"


def _payload(prompt: str) -> dict[str, object]:
    return {
        "hook_event_name": "UserPromptSubmit",
        "cwd": "/workspace/project",
        "prompt": prompt,
    }


def _run_main(
    hook_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
) -> tuple[str, str]:
    output = io.StringIO()
    errors = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(sys, "stderr", errors)
    assert hook_module.main() == 0
    return output.getvalue(), errors.getvalue()


def _stub_recall(
    hook_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    queries: list[str],
    *,
    content: str | None = "prepared context",
    captures: list[str] | None = None,
) -> None:
    def prepare(query: str, _scope: str, *, settings: object, deadline: float) -> dict[str, object]:
        queries.append(query)
        return _prepared(content)

    def capture(_payload: object, *, prompt: str, **_kwargs: object) -> dict[str, object]:
        if captures is not None:
            captures.append(prompt)
        return {"position": 1}

    monkeypatch.setattr(hook_module, "_prepare_context", prepare)
    monkeypatch.setattr(
        hook_module,
        "resolve_scope_id",
        lambda _cwd, **_kwargs: "git:github.com/oceanbase/powercontext",
    )
    monkeypatch.setattr(hook_module, "_capture_prompt", capture)


@contextmanager
def _serve(handler: type[BaseHTTPRequestHandler]) -> Generator[str, None, None]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=1)
        server.server_close()


def test_recall_query_prefers_the_submitted_turn_over_the_joined_transcript(
    hook_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WorkBuddy joins every user message, so retrieval must use the turn in hand and report the reduction."""

    transcript = "\n".join(_host_message(f"earlier turn {index}") for index in range(4))
    transcript += "\n" + _host_message("Which service chain should WorkBuddy use?")
    assert len(transcript) > 8192

    queries: list[str] = []
    _stub_recall(hook_module, monkeypatch, queries, content="recalled context")

    output, errors = _run_main(hook_module, monkeypatch, _payload(transcript))

    assert queries == ["Which service chain should WorkBuddy use?"]
    assert json.loads(output)["hookSpecificOutput"]["additionalContext"] == "recalled context"
    events = [json.loads(line) for line in errors.splitlines()]
    reduction = [event for event in events if event["event"] == "query_reduction"]
    assert len(reduction) == 1
    assert reduction[0]["component"] == "powercontext.workbuddy.recall"
    assert reduction[0]["source"] == "user_query"
    assert reduction[0]["truncated"] is False


@pytest.mark.parametrize("joined", ["earlier turn " * 3_000, "记忆 " * 2_000], ids=["characters", "utf8-bytes"])
def test_recall_query_falls_back_to_the_joined_prompt_within_the_request_bound(
    joined: str,
    hook_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host that stops marking the submitted turn still gets a bounded query."""

    queries: list[str] = []
    _stub_recall(hook_module, monkeypatch, queries)

    _, errors = _run_main(hook_module, monkeypatch, _payload(joined))

    (query,) = queries
    assert 0 < len(query) <= 8192
    assert len(query.encode("utf-8")) <= 8192
    assert joined.strip().endswith(query)
    events = [json.loads(line) for line in errors.splitlines()]
    reduction = [event for event in events if event["event"] == "query_reduction"]
    assert len(reduction) == 1
    assert reduction[0]["source"] == "joined_prompt"
    assert reduction[0]["truncated"] is True


def test_recall_query_passes_a_plain_prompt_through_unchanged(
    hook_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries: list[str] = []
    _stub_recall(hook_module, monkeypatch, queries)

    _, errors = _run_main(hook_module, monkeypatch, _payload("Which decisions apply?"))

    assert queries == ["Which decisions apply?"]
    assert errors == ""


_PROSE_QUOTED_TAGS = "The release note says <user_query>example</user_query> verbatim, keep it."
_UNMARKED_TRAILING_QUESTION = "<user_query>Explain SQLite backups</user_query>\nHow do I configure OceanBase?"
_QUOTED_TAGS_TURN = "Which service chain should WorkBuddy use? Keep <user_query>example</user_query> verbatim."
_FENCED_TAGS_TURN = (
    "Which service chain should WorkBuddy use? Keep this example:\n```xml\n<user_query>example</user_query>\n```"
)
_UNCLOSED_OPENER_TURN = "Explain how <user_query> is closed"
_FENCED_UNCLOSED_TURN = "Q? Keep this example:\n```xml\n<user_query>example\n```"
_LITERAL_PAIR_THEN_HOST_BLOCK = (
    "Which service chain?\n<user_query>x</user_query>\n<system-reminder>block</system-reminder>"
)


@pytest.mark.parametrize(
    ("prompt", "expected_query", "expect_quiet"),
    [
        pytest.param(_PROSE_QUOTED_TAGS, _PROSE_QUOTED_TAGS, True, id="prose-quoted-tags"),
        pytest.param(
            _UNMARKED_TRAILING_QUESTION,
            _UNMARKED_TRAILING_QUESTION,
            False,
            id="unmarked-question-after-earlier-turn",
        ),
        pytest.param(
            (
                f"{_host_message('缺陷 1 的 hook 侧防御也顺手做')}\n"
                "<conversation_history_summary>\n"
                "The hook reads `<user_query>` and `</user_query>`.\n"
                "</conversation_history_summary>"
            ),
            "缺陷 1 的 hook 侧防御也顺手做",
            False,
            id="trailing-summary-quotes-tags",
        ),
        pytest.param(
            f"{_host_message('current OceanBase question')}\n<cb_summary>{'old summary ' * 1_000}</cb_summary>",
            "current OceanBase question",
            False,
            id="trailing-cb-summary",
        ),
        pytest.param(
            "\n".join([_host_message("Explain SQLite backups"), _host_message(_QUOTED_TAGS_TURN)]),
            _QUOTED_TAGS_TURN,
            False,
            id="latest-turn-quotes-tags-after-history",
        ),
        pytest.param(
            "\n".join([_host_message("Explain SQLite backups"), _host_message(_FENCED_TAGS_TURN)]),
            _FENCED_TAGS_TURN,
            False,
            id="fenced-example-quotes-tags",
        ),
        pytest.param(_host_message(_UNCLOSED_OPENER_TURN), _UNCLOSED_OPENER_TURN, False, id="unclosed-literal-opener"),
        pytest.param(
            "\n".join([_host_message("Explain SQLite backups"), _host_message(_FENCED_UNCLOSED_TURN)]),
            _FENCED_UNCLOSED_TURN,
            False,
            id="fenced-unclosed-opener",
        ),
        pytest.param(
            _host_message(_LITERAL_PAIR_THEN_HOST_BLOCK),
            _LITERAL_PAIR_THEN_HOST_BLOCK,
            False,
            id="literal-pair-followed-by-host-block",
        ),
        pytest.param(
            (
                f"{_host_message('你现在用哪个后端存储')}\n"
                "<conversation_history_summary>\n"
                "<previous_user_message>\n"
                "<user_query>\n"
                "旧问题 SQLite 怎么备份\n"
                "</user_query>\n"
                "</previous_user_message>\n"
                "</conversation_history_summary>"
            ),
            "你现在用哪个后端存储",
            False,
            id="line-isolated-pair-in-summary",
        ),
        pytest.param(
            (
                f"{_host_message('现在 OceanBase 怎么配置')}\n"
                "<conversation_history_summary>\n"
                "<previous_user_message>\n"
                "<user_query>\n"
                "旧问题 SQLite 怎么备份\n"
                "</user_query>\n"
                "<details>quoted metadata</details>\n"
                "</previous_user_message>\n"
                "</conversation_history_summary>"
            ),
            "现在 OceanBase 怎么配置",
            False,
            id="summary-pair-with-inner-sibling",
        ),
    ],
)
def test_recall_query_extracts_only_verified_host_user_query_turn(
    hook_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
    expected_query: str,
    expect_quiet: bool,
) -> None:
    """Only the host's outermost <user_query> wrapper selects the turn; quoted tags and summaries stay ignored."""

    queries: list[str] = []
    _stub_recall(hook_module, monkeypatch, queries)

    _, errors = _run_main(hook_module, monkeypatch, _payload(prompt))

    assert queries == [expected_query]
    if expect_quiet:
        assert errors == ""


def test_capture_still_records_the_prompt_when_the_turn_reduces_to_nothing(
    hook_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Source records what the host submitted, independent of the recall a turn can ask.

    A turn that reduces to nothing has nothing to retrieve, and gating the capture on the
    query would silently drop the Source write for it.
    """

    prompt = "earlier context\n<user_query> </user_query>"
    queries: list[str] = []
    captures: list[str] = []
    _stub_recall(hook_module, monkeypatch, queries, captures=captures)

    _run_main(hook_module, monkeypatch, _payload(prompt))

    assert queries == []
    assert captures == [prompt]


@pytest.mark.parametrize(
    ("environment", "paths", "context"),
    [
        ({}, ["/v1/scope-bindings/resolve", "/v1/context/prepare", "/v1/sources/content"], "prepared context"),
        ({"PROMPT_RECALL": "false"}, ["/v1/scope-bindings/resolve", "/v1/sources/content"], ""),
        (
            {"PROMPT_RECALL": "true", "CAPTURE_PROMPTS": "false"},
            ["/v1/scope-bindings/resolve", "/v1/context/prepare"],
            "prepared context",
        ),
        ({"PROMPT_RECALL": "false", "CAPTURE_PROMPTS": "false"}, [], ""),
    ],
)
def test_prompt_recall_and_capture_are_switched_separately(
    hook_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    environment: dict[str, str],
    paths: list[str],
    context: str,
) -> None:
    requests: list[str] = []
    responses = {
        "/v1/scope-bindings/resolve": (200, _SCOPE_BODY),
        "/v1/context/prepare": (200, json.dumps(_prepared()).encode()),
        "/v1/sources/content": (202, b'{"status": "accepted", "position": 1}'),
    }

    class RecordingHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            requests.append(self.path)
            status, body = responses[self.path]
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(RecordingHandler) as server_url:
        monkeypatch.setenv("POWERCONTEXT_WORKBUDDY_SERVER_URL", server_url)
        for name, value in environment.items():
            monkeypatch.setenv(f"POWERCONTEXT_WORKBUDDY_{name}", value)
        output, errors = _run_main(
            hook_module,
            monkeypatch,
            {**_payload(_host_message("Which service owns the retry budget?")), "cwd": str(tmp_path)},
        )

    assert requests == paths
    assert json.loads(output)["hookSpecificOutput"]["additionalContext"] == context
    if not context:
        assert errors == ""


def test_prompt_hook_fails_open_within_the_http_budget_when_recall_reads_drip(
    hook_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The recall/capture reads must stay inside the hook's own HTTP budget, not the host hook timeout."""

    paths: list[str] = []

    class DripRecallHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            paths.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if self.path == "/v1/scope-bindings/resolve":
                self.send_header("Content-Length", str(len(_SCOPE_BODY)))
                self.end_headers()
                self.wfile.write(_SCOPE_BODY)
                self.wfile.flush()
                return
            self.end_headers()
            for _ in range(_DRIP_WRITES):
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                time.sleep(_DRIP_INTERVAL_SECONDS)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "hook_event_name": "UserPromptSubmit",
                "prompt": "what did we decide about the recall budget?",
                "cwd": str(tmp_path),
                "session_id": "session-1",
            })
        ),
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    with _serve(DripRecallHandler) as server_url:
        settings = hook_module.WorkBuddyPluginSettings(
            server_url=server_url,
            capture_prompts=False,
            request_timeout_seconds=0.15,
            http_budget_seconds=0.5,
        )
        started = time.monotonic()
        assert hook_module.main(settings) == 0
        elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert "/v1/scope-bindings/resolve" in paths
    assert "/v1/context/prepare" in paths
    assert json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"] == ""


def test_prompt_hook_refuses_redirects(
    hook_module: ModuleType,
) -> None:
    """Sharing the bounded opener must not let a redirect carry the hook's credentials elsewhere."""

    target_headers: list[dict[str, str]] = []

    class TargetHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            target_headers.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(TargetHandler) as target_url:

        class RedirectHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(302)
                self.send_header("Location", f"{target_url}/stolen")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        with _serve(RedirectHandler) as source_url:
            settings = hook_module.WorkBuddyPluginSettings(
                server_url=source_url,
                authorization="Bearer secret-token",
            )
            with pytest.raises(RuntimeError):
                hook_module._post_json(
                    "/v1/context/prepare",
                    {"scope_id": "scope-1", "query": "what did we decide?"},
                    settings=settings,
                    deadline=time.monotonic() + 1.0,
                )

    assert target_headers == []


_UNTRUSTED_BODY = b"untrusted response body"
_UNCODED_404_BODY = json.dumps({"detail": "Not Found"}).encode()
_SCOPE_NOT_FOUND_BODY = json.dumps({
    "error": {"code": "scope_not_found", "message": "The requested Scope was not found.", "details": None}
}).encode()


@pytest.mark.parametrize(
    ("status", "body", "outcome", "fields"),
    [
        pytest.param(401, _UNTRUSTED_BODY, "authentication_failed", {}, id="401"),
        pytest.param(403, _UNTRUSTED_BODY, "invalid_response", {"http_status": 403}, id="403"),
        pytest.param(404, _UNTRUSTED_BODY, "version_mismatch", {"http_status": 404}, id="404-non-json"),
        pytest.param(404, _UNCODED_404_BODY, "version_mismatch", {"http_status": 404}, id="404-uncoded"),
        pytest.param(
            404,
            _SCOPE_NOT_FOUND_BODY,
            "invalid_response",
            {"http_status": 404, "error_code": "scope_not_found"},
            id="404-coded",
        ),
        pytest.param(503, _UNTRUSTED_BODY, "server_unavailable", {}, id="503"),
    ],
)
def test_scope_resolution_failure_emits_the_documented_diagnostic(
    hook_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: int,
    body: bytes,
    outcome: str,
    fields: dict[str, object],
) -> None:
    """Only a 404 without an error code means the Server lacks the route.

    A configured Scope that does not exist is a coded 404, for which the version-mismatch advice to
    reinstall from one ref does not help.
    """

    paths: list[str] = []

    class RejectedBindingHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            paths.append(self.path)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(RejectedBindingHandler) as server_url:
        monkeypatch.setenv("POWERCONTEXT_WORKBUDDY_SERVER_URL", server_url)
        monkeypatch.setenv("POWERCONTEXT_WORKBUDDY_AUTHORIZATION", "Bearer private-token")
        output, errors = _run_main(
            hook_module,
            monkeypatch,
            {
                **_payload("private prompt content"),
                "cwd": str(tmp_path),
                "session_id": "private-session",
            },
        )

    assert paths == ["/v1/scope-bindings/resolve"]
    assert json.loads(output)["hookSpecificOutput"]["additionalContext"] == ""
    event = json.loads(errors)
    assert event == {
        "component": "powercontext.workbuddy.recall",
        "event": "context_prepare",
        "outcome": outcome,
        **fields,
    }


@pytest.mark.parametrize(
    ("body", "outcome", "fields"),
    [
        pytest.param(_UNCODED_404_BODY, "version_mismatch", {}, id="uncoded"),
        pytest.param(_SCOPE_NOT_FOUND_BODY, "invalid_response", {"error_code": "scope_not_found"}, id="coded"),
    ],
)
def test_prepare_404_is_a_version_mismatch_only_without_an_error_code(
    hook_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    body: bytes,
    outcome: str,
    fields: dict[str, object],
) -> None:
    class MissingScopeHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path == "/v1/scope-bindings/resolve":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(_SCOPE_BODY)
                return
            self.send_response(404)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(MissingScopeHandler) as server_url:
        monkeypatch.setenv("POWERCONTEXT_WORKBUDDY_SERVER_URL", server_url)
        monkeypatch.setenv("POWERCONTEXT_WORKBUDDY_CAPTURE_PROMPTS", "false")
        output, errors = _run_main(hook_module, monkeypatch, {**_payload("what did we decide?"), "cwd": str(tmp_path)})

    assert json.loads(output)["hookSpecificOutput"]["additionalContext"] == ""
    assert json.loads(errors) == {
        "component": "powercontext.workbuddy.recall",
        "event": "context_prepare",
        "outcome": outcome,
        "http_status": 404,
        **fields,
    }
